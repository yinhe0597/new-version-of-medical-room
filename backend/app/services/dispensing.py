"""Resolve a prescription against one coherent stock snapshot per batch."""
from sqlalchemy import case, or_

from backend.app import db
from backend.app.models import Drug, DrugStockGroup, PrescriptionItem, Visit, utcnow
from backend.app.utils.query import nulls_last_asc
from backend.app.services.stock_plan import BatchStock, plan_issue
from backend.app.services.time_utils import local_now


def sale_candidates(keyword, *, nurse=False):
    """Only registered rows. Exact lot lookup stays available beyond the name result limit."""
    query = Drug.query.filter_by(status=1)
    if nurse:
        query = query.filter(Drug.type.in_([2, 3]))
    if keyword:
        query = query.filter(or_(Drug.batch_no == keyword, Drug.name.contains(keyword, autoescape=True),
                                 Drug.specification.contains(keyword, autoescape=True)))
        query = query.order_by(case((Drug.batch_no == keyword, 0),
                                    (or_(Drug.name == keyword, Drug.base_name == keyword), 1), else_=2))
    return query.order_by(*nulls_last_asc(Drug.storage_location), *nulls_last_asc(Drug.expiry_date),
                          Drug.id.asc()).limit(100 if keyword else (50 if nurse else 20)).all()


def batch_stock(group):
    pack, retail = group.pack_drug, group.retail_drug
    if (not pack or pack.stock_group_code != group.group_code or pack.variant_type != "pack"
            or pack.unit_amount != group.pack_amount or bool(retail) != bool(group.retail_amount)):
        raise ValueError("整装库存组配置不完整，请核对库存")
    if retail and (retail.stock_group_code != group.group_code or retail.variant_type != "retail"
                   or retail.unit_amount != group.retail_amount or retail.expiry_date != pack.expiry_date):
        raise ValueError("整散单位或有效期不一致，请核对库存")
    return BatchStock(str(pack.id), group.group_code, group.pack_amount, group.retail_amount,
                      group.total_units, pack.stock, pack.expiry_date)


def reserved(exclude=None):
    q = db.session.query(PrescriptionItem.drug_id, db.func.sum(PrescriptionItem.quantity)).join(
        Visit, Visit.id == PrescriptionItem.visit_id).filter(
        or_((Visit.status.in_(("pending", "nurse_verified"))) & (Visit.hold_until > utcnow()),
            (Visit.status == "completed") & (Visit.delivery_state == "waiting")))
    if exclude is not None:
        q = q.filter(Visit.id != exclude)
    held = {key: int(count) for key, count in q.group_by(PrescriptionItem.drug_id)}
    for key, count in db.session.query(Drug.id, Drug.supplier_hold).filter(Drug.supplier_hold > 0):
        held[key] = held.get(key, 0) + count
    return held


def availability(drugs, groups=None):
    held = reserved()
    if groups is None:
        codes = {d.stock_group_code for d in drugs if d.stock_group_code}
        groups = {g.group_code: g for g in DrugStockGroup.query.filter(DrugStockGroup.group_code.in_(codes))}
    result, conflicts = {}, set()
    for drug in drugs:
        free = (drug.stock or 0) - held.get(drug.id, 0)
        group = groups.get(drug.stock_group_code)
        if group:
            units = (group.total_units - held.get(group.pack_drug_id, 0) * group.pack_amount
                     - held.get(group.retail_drug_id, 0) * (group.retail_amount or 0))
            if units < 0 or held.get(group.pack_drug_id, 0) > (group.pack_drug.stock or 0):
                conflicts.add(drug.id)
            free = min(free, units // drug.unit_amount) if drug.unit_amount else 0
        elif drug.type != 2 and free < 0:
            conflicts.add(drug.id)
        result[drug.id] = 0 if drug.id in conflicts else max(0, free)
    return result, conflicts


def available(drugs):
    return availability(drugs)[0]


def batch_plan(drug_id, quantity):
    """FEFO within an explicitly verified identity and a single sale unit."""
    if type(drug_id) is not int or type(quantity) is not int or quantity <= 0:
        raise ValueError("请填写有效药品和正整数数量")
    drug = db.session.get(Drug, drug_id)
    if not drug or drug.type != 1 or drug.status != 1 or not drug.stock_group_code:
        raise ValueError("仅支持已关联的在用药品")
    source = DrugStockGroup.query.filter_by(group_code=drug.stock_group_code).one_or_none()
    if not source or not source.manufacturer or not source.dosage_form:
        raise ValueError("该批次尚未核验厂家和剂型")
    today = local_now().date()
    if not drug.expiry_date or drug.expiry_date < today:
        raise ValueError("原批次已过期或效期未知")
    groups = DrugStockGroup.query.filter_by(base_name=source.base_name, manufacturer=source.manufacturer,
                                           dosage_form=source.dosage_form).all()
    candidates = []
    for group in groups:
        pack = group.pack_drug
        row = group.retail_drug if drug.variant_type == "retail" else pack
        if (not pack or not row or pack.status != 1 or row.status != 1 or row.type != 1
                or not row.expiry_date or row.expiry_date < today or not row.batch_no
                or row.batch_no != group.batch_no or pack.batch_no != group.batch_no
                or group.manufacturer != source.manufacturer or group.dosage_form != source.dosage_form
                or pack.name != source.pack_drug.name or pack.specification != source.pack_drug.specification
                or row.specification != drug.specification or row.unit != drug.unit
                or row.unit_amount != drug.unit_amount or row.variant_type != drug.variant_type):
            continue
        batch_stock(group)
        candidates.append(row)
    free = available(candidates)
    if drug.id not in free or free[drug.id] >= quantity:
        raise ValueError("仅在原批次核验通过且库存不足时推荐")
    result = []
    for row in sorted(candidates, key=lambda r: (r.expiry_date, r.id)):
        count = min(quantity, free[row.id])
        if not count:
            continue
        result.append(dict(drug_id=row.id, batch_no=row.batch_no, expiry=row.expiry_date.isoformat(),
                           quantity=count, price=round(row.price, 2), manufacturer=source.manufacturer,
                           dosage_form=source.dosage_form, specification=source.pack_drug.specification))
        quantity -= count
        if not quantity:
            return result
    raise ValueError("已核验同品同规格同厂家批次的可用量不足")


def check_stock(lines, visit=None, renew=False):
    if visit and visit.hold_until and visit.hold_until <= utcnow() and not renew:
        raise ValueError("库存预留已超时，请重新核实并预留")
    held = reserved(visit.id if visit else None)
    groups, ordinary = {}, {}
    today = local_now().date()
    for drug, qty, scattered in lines:
        if not drug or drug.status != 1:
            raise ValueError("处方包含已停用药品或项目")
        if type(qty) is not int or qty <= 0:
            raise ValueError("Invalid quantity")
        if scattered:
            raise ValueError("不可用零散标记改变计价单位，请选择已关联的零售规格")
        if drug.type == 2:
            continue
        if drug.expiry_date and drug.expiry_date < today:
            raise ValueError(f"{drug.name} 已过期")
        code = drug.stock_group_code
        if not code:
            if drug.variant_type in ("pack", "retail"):
                raise ValueError("缺少整散库存关联")
            ordinary[drug.id] = ordinary.get(drug.id, 0) + qty
            if ordinary[drug.id] + held.get(drug.id, 0) > (drug.stock or 0):
                raise ValueError(f"Insufficient stock for {drug.name}")
            continue
        if code not in groups:
            group = DrugStockGroup.query.filter_by(group_code=code).one_or_none()
            if not group:
                raise ValueError("找不到共享库存组")
            groups[code] = [group, 0, 0]
        group = groups[code][0]
        if drug.id == group.pack_drug_id:
            groups[code][1] += qty
        elif drug.id == group.retail_drug_id:
            groups[code][2] += qty
        else:
            raise ValueError("药品与库存组不匹配")

    plans = {}
    for code, (group, boxes, portions) in groups.items():
        stock = batch_stock(group)
        if boxes * stock.pack_amount + portions * (stock.retail_amount or 0) > stock.total_units:
            raise ValueError(f"Insufficient stock for {group.base_name}")
        if not stock.expiry_date:
            raise ValueError(f"{group.base_name} 有效期待核实，请先联合盘点")
        if group.pack_drug.status != 1:
            raise ValueError("整装记录已停用")
        if held.get(group.pack_drug_id) or held.get(group.retail_drug_id):
            plan_issue(stock, whole_packs=boxes + held.get(group.pack_drug_id, 0),
                       portions=portions + held.get(group.retail_drug_id, 0), today=today)
        plan = plan_issue(stock, whole_packs=boxes, portions=portions, today=today)
        plans[code] = (group, plan)
    return plans


def check_supply_change(visit, drug, quantity, replacing_id=None):
    """Check all lines sharing this consumable lot, counting a replacement only once."""
    if drug.type == 3:
        other = sum(line.quantity for line in visit.items
                    if line.drug_id == drug.id and line.id != replacing_id)
        check_stock([(drug, other + quantity, False)], visit)


def describe_plans(plans):
    return {code: dict(name=group.base_name, batch_no=group.batch_no, unit_name=group.unit_name,
                       pack_id=group.pack_drug_id, retail_id=group.retail_drug_id,
                       pack_amount=plan.before.pack_amount, retail_amount=plan.before.retail_amount,
                       whole_packs=plan.whole_packs, portions=plan.portions, opened_packs=plan.opened_packs,
                       issued_units=plan.issued_units, loose_after=plan.after.loose_units,
                       sealed_after=plan.after.sealed_packs)
            for code, (group, plan) in plans.items()}


def apply_stock(group, after):
    """Guard both physical counters. Caller commits ledger and payment together."""
    changed = DrugStockGroup.query.filter_by(group_code=group.group_code, total_units=group.total_units).update(
        {DrugStockGroup.total_units: after.total_units}, synchronize_session="fetch")
    sealed = Drug.query.filter_by(id=group.pack_drug_id, version=group.pack_drug.version,
                                  stock=group.pack_drug.stock).update(
        {Drug.stock: after.sealed_packs, Drug.version: Drug.version + 1}, synchronize_session="fetch")
    if changed != 1 or sealed != 1:
        raise ValueError("库存已变化，请刷新后重试")
    if group.retail_drug:
        group.retail_drug.stock = after.total_units // after.retail_amount
