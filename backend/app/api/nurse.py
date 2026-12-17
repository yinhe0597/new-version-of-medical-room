from flask import request, jsonify, send_file, current_app
from flask_jwt_extended import jwt_required, get_jwt_identity
from backend.app import db
from backend.app.services.stock_lock import refill_request
from backend.app.services.dispensing import (
    apply_stock, availability, available, batch_stock, check_stock, check_supply_change, describe_plans, sale_candidates,
)
from backend.app.api import bp
from backend.app.models import (
    InternalIssue, Drug,
    DrugStockGroup,
    InventoryRecord,
    DiagnosisDict,
    DailyStockSnapshot,
    Patient,
    Payment,
    PrescriptionItem,
    User,
    Visit,
    OperationLog,
    VISIT_STATUS_COMPLETED,
    VISIT_STATUS_NURSE_VERIFIED,
    VISIT_STATUS_PENDING,
    VISIT_STATUS_REJECTED,
    VISIT_STATUS_REVOKED,
    INVENTORY_OPERATION_ADJUSTMENT,
    INVENTORY_OPERATION_DISPENSE,
    INVENTORY_OPERATION_INBOUND,
    is_visit_status_transition_allowed,
    utcnow,
)
from backend.app.utils.decorators import role_required
from backend.app.utils.money import parse_nonnegative_money
from backend.app.utils.query import nulls_last_asc
from backend.app.utils.pagination import parse_pagination
from backend.app.utils.spreadsheet import safe_spreadsheet_text
from backend.app.services.drug_stock import (
    ValidationError,
    compute_deduct_units,
    compute_initial_stocks,
    new_group_code,
    parse_min_sale_unit,
    validate_pack_spec,
    validate_prices,
)
from backend.app.services.stock_lock import lock_stock_rows, serialized_stock_mutation
from backend.app.services.time_utils import (
    format_local_datetime,
    local_naive_to_utc,
    local_now,
    parse_local_datetime,
)
from dataclasses import replace
from datetime import datetime, date, timezone, timedelta
from sqlalchemy import and_, or_, func
from decimal import Decimal, InvalidOperation
import re
import math
import json
import io

_DIAG_LINE_CODE_RE = re.compile(r"^(?P<name>.*?)[（(](?P<code>[^）)]+)[）)]\s*$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_GARBLED_Q_RE = re.compile(r"\?{2,}")
_ALLOWED_PAYMENT_METHODS = {"cash", "card", "other"}
_MAX_STOCK_VALUE = 2_147_483_647
_INVENTORY_REMARK_MAX_LENGTH = 200


_parse_nonnegative_money = parse_nonnegative_money

def _format_local_dt(dt, fmt="%Y-%m-%d %H:%M"):
    return format_local_datetime(dt, fmt)


def _stock_group_ledger_variant(group):
    if group.retail_drug is not None and int(group.retail_amount or 0) > 0:
        return group.retail_drug, int(group.retail_amount)
    if group.pack_drug is not None and int(group.pack_amount or 0) > 0:
        return group.pack_drug, int(group.pack_amount)
    raise ValueError(f"库存组记账变体无效: {group.group_code}")


def _inventory_remark(value):
    """Keep ledger remarks portable to the model's VARCHAR(200) column."""
    return str(value or "")[:_INVENTORY_REMARK_MAX_LENGTH]

def _looks_garbled_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    s = name.strip()
    if not s:
        return False
    if _CJK_RE.search(s):
        return False
    return _GARBLED_Q_RE.search(s) is not None

def _normalize_diagnosis_text_for_output(diagnosis_text):
    if not isinstance(diagnosis_text, str) or not diagnosis_text:
        return diagnosis_text

    codes_to_fix = set()
    raw_lines = re.split(r"[\r\n]+", diagnosis_text)
    for line in raw_lines:
        parts = re.split(r"[;；]+", line or "")
        for token in parts:
            t = (token or "").strip()
            if not t:
                continue
            m = _DIAG_LINE_CODE_RE.match(t)
            if not m:
                continue
            name = (m.group("name") or "").strip()
            code = (m.group("code") or "").strip()
            if code and _looks_garbled_name(name):
                codes_to_fix.add(code)

    if not codes_to_fix:
        return diagnosis_text

    rows = DiagnosisDict.query.filter(DiagnosisDict.code.in_(sorted(codes_to_fix))).all()
    names_by_code = {}
    for row in rows:
        code = (row.code or "").strip()
        name = (row.name or "").strip()
        if not code or not name:
            continue
        names_by_code.setdefault(code, []).append(name)

    def pick_name(code: str):
        candidates = names_by_code.get(code) or []
        good = [x for x in candidates if not _looks_garbled_name(x)]
        good = [x for x in good if _CJK_RE.search(x) or re.search(r"[A-Za-z]", x)]
        good.sort(key=lambda x: (len(x), x))
        return good[0] if good else None

    fixed_lines = []
    for line in raw_lines:
        segs = re.split(r"([;；]+)", line or "")
        out = []
        for seg in segs:
            if seg is None:
                continue
            if re.fullmatch(r"[;；]+", seg):
                out.append(seg)
                continue
            token = (seg or "").strip()
            if not token:
                out.append(seg)
                continue
            m = _DIAG_LINE_CODE_RE.match(token)
            if not m:
                out.append(seg)
                continue
            name = (m.group("name") or "").strip()
            code = (m.group("code") or "").strip()
            if not code or not _looks_garbled_name(name):
                out.append(seg)
                continue
            best = pick_name(code)
            if not best:
                out.append(seg)
                continue
            use_fullwidth = "（" in token or "）" in token
            if use_fullwidth:
                out.append(f"{best}（{code}）")
            else:
                out.append(f"{best} ({code})")
        fixed_lines.append("".join(out))

    return "\n".join(fixed_lines)

def _recompute_visit_total(visit):
    items_sum = 0.0
    for item in visit.items:
        val = item.new_amount if item.new_amount is not None else item.amount
        items_sum += float(val or 0.0)
    return float(visit.consultation_fee or 0.0) + items_sum

@bp.route('/nurse/pending-visits', methods=['GET'])
@role_required('nurse')
def get_pending_visits():
    visits = (
        Visit.query.filter(Visit.status.in_([VISIT_STATUS_PENDING, VISIT_STATUS_NURSE_VERIFIED]))
        .options(db.joinedload(Visit.patient))
        .order_by(Visit.timestamp.asc())
        .all()
    )

    data = []
    for visit in visits:
        data.append({
            "visit_id": visit.id,
            "patient_name": visit.patient.name,
            "student_id": visit.patient.student_id,
            "created_at": _format_local_dt(visit.timestamp, "%Y-%m-%d %H:%M"),
            "total_amount": visit.total_amount,
            "status": visit.status,
        })

    return jsonify({"data": data}), 200


@bp.route("/nurse/drug-names/search", methods=["GET"])
@role_required(["nurse", "admin"])
def search_drug_names():
    keyword = (request.args.get("keyword") or "").strip()
    query = db.session.query(Drug.base_name, Drug.name).filter(Drug.type.in_([1, 3]))
    if keyword:
        query = query.filter(or_(
            Drug.base_name.contains(keyword, autoescape=True),
            Drug.name.contains(keyword, autoescape=True),
        ))
    rows = query.limit(50).all()
    names = []
    seen = set()
    for base_name, name in rows:
        val = (base_name or name or "").strip()
        if not val:
            continue
        if val in seen:
            continue
        seen.add(val)
        names.append(val)
        if len(names) >= 20:
            break
    return jsonify({"data": names}), 200


@bp.route("/nurse/inbound", methods=["POST"])
@role_required(["nurse", "admin"])
@serialized_stock_mutation
def inbound_stock():
    data = request.get_json() or {}
    try:
        item_type = int(data.get("type") or 1)
    except (TypeError, ValueError):
        return jsonify({"msg": "Invalid type"}), 400
    billable = data.get("billable", True)
    if type(billable) is not bool or (not billable and item_type != 3):
        return jsonify({"msg": "仅耗材可登记为不可计费"}), 400
    if item_type not in (1, 2, 3):
        return jsonify({"msg": "Invalid type"}), 400

    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"msg": "Missing name"}), 400

    batch_no = (data.get("batch_no") or "").strip()
    if not batch_no:
        return jsonify({"msg": "Missing batch_no"}), 400

    user_id = get_jwt_identity()

    if item_type == 2:
        specification = (data.get("specification") or "").strip()
        unit = (data.get("unit") or "").strip() or "次"
        try:
            price_val = _parse_nonnegative_money(data.get("price"), "price")
        except ValueError:
            return jsonify({"msg": "Invalid price"}), 400
        if price_val <= 0:
            return jsonify({"msg": "price must be > 0"}), 400

        existing = Drug.query.filter(
            Drug.type == 2,
            Drug.name == name,
            Drug.specification == specification,
            Drug.batch_no == batch_no,
            Drug.status == 1,
            or_(Drug.variant_type == "service", Drug.variant_type.is_(None)),
        ).first()
        if existing:
            return jsonify({"msg": "Duplicate item for same batch", "data": {"drug_id": existing.id}}), 409

        drug = Drug(
            name=name,
            base_name=name,
            type=2,
            specification=specification,
            unit=unit,
            price=price_val,
            stock=-1,
            status=1,
            batch_no=batch_no,
            inbound_at=utcnow(),
            variant_type="service",
        )
        db.session.add(drug)
        db.session.flush()
        db.session.add(OperationLog(
            user_id=int(user_id),
            action_type='nurse_inbound',
            target_type='drug',
            target_id=drug.id,
            summary=f"新增诊疗项目: {drug.name}",
        ))
        db.session.commit()
        return jsonify({"data": {"drug_id": drug.id}}), 201

    inbound_qty = data.get("inbound_quantity")
    if isinstance(inbound_qty, bool) or (isinstance(inbound_qty, float) and not inbound_qty.is_integer()):
        return jsonify({"msg": "Invalid inbound_quantity", "field": "inbound_quantity"}), 400

    if item_type == 3:
        specification = (data.get("specification") or "").strip()
        unit = (data.get("unit") or "").strip() or "个"
        try:
            price_val = _parse_nonnegative_money(data.get("price"), "price")
            purchase_price_val = _parse_nonnegative_money(
                data.get("purchase_price"), "purchase_price"
            )
        except ValueError:
            return jsonify({"msg": "Invalid price"}), 400
        if (billable and price_val <= 0) or (not billable and price_val != 0):
            return jsonify({"msg": "计费耗材单价必须大于零，不计费耗材单价必须为零"}), 400
        try:
            inbound_qty = int(inbound_qty or 0)
        except Exception:
            return jsonify({"msg": "Invalid inbound_quantity"}), 400
        if inbound_qty <= 0:
            return jsonify({"msg": "inbound_quantity must be > 0"}), 400

        # 解析有效期
        expiry_val = None
        expiry_str = (data.get("expiry_date") or "").strip()
        if expiry_str:
            try:
                expiry_val = datetime.strptime(expiry_str, "%Y-%m-%d").date()
            except ValueError:
                return jsonify({"msg": "Invalid expiry_date format, use YYYY-MM-DD"}), 400
            if expiry_val < local_now().date():
                return jsonify({"msg": "expiry_date cannot be in the past"}), 400

        existing = Drug.query.filter(
            Drug.type == 3,
            Drug.name == name,
            Drug.specification == specification,
            Drug.batch_no == batch_no,
            Drug.status == 1,
            Drug.variant_type == "consumable",
        ).first()
        if existing:
            return jsonify({"msg": "Duplicate consumable for same batch", "data": {"drug_id": existing.id}}), 409

        now = utcnow()
        drug = Drug(
            name=name,
            base_name=name,
            type=3,
            specification=specification,
            unit=unit,
            price=price_val,
            stock=inbound_qty,
            status=1,
            batch_no=batch_no,
            inbound_at=now,
            variant_type="consumable",
            billable=billable,
            purchase_price=purchase_price_val,
            expiry_date=expiry_val,
        )
        db.session.add(drug)
        db.session.flush()

        ir = InventoryRecord(
            drug_id=drug.id,
            nurse_id=int(user_id),
            old_stock=0,
            new_stock=inbound_qty,
            operation_type=INVENTORY_OPERATION_INBOUND,
            remark="入库耗材",
            timestamp=now,
        )
        db.session.add(ir)
        log = OperationLog(
            user_id=int(user_id),
            action_type='nurse_inbound',
            target_type='drug',
            target_id=drug.id,
            summary=f"入库耗材: {drug.name} x{inbound_qty}{unit}"
        )
        db.session.add(log)
        db.session.commit()

        return jsonify({"data": {"drug_id": drug.id}}), 201

    return _register_batch(data, name, batch_no, inbound_qty, user_id)


@bp.route('/nurse/inventory/link', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def link_inventory():
    data = request.get_json()
    if not isinstance(data, dict) or data.get("confirmed") is not True:
        return jsonify({"msg": "须核实同一药品、厂家、批号、效期和整散实物"}), 400
    ids = [data.get("pack_id")]
    if data.get("retail_id") is not None:
        ids.append(data["retail_id"])
    if any(type(key) is not int for key in ids) or len(ids) != len(set(ids)):
        return jsonify({"msg": "整散记录无效"}), 400
    rows = Drug.query.filter(Drug.id.in_(ids)).order_by(Drug.id).with_for_update().all()
    if InternalIssue.query.filter(InternalIssue.drug_id.in_(ids),
                                  InternalIssue.quantity > InternalIssue.consumed + InternalIssue.returned).first():
        return jsonify(msg="尚有内部借用未结清"), 409
    sources = {row.id: row for row in rows}
    batch = data.get("batch_no")
    expiry = data.get("expiry_date")
    if (not isinstance(batch, str) or not batch.strip() or len(batch) > 50 or not isinstance(expiry, str)
            or not expiry.strip() or len(rows) != len(ids)
            or any(row.type != 1 or row.status != 1 or row.supplier_hold
                   or (row.batch_no and row.batch_no != batch)
                   or (row.expiry_date and row.expiry_date.isoformat() != expiry)
                   for row in rows)):
        return jsonify({"msg": "只支持同批、同效期的在用药品，请核对原档"}), 400
    pack, retail = sources[ids[0]], sources.get(data.get("retail_id"))
    if retail and (retail.stock_group_code or retail.variant_type):
        return jsonify({"msg": "散装原档必须是独立记录"}), 400
    previous = None
    if pack.stock_group_code:
        previous = DrugStockGroup.query.filter_by(group_code=pack.stock_group_code).with_for_update().first()
        if (not previous or previous.retail_drug_id or previous.retail_amount or previous.pack_drug_id != pack.id
                or pack.variant_type != "pack" or previous.batch_no != batch or previous.pack_amount != pack.unit_amount
                or previous.total_units != pack.stock * previous.pack_amount):
            return jsonify({"msg": "仅未启用零售且整装实存一致的批次可转入"}), 400
    elif pack.variant_type:
        return jsonify({"msg": "请选择独立整装记录"}), 400

    for row, field in [(pack, "expected_packs"), (retail, "expected_portions")]:
        if type(data.get(field)) is not int or data[field] < 0 or data[field] != (row.stock if row else 0):
            return jsonify({"msg": "实盘与账面不符，请先盘点"}), 400
    if retail:
        base = re.sub(r"[（(]?散[）)]?$", "", retail.name.strip())
        if base != re.sub(r"[（(]?整[）)]?$", "", pack.name.strip()):
            return jsonify({"msg": "整散品名不一致，不能自动关联"}), 400
    try:
        if any(not isinstance(data.get(k), str) or not 1 <= len(data[k]) <= 50
               for k in ("pack_specification", "min_sale_unit")):
            raise ValueError
        spec = validate_pack_spec(data.get("pack_specification"))
        if previous and (spec["pack_amount"], spec["unit_name"]) != (previous.pack_amount, previous.unit_name):
            raise ValueError
        unit = parse_min_sale_unit(data.get("min_sale_unit"))
        if len(unit["unit_name"]) > 10 or len(spec["pack_unit"]) > 10 or len(pack.name) > 125:
            raise ValueError
        price = _parse_nonnegative_money(data.get("min_sale_price"), "min_sale_price")
        if (pack.unit and pack.unit != spec["pack_unit"]) or (retail and retail.unit and retail.unit != unit["unit_name"]):
            raise ValueError
        if retail and retail.price != price:
            raise ValueError
        for row, parse, parsed in [(pack, validate_pack_spec, spec), (retail, parse_min_sale_unit, unit)]:
            if row and row.specification:
                try:
                    original = parse(row.specification)
                except ValidationError:
                    continue
                if parsed != original:
                    raise ValueError
    except (ValidationError, ValueError, TypeError):
        return jsonify({"msg": "请核对整散包装规格、计量单位及原散售价"}), 400
    if PrescriptionItem.query.join(Visit, Visit.id == PrescriptionItem.visit_id).filter(
        PrescriptionItem.drug_id.in_(ids),
        or_(Visit.status.in_([VISIT_STATUS_PENDING, VISIT_STATUS_NURSE_VERIFIED]), Visit.delivery_state == "waiting")
    ).first():
        return jsonify({"msg": "仍有未完成处方，请处理后再关联"}), 409
    payload = dict(data, retail_enabled=True, pack_price=pack.price, purchase_price=pack.purchase_price or 0)
    try:
        # Keep prior movements on their original pack-only ledger.
        if previous:
            previous.total_units = 0
        response, status = _register_batch(payload, pack.name, batch.strip(), pack.stock, get_jwt_identity(),
                                           (pack, retail) if retail else (pack,))
        if status != 201:
            db.session.rollback()
        return response, status
    except Exception:
        db.session.rollback()
        raise


def _register_batch(data, name, batch_no, inbound_qty, user_id, sources=()):
    pack_spec = (data.get("pack_specification") or "").strip()
    try:
        pack_meta = validate_pack_spec(pack_spec)
    except ValidationError as e:
        return jsonify({"msg": e.message, "field": e.field}), 400

    manufacturer = dosage_form = None
    if data.get("verified_identity"):
        manufacturer, dosage_form = data.get("manufacturer"), data.get("dosage_form")
        import re
        strength = re.match(r"^([0-9]+(?:\.[0-9]+)?)(mg|g|μg|IU|mL|U|%)×", pack_spec)
        if (data["verified_identity"] is not True or not strength or float(strength[1]) <= 0
                or not isinstance(manufacturer, str) or not 0 < len(manufacturer.strip()) <= 128
                or not isinstance(dosage_form, str) or not 0 < len(dosage_form.strip()) <= 50):
            return jsonify({"msg": "跨批核验须填写厂家、剂型和含量规格"}), 400
        manufacturer, dosage_form = manufacturer.strip(), dosage_form.strip()

    pack_amount = pack_meta["pack_amount"]
    unit_name = pack_meta["unit_name"]
    pack_unit = pack_meta["pack_unit"]

    retail_enabled = bool(data.get("retail_enabled"))
    min_sale_unit = data.get("min_sale_unit")
    min_sale_price = data.get("min_sale_price")
    retail_amount = None
    retail_unit_text = None

    if retail_enabled:
        try:
            retail_meta = parse_min_sale_unit(min_sale_unit)
        except ValidationError as e:
            return jsonify({"msg": e.message, "field": e.field}), 400
        if retail_meta["unit_name"] != unit_name:
            return jsonify({"msg": "min_sale_unit unit mismatch with pack_specification", "field": "min_sale_unit"}), 400
        retail_amount = retail_meta["min_sale_amount"]
        retail_unit_text = f"{retail_amount}{unit_name}"
        if min_sale_price is None:
            return jsonify({"msg": "min_sale_price is required when retail_enabled", "field": "min_sale_price"}), 400

    try:
        prices = validate_prices(data.get("pack_price"), min_sale_price if retail_enabled else None, pack_amount, retail_amount or 1)
        purchase_price_val = _parse_nonnegative_money(
            data.get("purchase_price"), "purchase_price"
        )
    except ValidationError as e:
        extra = {"msg": e.message, "field": e.field}
        if e.field == "min_sale_price" and retail_enabled:
            extra["threshold"] = float(data.get("pack_price") or 0) * (float(retail_amount) / float(pack_amount))
        return jsonify(extra), 400
    except ValueError:
        return jsonify({"msg": "Invalid purchase_price", "field": "purchase_price"}), 400

    try:
        if sources:
            total = inbound_qty * pack_amount + data["expected_portions"] * retail_amount
            qty_info = dict(packs=inbound_qty, total_units=total, retail_units=total // retail_amount)
        else:
            qty_info = compute_initial_stocks(inbound_qty, pack_amount, retail_amount if retail_enabled else None)
        if qty_info["total_units"] > _MAX_STOCK_VALUE or pack_amount > _MAX_STOCK_VALUE:
            return jsonify({"msg": "包装量或库存超出系统上限"}), 400
    except ValidationError as e:
        return jsonify({"msg": e.message, "field": e.field}), 400

    # 解析有效期
    expiry_val = None
    expiry_str = (data.get("expiry_date") or "").strip()
    if expiry_str:
        try:
            expiry_val = datetime.strptime(expiry_str, "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"msg": "Invalid expiry_date format, use YYYY-MM-DD"}), 400
        if expiry_val < local_now().date():
            return jsonify({"msg": "expiry_date cannot be in the past"}), 400

    group_code = new_group_code()
    for source in sources:
        db.session.add(InventoryRecord(
            drug_id=source.id, nurse_id=int(user_id), old_stock=source.stock, new_stock=0,
            operation_type=INVENTORY_OPERATION_ADJUSTMENT, remark=f"整散转出 {group_code}", timestamp=utcnow(),
        ))
        source.stock, source.status, source.variant_type = 0, 0, "transferred"
    db.session.flush()
    existing_pack = Drug.query.filter(
        Drug.type == 1,
        Drug.name == name,
        Drug.specification == pack_spec,
        Drug.batch_no == batch_no,
        Drug.status == 1,
        or_(Drug.variant_type == "pack", Drug.variant_type.is_(None)),
    ).first()
    if existing_pack:
        return jsonify({"msg": "Duplicate drug batch (pack)", "data": {"drug_id": existing_pack.id}}), 409

    base_name = name

    pack_drug = Drug(
        name=name,
        base_name=base_name,
        type=1,
        specification=pack_spec,
        unit=pack_unit,
        price=prices["pack_price"],
        purchase_price=purchase_price_val,
        stock=qty_info["packs"],
        status=1,
        batch_no=batch_no,
        inbound_at=utcnow(),
        variant_type="pack",
        stock_group_code=group_code,
        unit_amount=pack_amount,
        expiry_date=expiry_val,
    )
    db.session.add(pack_drug)
    db.session.flush()

    retail_drug = None
    if retail_enabled:
        existing_retail = Drug.query.filter_by(
            type=1,
            name=f"{name}(散)",
            specification=retail_unit_text,
            batch_no=batch_no,
            status=1,
            variant_type="retail",
        ).first()
        if existing_retail:
            return jsonify({"msg": "Duplicate drug batch (retail)", "data": {"drug_id": existing_retail.id}}), 409

        retail_drug = Drug(
            name=f"{name}(散)",
            base_name=base_name,
            type=1,
            specification=retail_unit_text,
            unit=unit_name,
            price=prices["min_sale_price"],
            purchase_price=round(
                purchase_price_val * float(retail_amount) / float(pack_amount), 2
            ),
            stock=int(qty_info["retail_units"] or 0),
            status=1,
            batch_no=batch_no,
            inbound_at=utcnow(),
            variant_type="retail",
            stock_group_code=group_code,
            unit_amount=retail_amount,
            expiry_date=expiry_val,
        )
        db.session.add(retail_drug)
        db.session.flush()

    group = DrugStockGroup(
        manufacturer=manufacturer, dosage_form=dosage_form,
        group_code=group_code,
        batch_no=batch_no,
        base_name=base_name,
        unit_name=unit_name,
        total_units=qty_info["total_units"],
        pack_amount=pack_amount,
        retail_amount=retail_amount,
        pack_drug_id=pack_drug.id,
        retail_drug_id=retail_drug.id if retail_drug else None,
        created_by=int(user_id) if user_id is not None else None,
    )
    db.session.add(group)
    db.session.flush()

    if sources:
        pack_drug.storage_location = sources[0].storage_location
        retail_drug.storage_location = sources[-1].storage_location
    operation = INVENTORY_OPERATION_ADJUSTMENT if sources else INVENTORY_OPERATION_INBOUND
    action = "整散转入" if sources else "入库"
    pack_old = 0
    if retail_drug is not None:
        retail_old = 0
    else:
        retail_old = None

    now = utcnow()
    db.session.add(
        InventoryRecord(
            drug_id=pack_drug.id,
            nurse_id=int(user_id),
            old_stock=pack_old,
            new_stock=pack_drug.stock,
            operation_type=operation,
            remark=f"{action} 批次:{batch_no}",
            timestamp=now,
        )
    )
    if retail_drug is not None:
        db.session.add(
            InventoryRecord(
                drug_id=retail_drug.id,
                nurse_id=int(user_id),
                old_stock=retail_old,
                new_stock=retail_drug.stock,
                operation_type=operation,
                remark=f"{action}(散) 批次:{batch_no}",
                timestamp=now,
            )
        )

    log = OperationLog(
        user_id=int(user_id),
        action_type='stock_transfer' if sources else 'nurse_inbound',
        target_type='drug',
        target_id=pack_drug.id,
        summary=f"{action}药品: {base_name} ({pack_spec}) 批次:{batch_no}",
        details=json.dumps({
            "source_ids": [row.id for row in sources],
            "base_name": base_name,
            "pack_spec": pack_spec,
            "batch_no": batch_no,
            "pack_drug_id": pack_drug.id,
            "retail_drug_id": retail_drug.id if retail_drug else None,
        }, ensure_ascii=False)
    )
    db.session.add(log)
    db.session.commit()

    resp = {"group_code": group_code, "pack_drug_id": pack_drug.id}
    if retail_drug is not None:
        resp["retail_drug_id"] = retail_drug.id
    return jsonify({"data": resp}), 201


@bp.get("/nurse/internal-issues")
@role_required(["nurse", "admin"])
def internal_history():
    query = InternalIssue.query.options(db.joinedload(InternalIssue.drug))
    if request.args.get("open") == "1":
        query = query.filter(InternalIssue.quantity > InternalIssue.returned + InternalIssue.consumed)
    page = query.order_by(InternalIssue.id.desc()).paginate(per_page=30, error_out=False)
    return jsonify(data=dict(total=page.total, rows=[
        dict(id=x.id, name=x.drug.name, batch=x.drug.batch_no, specification=x.drug.specification,
             department=x.department, recipient=x.recipient, created_at=_format_local_dt(x.created_at),
             quantity=x.quantity, returned=x.returned, consumed=x.consumed, remaining=x.remaining,
             kind=x.kind, cost=round(x.consumed * x.unit_cost, 2)) for x in page.items]))


@bp.post("/nurse/internal-issues")
@bp.post("/nurse/internal-issues/<int:key>")
@role_required("nurse")
@serialized_stock_mutation
def internal_issue(key=None):
    data = request.get_json()
    if not isinstance(data, dict) or type(data.get("quantity")) is not int or data["quantity"] <= 0:
        return jsonify(msg="请输入正整数数量"), 400
    quantity = data["quantity"]
    actor = int(get_jwt_identity())
    if key is None:
        action = data.get("kind")
        if (action not in ("loan", "issue") or type(data.get("drug_id")) is not int
                or any(not isinstance(data.get(k), str) or not 0 < len(data[k].strip()) <= 80
                       for k in ("department", "recipient"))):
            return jsonify(msg="请选择批次、用途并填写科室和经办人"), 400
        drug_id = data["drug_id"]
    else:
        action = data.get("action")
        record = InternalIssue.query.filter_by(id=key).with_for_update().populate_existing().first_or_404()
        if (not record.remaining or type(data.get("remaining")) is not int
                or data["remaining"] != record.remaining):
            return jsonify(msg="借用余额已变化，请刷新"), 409
        if action not in ("return", "consume") or quantity > record.remaining:
            return jsonify(msg="请核对未还数量"), 400
        drug_id = record.drug_id

    drug = Drug.query.filter_by(id=drug_id).with_for_update().populate_existing().first_or_404()
    if drug.type not in (1, 3) or drug.variant_type == "transferred":
        return jsonify(msg="只支持在库药品和耗材"), 400
    group = None
    if drug.stock_group_code:
        group = DrugStockGroup.query.filter_by(group_code=drug.stock_group_code).with_for_update().one()
    primary = group.pack_drug if group else drug
    try:
        if key is None:
            if type(data.get("version")) is not int or data["version"] != primary.version:
                return jsonify(msg="库存已变化，请刷新"), 409
            plans = check_stock([(drug, quantity, False)])
            cost = float(primary.purchase_price or 0)
            if group:
                after = plans[group.group_code][1].after
                cost = cost * drug.unit_amount / group.pack_amount
            record = InternalIssue(drug_id=drug.id, nurse_id=actor, kind=action, created_at=utcnow(),
                                   department=data["department"].strip(), recipient=data["recipient"].strip(),
                                   quantity=quantity, returned=0, consumed=quantity if action == "issue" else 0,
                                   unit_cost=cost)
            db.session.add(record)
            db.session.flush()
        elif action == "return":
            if (data.get("checked") is not True or drug.status != 1 or primary.status != 1
                    or (drug.expiry_date and drug.expiry_date < local_now().date())):
                return jsonify(msg="请核对批次、效期、包装和可用状态，异常物品不得回库"), 400
            if group:
                current = batch_stock(group)
                if not current.expiry_date or drug.id not in (group.pack_drug_id, group.retail_drug_id):
                    raise ValueError("请核实原批次和效期")
                sealed = quantity if drug.id == group.pack_drug_id else 0
                after = replace(current, total_units=current.total_units + drug.unit_amount * quantity,
                                sealed_packs=current.sealed_packs + sealed)
            record.returned += quantity
        else:
            record.consumed += quantity

        remark = f"内部 {action} #{record.id} × {quantity}"
        db.session.add(OperationLog(user_id=actor, action_type="internal_" + action, target_type="internal_issue",
                                    target_id=record.id, summary=remark))
        if action == "consume":
            db.session.commit()
        elif group:
            if after.total_units > _MAX_STOCK_VALUE:
                raise ValueError("库存超过上限")
            _save_group_counts(group, after, "internal_" + action, remark)
        else:
            old = drug.stock
            drug.stock += quantity if action == "return" else -quantity
            if drug.stock > _MAX_STOCK_VALUE:
                raise ValueError("库存超过上限")
            db.session.add(InventoryRecord(drug_id=drug.id, nurse_id=actor, old_stock=old, new_stock=drug.stock,
                                           operation_type="internal_" + action, remark=remark))
            db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify(msg=str(exc)), 400
    return jsonify(data=dict(id=record.id, remaining=record.remaining)), 201 if key is None else 200


@bp.route('/nurse/supplier-return', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def supplier_return():
    data = request.get_json()
    if not isinstance(data, dict) or type(data.get("drug_id")) is not int:
        return jsonify({"msg": "请选择退供批次"}), 400
    row = Drug.query.filter_by(id=data["drug_id"]).with_for_update().populate_existing().first_or_404()
    if type(data.get("version")) is not int or data["version"] != row.version:
        return jsonify({"msg": "库存已变化，请刷新核对"}), 409
    action, qty, reason = data.get("action"), data.get("quantity"), data.get("reason")
    if (row.type not in (1, 3) or row.variant_type in ("retail", "transferred")
            or action not in ("freeze", "release", "confirm") or type(qty) is not int or qty < 1
            or not isinstance(reason, str) or not reason.strip() or len(reason) > 150):
        return jsonify({"msg": "请核对退供单位、数量与原因"}), 400
    actor = int(get_jwt_identity())
    free, conflicts = availability([row])
    if action == "freeze":
        if row.supplier_hold or qty > free[row.id]:
            return jsonify({"msg": "已有冻结或可退库存不足"}), 400
        row.supplier_hold = qty
    else:
        if qty != row.supplier_hold:
            return jsonify({"msg": "请核对当前冻结数量"}), 400
        if action == "confirm":
            if row.id in conflicts or qty > row.stock:
                return jsonify({"msg": "实存与占用冲突，请先复盘"}), 400
            if row.stock_group_code:
                group = DrugStockGroup.query.filter_by(group_code=row.stock_group_code).with_for_update().one()
                if row.id != group.pack_drug_id:
                    return jsonify({"msg": "只允许退供原封包装"}), 400
                try:
                    before = batch_stock(group)
                    after = replace(before, total_units=before.total_units - qty * before.pack_amount,
                                    sealed_packs=before.sealed_packs - qty)
                except ValueError as exc:
                    return jsonify({"msg": str(exc)}), 400
            else:
                db.session.add(InventoryRecord(drug_id=row.id, nurse_id=actor, old_stock=row.stock,
                                               new_stock=row.stock - qty, operation_type="supplier_return",
                                               remark=_inventory_remark("确认退供 " + reason)))
                row.stock -= qty
        row.supplier_hold = 0
    db.session.add(OperationLog(user_id=actor, target_type="drug", target_id=row.id,
                                action_type="supplier_" + action, summary=f"退供 {row.batch_no} × {qty}",
                                details=json.dumps(dict(reason=reason, quantity=qty, version=data["version"]),
                                                   ensure_ascii=False)))
    if action == "confirm" and row.stock_group_code:
        try:
            _save_group_counts(group, after, "supplier_return", "确认退供 " + reason)
        except ValueError as exc:
            db.session.rollback()
            return jsonify({"msg": str(exc)}), 409
    else:
        db.session.commit()
    return jsonify({"msg": "退供状态已更新"})


@bp.route('/nurse/inventory', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def update_inventory():
    data = request.get_json() or {}
    drug_id = data.get('drug_id')
    new_stock = data.get('new_stock')
    remark = data.get('remark')

    if drug_id is None or new_stock is None or not remark:
        return jsonify({"msg": "Missing required fields"}), 400

    if isinstance(new_stock, bool) or (isinstance(new_stock, float) and not new_stock.is_integer()):
        return jsonify({"msg": "Invalid stock", "field": "new_stock"}), 400
    try:
        new_stock = int(new_stock)
    except (TypeError, ValueError):
        return jsonify({"msg": "Invalid stock", "field": "new_stock"}), 400
    if new_stock > _MAX_STOCK_VALUE:
        return jsonify({"msg": "Stock exceeds maximum", "field": "new_stock"}), 400
    if new_stock < 0:
        return jsonify({"msg": "Stock cannot be negative", "field": "new_stock"}), 400

    drug = Drug.query.filter_by(id=drug_id).with_for_update().first_or_404()
    user_id = get_jwt_identity()
    if drug.stock_group_code or drug.variant_type == "transferred":
        return jsonify({"msg": "Grouped stock item cannot be adjusted via inventory endpoint"}), 400
    if type(data.get("version")) is not int or data["version"] != drug.version:
        return jsonify({"msg": "请刷新库存后重新盘点"}), 409

    try:
        record = InventoryRecord(
            drug_id=drug.id,
            nurse_id=int(user_id),
            old_stock=int(drug.stock or 0),
            new_stock=new_stock,
            operation_type=INVENTORY_OPERATION_ADJUSTMENT,
            remark=_inventory_remark(f"盘点调整: {remark}"),
        )
        db.session.add(record)

        drug.stock = new_stock

        log = OperationLog(
            user_id=int(user_id),
            action_type='nurse_inventory_adjust',
            target_type='drug',
            target_id=drug_id,
            summary=f"库存调整: {drug.name} {record.old_stock}→{new_stock}",
            details=json.dumps({
                "drug_name": drug.name,
                "old_stock": record.old_stock,
                "new_stock": new_stock,
                "remark": remark
            }, ensure_ascii=False)
        )
        db.session.add(log)
        db.session.commit()

        return jsonify({"msg": "Inventory updated successfully"}), 200
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Inventory update failed: drug_id=%s", drug_id)
        return jsonify({"msg": "库存调整失败，请稍后重试"}), 500

def _save_group_counts(group, after, operation, remark, key=None, digest=None):
    before = [(drug, drug.stock) for drug in (group.pack_drug, group.retail_drug) if drug]
    primary, _ = _stock_group_ledger_variant(group)
    delta = after.total_units - group.total_units
    sealed = after.sealed_packs - group.pack_drug.stock
    if operation in (INVENTORY_OPERATION_INBOUND, INVENTORY_OPERATION_ADJUSTMENT):
        action = "stock_refill" if operation == INVENTORY_OPERATION_INBOUND else "stock_count"
        db.session.add(OperationLog(
            user_id=int(get_jwt_identity()), action_type=action, target_type="drug", target_id=group.pack_drug_id,
            summary=f"{group.base_name} 批次 {group.batch_no} 实存 {group.total_units} → {after.total_units}"[:200],
            details=json.dumps(dict(group_code=group.group_code, batch_no=group.batch_no, request_id=key,
                                    before_units=group.total_units, after_units=after.total_units,
                                    before_packs=group.pack_drug.stock, after_packs=after.sealed_packs,
                                    unit=group.unit_name, remark=_inventory_remark(remark)), ensure_ascii=False),
        ))
    apply_stock(group, after)
    now = utcnow()
    for drug, old in before:
        db.session.add(InventoryRecord(
            drug_id=drug.id, nurse_id=int(get_jwt_identity()), old_stock=old, new_stock=drug.stock,
            request_id=key if drug.id == primary.id else None,
            request_hash=digest if drug.id == primary.id else None,
            base_delta=delta if drug.id == primary.id else 0,
            sealed_delta=sealed if drug.id == primary.id else 0,
            operation_type=operation, remark=_inventory_remark(remark), timestamp=now,
        ))
    db.session.commit()


@bp.route('/nurse/inventory/refill', methods=['POST'])
@bp.route('/nurse/inventory/group', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def update_group_inventory():
    data = request.get_json()
    if not isinstance(data, dict) or not isinstance(data.get("group_code"), str):
        return jsonify({"msg": "缺少库存组"}), 400
    group = DrugStockGroup.query.filter_by(group_code=data["group_code"]).with_for_update().first()
    if not group:
        return jsonify({"msg": "Stock group not found"}), 404
    try:
        stock = batch_stock(group)
        refill = request.path.endswith('/refill')
        physical = "actual_loose_units" in data
        if refill:
            digest, replay, error = refill_request(data, group.pack_drug_id, get_jwt_identity())
            if error:
                return error
            if replay:
                return jsonify({"msg": "库存已更新"}), 200
        if data.get("version") != group.pack_drug.version or type(data.get("version")) is not int:
            return jsonify({"msg": "库存版本已变化，请刷新后重新盘点"}), 409
        if refill or physical:
            if any(type(data.get(k)) is not int for k in ("expected_packs", "expected_units")):
                raise ValueError("缺少盘点前库存")
            if (data["expected_packs"], data["expected_units"]) != (stock.sealed_packs, stock.total_units):
                return jsonify({"msg": "库存已变化，请刷新后重新核对"}), 409
        if refill:
            if (not group.batch_no or data.get("batch_no") != group.batch_no
                    or not stock.expiry_date or stock.expiry_date < local_now().date()
                    or data.get("expiry_date") != stock.expiry_date.isoformat()
                    or group.pack_drug.status != 1):
                raise ValueError("补货须核对原批号和有效期，异批次请新建入库")
            after = stock.receive(data.get("packs"))
            _save_group_counts(group, after, INVENTORY_OPERATION_INBOUND, f"同批补货 {group.batch_no}", data["request_id"], digest)
        else:
            remark = data.get("remark")
            packs = data.get("actual_packs")
            if not isinstance(remark, str) or not remark.strip() or type(packs) is not int or packs < 0:
                raise ValueError("请填写原封整装数量和盘点原因")
            if physical:
                loose = data["actual_loose_units"]
                if "actual_retail_units" in data or type(loose) is not int or loose < 0:
                    raise ValueError("请按最小单位填写散存")
            else:
                # Earlier clients submit a remainder in sale portions.
                portions = data.get("actual_retail_units")
                if type(portions) is not int or portions < 0:
                    raise ValueError("零售份数需为非负整数")
                loose = portions * (stock.retail_amount or 1)
                if loose >= stock.pack_amount:
                    raise ValueError("请使用新版联合盘点登记全部散存")
            if loose and not stock.retail_amount:
                raise ValueError("该批次未启用拆零")
            total = packs * stock.pack_amount + loose
            if total > _MAX_STOCK_VALUE:
                raise ValueError("盘点后库存数量超过系统上限")
            after = replace(stock, total_units=total, sealed_packs=packs)
            if data.get("expiry_date"):
                expiry = date.fromisoformat(str(data["expiry_date"]))
                if stock.expiry_date and stock.expiry_date != expiry:
                    raise ValueError("不可通过盘点修改已有有效期")
                group.pack_drug.expiry_date = expiry
                if group.retail_drug:
                    group.retail_drug.expiry_date = expiry
                remark = f"效期 {expiry} {remark}"
            _save_group_counts(group, after, INVENTORY_OPERATION_ADJUSTMENT, f"联合盘点({remark})")
        return jsonify({"msg": "库存已更新"}), 200
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"msg": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Group inventory update failed")
        return jsonify({"msg": "库存组更新失败，请稍后重试"}), 500


@bp.route('/nurse/inventory/records', methods=['GET'])
@role_required(['nurse', 'admin'])
def get_inventory_records():
    page, per_page = parse_pagination()

    query = InventoryRecord.query.order_by(InventoryRecord.timestamp.desc(), InventoryRecord.id.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    data = []
    for record in pagination.items:
        data.append({
            "id": record.id,
            "drug_name": record.drug.name if record.drug else "Unknown",
            "specification": record.drug.specification if record.drug else "-",
            "nurse_name": record.nurse.real_name if record.nurse else "Unknown",
            "old_stock": record.old_stock,
            "new_stock": record.new_stock,
            "operation_type": record.operation_type,
            "remark": record.remark,
            "timestamp": _format_local_dt(record.timestamp, "%Y-%m-%d %H:%M:%S")
        })

    return jsonify({
        "data": data,
        "meta": {
            "page": page,
            "per_page": per_page,
            "total": pagination.total
        }
    }), 200


def _compute_monthly_report(start_date_str, end_date_str, *, include_evidence=False):
    """Calculate inventory movement using local-day, half-open boundaries."""
    try:
        start_dt = datetime.strptime(start_date_str, '%Y-%m-%d')
        end_dt = datetime.strptime(end_date_str, '%Y-%m-%d')
    except (ValueError, TypeError):
        return None, "Invalid date format, use YYYY-MM-DD"

    start_date = start_dt.date()
    end_date = end_dt.date()
    if start_date > end_date:
        return None, "start_date must not be later than end_date"

    # Snapshots are taken at local midnight, so the end-of-day snapshot belongs
    # to the following calendar date.
    try:
        start_datetime_utc = local_naive_to_utc(start_dt)
        end_exclusive_utc = local_naive_to_utc(end_dt + timedelta(days=1))
        closing_snapshot_date = end_date + timedelta(days=1)
    except OverflowError:
        return None, "Date range out of bounds"
    report_today = local_now().date()

    # Historical reports must retain disabled items that had movements.
    drugs = Drug.query.filter(
        or_(Drug.type.in_([1, 3]), Drug.type.is_(None))
    ).order_by(
        *nulls_last_asc(Drug.storage_location),
        Drug.id.asc(),
    ).all()

    if not drugs:
        return [], None

    drug_ids = [d.id for d in drugs]
    drug_map = {d.id: d for d in drugs}
    group_codes = {drug.stock_group_code for drug in drugs if drug.stock_group_code}
    stock_groups = (
        DrugStockGroup.query.filter(DrugStockGroup.group_code.in_(group_codes)).all()
        if group_codes else []
    )
    group_map = {group.group_code: group for group in stock_groups}

    legacy_remark = func.coalesce(InventoryRecord.remark, '')
    legacy_inbound_text = or_(
        legacy_remark.like('入库%'),
        legacy_remark.like('初始入库%'),
        legacy_remark.like('CSV批量入库%'),
        legacy_remark.like('CSV初始入库%'),
        legacy_remark.like('Excel批量初始入库%'),
    )
    inbound_condition = or_(
        InventoryRecord.operation_type == INVENTORY_OPERATION_INBOUND,
        and_(InventoryRecord.operation_type.is_(None), legacy_inbound_text),
    )
    adjustment_condition = or_(
        and_(
            InventoryRecord.operation_type.isnot(None),
            InventoryRecord.operation_type != INVENTORY_OPERATION_INBOUND,
            InventoryRecord.operation_type != INVENTORY_OPERATION_DISPENSE,
        ),
        and_(InventoryRecord.operation_type.is_(None), ~legacy_inbound_text),
    )
    non_dispense_condition = or_(
        InventoryRecord.operation_type.is_(None),
        InventoryRecord.operation_type != INVENTORY_OPERATION_DISPENSE,
    )

    def inventory_delta_map(lower_bound, upper_bound=None, operation_condition=None):
        query = db.session.query(
            InventoryRecord.drug_id,
            func.sum(func.coalesce(InventoryRecord.base_delta,
                                    (InventoryRecord.new_stock - InventoryRecord.old_stock)
                                    * func.coalesce(Drug.unit_amount, 1))),
        ).join(Drug, Drug.id == InventoryRecord.drug_id).filter(
            InventoryRecord.drug_id.in_(drug_ids),
            InventoryRecord.timestamp >= lower_bound,
        )
        if upper_bound is not None:
            query = query.filter(InventoryRecord.timestamp < upper_bound)
        if operation_condition is not None:
            query = query.filter(operation_condition)
        else:
            query = query.filter(non_dispense_condition)
        rows = query.group_by(InventoryRecord.drug_id).all()
        return {drug_id: int(delta or 0) for drug_id, delta in rows}

    inbound_map = inventory_delta_map(
        start_datetime_utc, end_exclusive_utc, inbound_condition
    )
    adjustment_map = inventory_delta_map(
        start_datetime_utc, end_exclusive_utc, adjustment_condition
    )
    ir_after_end_map = inventory_delta_map(end_exclusive_utc)
    ir_after_start_map = inventory_delta_map(start_datetime_utc)

    def group_unit_amount(drug):
        amount = int(drug.unit_amount or 0)
        if amount > 0:
            return amount
        group = group_map.get(drug.stock_group_code)
        if not group:
            return 0
        if drug.id == group.pack_drug_id:
            return int(group.pack_amount or 0)
        if drug.id == group.retail_drug_id:
            return int(group.retail_amount or 0)
        return 0

    def outbound_maps(lower_bound, upper_bound=None):
        ordinary = {}
        grouped = {}

        ledger_query = db.session.query(
            InventoryRecord.drug_id,
            func.sum(InventoryRecord.old_stock - InventoryRecord.new_stock),
        ).filter(
            InventoryRecord.drug_id.in_(drug_ids),
            InventoryRecord.operation_type == INVENTORY_OPERATION_DISPENSE,
            InventoryRecord.timestamp >= lower_bound,
        )
        if upper_bound is not None:
            ledger_query = ledger_query.filter(InventoryRecord.timestamp < upper_bound)
        for drug_id, quantity in ledger_query.group_by(InventoryRecord.drug_id).all():
            drug = drug_map.get(drug_id)
            deduction = int(quantity or 0)
            if not drug or deduction <= 0:
                continue
            if drug.stock_group_code:
                deduction *= group_unit_amount(drug)
                grouped[drug.stock_group_code] = grouped.get(drug.stock_group_code, 0) + deduction
            else:
                ordinary[drug_id] = ordinary.get(drug_id, 0) + deduction

        ledger_visits = db.session.query(InventoryRecord.visit_id).filter(
            InventoryRecord.operation_type == INVENTORY_OPERATION_DISPENSE,
            InventoryRecord.visit_id.isnot(None),
        )
        legacy_query = (
            db.session.query(
                PrescriptionItem.drug_id,
                PrescriptionItem.quantity,
                PrescriptionItem.is_scattered,
            )
            .join(Visit, PrescriptionItem.visit_id == Visit.id)
            .join(Payment, Payment.visit_id == Visit.id)
            .filter(
                PrescriptionItem.drug_id.in_(drug_ids),
                Visit.status == VISIT_STATUS_COMPLETED,
                Visit.delivery_state.is_(None),
                Payment.payment_date >= lower_bound,
                ~PrescriptionItem.visit_id.in_(ledger_visits),
            )
        )
        if upper_bound is not None:
            legacy_query = legacy_query.filter(Payment.payment_date < upper_bound)

        for drug_id, quantity, is_scattered in legacy_query.all():
            drug = drug_map.get(drug_id)
            if not drug:
                continue
            if drug.stock_group_code:
                deduction = int(quantity or 0) * group_unit_amount(drug)
                grouped[drug.stock_group_code] = grouped.get(drug.stock_group_code, 0) + deduction
            else:
                deduction = _calc_deduction(drug, quantity, is_scattered)
                ordinary[drug_id] = ordinary.get(drug_id, 0) + deduction
        return ordinary, grouped

    outbound_map, group_outbound_map = outbound_maps(
        start_datetime_utc, end_exclusive_utc
    )
    disp_after_end_map, group_disp_after_end_map = outbound_maps(end_exclusive_utc)
    disp_after_start_map, group_disp_after_start_map = outbound_maps(start_datetime_utc)

    def normalized_snapshot_map(snapshot_date):
        snapshots = DailyStockSnapshot.query.filter_by(date=snapshot_date).order_by(
            DailyStockSnapshot.created_at
        ).all()
        values = {}
        for snap in snapshots:
            drug = drug_map.get(snap.drug_id)
            factor = group_unit_amount(drug) if drug and drug.stock_group_code else 1
            values[snap.drug_id] = snap.base_units if snap.base_units is not None else int(snap.stock or 0) * factor
        boundary_utc = local_naive_to_utc(
            datetime.combine(snapshot_date, datetime.min.time())
        )
        # 同一批快照复用修正结果，晚采集的快照不能影响前一批。
        previous_cutoff = None
        for snapshot in snapshots:
            captured_at = snapshot.created_at
            if not captured_at:
                continue
            if captured_at.tzinfo is not None:
                captured_at = captured_at.astimezone(timezone.utc).replace(tzinfo=None)
            if captured_at <= boundary_utc:
                continue
            if captured_at != previous_cutoff:
                correction_end = captured_at + timedelta(microseconds=1)
                inventory_corrections = inventory_delta_map(boundary_utc, correction_end)
                outbound_corrections, group_outbound_corrections = outbound_maps(
                    boundary_utc, correction_end
                )
                previous_cutoff = captured_at
            drug = drug_map.get(snapshot.drug_id)
            if not drug:
                continue
            if not drug.stock_group_code:
                values[drug.id] = (
                    int(snapshot.stock or 0)
                    - inventory_corrections.get(drug.id, 0)
                    + outbound_corrections.get(drug.id, 0)
                )
                continue

            group = group_map.get(drug.stock_group_code)
            if not group:
                continue
            primary_drug, primary_amount = _stock_group_ledger_variant(group)
            if drug.id != primary_drug.id:
                continue
            outbound_units = group_outbound_corrections.get(group.group_code, 0)
            values[drug.id] += outbound_units - inventory_corrections.get(drug.id, 0)
        return values

    start_snapshots = normalized_snapshot_map(start_date)
    end_snapshots = normalized_snapshot_map(closing_snapshot_date)

    result = []
    for drug in drugs:
        if drug.stock_group_code:
            continue
        current_stock = int(drug.stock or 0)

        opening_stock = start_snapshots.get(drug.id)
        if opening_stock is None:
            opening_stock = current_stock - ir_after_start_map.get(drug.id, 0) + disp_after_start_map.get(drug.id, 0)

        if end_date >= report_today:
            closing_stock = current_stock
        else:
            closing_stock = end_snapshots.get(drug.id)
            if closing_stock is None:
                closing_stock = current_stock - ir_after_end_map.get(drug.id, 0) + disp_after_end_map.get(drug.id, 0)
        inbound = inbound_map.get(drug.id, 0)
        outbound = outbound_map.get(drug.id, 0)
        adjustment = adjustment_map.get(drug.id, 0)

        if inbound == 0 and outbound == 0 and adjustment == 0 and opening_stock == 0 and closing_stock == 0:
            continue

        purchase_price = float(drug.purchase_price or 0)
        result.append({
            "drug_id": drug.id,
            "drug_name": drug.name,
            "type": drug.type,
            "variant_type": drug.variant_type,
            "specification": drug.specification,
            "purchase_price": purchase_price,
            "valuation_included": True,
            "unit": drug.unit,
            "opening_stock": opening_stock,
            "inbound": inbound,
            "outbound": outbound,
            "adjustment": adjustment,
            "closing_stock": closing_stock,
            "inbound_amount": round(purchase_price * inbound, 2),
            "current_stock_amount": round(purchase_price * closing_stock, 2),
            "storage_location": drug.storage_location,
        })
        if include_evidence:
            result[-1].update(batch_no=drug.batch_no,
                              snapshots_complete=drug.id in start_snapshots and drug.id in end_snapshots)

    sorted_groups = sorted(
        stock_groups,
        key=lambda group: (
            (group.pack_drug.storage_location if group.pack_drug else None) is None,
            group.pack_drug.storage_location if group.pack_drug and group.pack_drug.storage_location else '',
            group.id,
        ),
    )
    for group in sorted_groups:
        pack_amount = int(group.pack_amount or 0)
        if pack_amount <= 0:
            continue
        use_retail = bool(group.retail_drug_id and group.retail_amount and group.retail_drug)
        primary_drug = group.retail_drug if use_retail else group.pack_drug
        primary_amount = int(group.retail_amount or 0) if use_retail else pack_amount
        if not primary_drug or primary_amount <= 0:
            continue

        current_stock = int(group.total_units or 0)
        opening_snapshot = start_snapshots.get(primary_drug.id)
        opening_stock = (
            int(opening_snapshot)
            if opening_snapshot is not None
            else current_stock
            - ir_after_start_map.get(primary_drug.id, 0)
            + group_disp_after_start_map.get(group.group_code, 0)
        )

        if end_date >= report_today:
            closing_stock = current_stock
        else:
            closing_snapshot = end_snapshots.get(primary_drug.id)
            closing_stock = (
                int(closing_snapshot)
                if closing_snapshot is not None
                else current_stock
                - ir_after_end_map.get(primary_drug.id, 0)
                + group_disp_after_end_map.get(group.group_code, 0)
            )

        inbound = inbound_map.get(primary_drug.id, 0)
        adjustment = adjustment_map.get(primary_drug.id, 0)
        outbound = group_outbound_map.get(group.group_code, 0)
        if inbound == 0 and outbound == 0 and adjustment == 0 and opening_stock == 0 and closing_stock == 0:
            continue

        pack_drug = group.pack_drug or primary_drug
        unit_purchase_price = round(
            float(pack_drug.purchase_price or 0) / float(pack_amount),
            6,
        )
        result.append({
            "drug_id": pack_drug.id,
            "stock_group_code": group.group_code,
            "drug_name": group.base_name or pack_drug.name,
            "type": pack_drug.type,
            "variant_type": "group",
            "specification": pack_drug.specification,
            "purchase_price": unit_purchase_price,
            "valuation_included": True,
            "unit": group.unit_name,
            "opening_stock": opening_stock,
            "inbound": inbound,
            "outbound": outbound,
            "adjustment": adjustment,
            "closing_stock": closing_stock,
            "inbound_amount": round(unit_purchase_price * inbound, 2),
            "current_stock_amount": round(unit_purchase_price * closing_stock, 2),
            "storage_location": pack_drug.storage_location,
        })
        if include_evidence:
            result[-1].update(batch_no=pack_drug.batch_no,
                              snapshots_complete=primary_drug.id in start_snapshots and primary_drug.id in end_snapshots)

    return result, None


def _calc_deduction(drug, quantity, is_scattered):
    """计算出库扣减量（与execute_visit一致）"""
    qty = int(quantity or 0)
    if drug.stock_group_code:
        return qty
    if is_scattered and not drug.stock_group_code:
        conv_rate = drug.conversion_rate or 1
        return math.ceil(qty / conv_rate)
    return qty


@bp.route('/nurse/inventory/monthly-report', methods=['GET'])
@role_required(['nurse', 'admin'])
def get_monthly_report():
    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    if not start_date or not end_date:
        return jsonify({"msg": "Missing start_date or end_date"}), 400

    data, error = _compute_monthly_report(start_date, end_date)
    if error:
        return jsonify({"msg": error}), 400

    return jsonify({
        "data": data,
        "meta": {"total": len(data)}
    }), 200


@bp.route('/nurse/inventory/monthly-report/export', methods=['GET'])
@role_required(['nurse', 'admin'])
def export_monthly_report():
    from openpyxl import Workbook

    start_date = request.args.get('start_date')
    end_date = request.args.get('end_date')

    if not start_date or not end_date:
        return jsonify({"msg": "Missing start_date or end_date"}), 400

    data, error = _compute_monthly_report(start_date, end_date)
    if error:
        return jsonify({"msg": error}), 400

    wb = Workbook()
    ws = wb.active
    ws.title = "月度盘点报表"

    headers = ["序号", "名称", "类型", "规格", "购进价", "单位", "上月盘点数（期初）", "入库数", "出库数", "盘点调整", "现存数（期末）", "本月进药金额", "现库存金额"]
    ws.append(headers)

    for idx, item in enumerate(data, 1):
        ws.append([
            idx,
            safe_spreadsheet_text(item["drug_name"]),
            "耗材" if item.get("type") == 3 else "药品",
            safe_spreadsheet_text(item["specification"]),
            item["purchase_price"],
            safe_spreadsheet_text(item["unit"]),
            item["opening_stock"],
            item["inbound"],
            item["outbound"],
            item["adjustment"],
            item["closing_stock"],
            item["inbound_amount"],
            item["current_stock_amount"],
        ])

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    filename = f"月度盘点报表_{start_date}_{end_date}.xlsx"
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename
    )

@bp.route('/nurse/visits/<int:visit_id>', methods=['GET'])
@role_required('nurse')
def get_visit_detail(visit_id):
    visit = Visit.query.options(
        db.joinedload(Visit.patient),
        db.joinedload(Visit.doctor),
    ).filter_by(id=visit_id).first_or_404()

    items_query = visit.items
    if hasattr(items_query, "options"):
        items_query = items_query.options(
            db.joinedload(PrescriptionItem.drug),
            db.joinedload(PrescriptionItem.modifier),
        )
    items_list = items_query.all() if hasattr(items_query, "all") else list(items_query or [])

    items = []
    for item in items_list:
        unit_price = item.new_price if item.new_price is not None else item.price_at_visit
        amount = item.new_amount if item.new_amount is not None else item.amount
        drug = item.drug
        items.append({
            "item_id": item.id,
            "drug_name": drug.name if drug else "（已删除药品）",
            "type": drug.type if drug else None,
            "specification": drug.specification if drug else "",
            "batch_no": drug.batch_no if drug else None,
            "billable": drug.billable if drug else None,
            "split_line": item.split_line,
            "sale_unit": "份" if drug and drug.variant_type == "retail" else (drug.unit if drug else ""),
            "conversion_rate": drug.conversion_rate if drug else 1,
            "usage": item.usage,
            "dosage": item.dosage,
            "frequency": item.frequency,
            "timing": item.timing,
            "quantity": item.quantity,
            "unit_price": unit_price,
            "amount": amount,
            "is_scattered": item.is_scattered,
            "is_intravenous": item.is_intravenous,
            "infusion_group": item.infusion_group,
            "infusion_dosage_value": item.infusion_dosage_value,
            "infusion_dosage_unit": item.infusion_dosage_unit,
            "infusion_method": item.infusion_method,
            "stock": drug.stock if drug else 0,
            "original_price": item.original_price,
            "original_amount": item.original_amount,
            "new_price": item.new_price,
            "new_amount": item.new_amount,
            "modified_by": item.modified_by,
            "modified_by_name": item.modifier.real_name if item.modifier else None,
            "modified_at": _format_local_dt(item.modified_at, "%Y-%m-%d %H:%M:%S"),
            "modify_reason": item.modify_reason,
            "purchase_price": drug.purchase_price if drug else 0,  # 进货价（成本参考）
            "purchase_cost": item.purchase_cost if item.purchase_cost else ((drug.purchase_price or 0) * item.quantity) if drug else 0,  # 该条目成本合计
        })

    stock_plan, stock_error = {}, None
    if visit.status in (VISIT_STATUS_PENDING, VISIT_STATUS_NURSE_VERIFIED) or visit.delivery_state == "waiting":
        try:
            stock_plan = describe_plans(check_stock(((i.drug, i.quantity, i.is_scattered) for i in items_list), visit))
        except ValueError as exc:
            stock_error = str(exc)

    # 读取小票快照（支付执行时保存的 JSON 快照）
    payment = Payment.query.filter_by(visit_id=visit.id).first()
    receipt_snapshot = None
    if payment and payment.receipt_snapshot:
        try:
            receipt_snapshot = json.loads(payment.receipt_snapshot)
        except (json.JSONDecodeError, TypeError):
            receipt_snapshot = None

    return jsonify({
        "data": {
            "visit_id": visit.id,
            "patient": {
                "name": visit.patient.name if visit.patient else "未知",
                "student_id": visit.patient.student_id if visit.patient else "",
                "patient_type": visit.patient.patient_type if visit.patient else None,
            },
            "doctor_name": visit.doctor.real_name if visit.doctor else "Unknown",
            "created_at": _format_local_dt(visit.timestamp, "%Y-%m-%d %H:%M"),
            "diagnosis": _normalize_diagnosis_text_for_output(visit.diagnosis),
            "consultation_fee": visit.consultation_fee,
            "doctor_advice": visit.doctor_advice,
            "special_note": visit.special_note,
            "items": items,
            "total_amount": visit.total_amount,
            "status": visit.status,
            "reject_reason": visit.reject_reason,
            "verified_by": visit.verified_by,
            "verified_at": _format_local_dt(visit.verified_at, "%Y-%m-%d %H:%M:%S") if visit.verified_at else None,
            "rejected_by": visit.rejected_by,
            "rejected_at": _format_local_dt(visit.rejected_at, "%Y-%m-%d %H:%M:%S") if visit.rejected_at else None,
            "delivery_state": visit.delivery_state,
            "hold_expired": bool(visit.hold_until and visit.hold_until <= utcnow()),
            "hold_until": _format_local_dt(visit.hold_until, "%Y-%m-%d %H:%M:%S") if visit.hold_until else None,
            "stock_plan": stock_plan,
            "stock_error": stock_error,
            "receipt_snapshot": receipt_snapshot,
        }
    }), 200

@bp.route('/nurse/visits/<int:visit_id>/reserve', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def renew_reservation(visit_id):
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()
    if visit.status not in ("pending", "nurse_verified") or (visit.hold_until and visit.hold_until > utcnow()):
        return jsonify({"msg": "当前处方不能重新预留"}), 400
    items = visit.items.all()
    lock_stock_rows(items)
    try:
        check_stock(((i.drug, i.quantity, i.is_scattered) for i in items), visit, renew=True)
    except ValueError as exc:
        return jsonify({"msg": str(exc)}), 400
    visit.hold_until = utcnow() + timedelta(minutes=30)
    db.session.add(OperationLog(user_id=int(get_jwt_identity()), action_type="nurse_reserve",
                                target_type="visit", target_id=visit.id, summary="重新预留库存30分钟"))
    db.session.commit()
    return jsonify({"msg": "库存已重新预留"})


@bp.route('/nurse/visits/<int:visit_id>/verify', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def verify_visit(visit_id):
    import math
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()

    if not is_visit_status_transition_allowed(visit.status, VISIT_STATUS_NURSE_VERIFIED):
        return jsonify({"msg": f"Visit status transition not allowed: {visit.status} -> {VISIT_STATUS_NURSE_VERIFIED}"}), 400

    items = list(visit.items or [])
    if len(items) == 0:
        return jsonify({"msg": "Visit has no items"}), 400

    try:
        check_stock(((item.drug, item.quantity, item.is_scattered) for item in items), visit)
    except ValueError as exc:
        return jsonify({"msg": str(exc)}), 400

    if visit.status != VISIT_STATUS_NURSE_VERIFIED:
        user_id = get_jwt_identity()
        visit.status = VISIT_STATUS_NURSE_VERIFIED
        visit.verified_by = int(user_id)
        visit.verified_at = utcnow()
        if not visit.hold_until:
            visit.hold_until = utcnow() + timedelta(minutes=30)

        log = OperationLog(
            user_id=int(user_id),
            action_type='nurse_verify',
            target_type='visit',
            target_id=visit.id,
            summary=f"审核通过: {visit.patient.name if visit.patient else '未知'} ({visit.diagnosis or '无诊断'})"
        )
        db.session.add(log)
        db.session.commit()

    return jsonify({"msg": "Visit verified"}), 200

@bp.route('/nurse/visits/<int:visit_id>/reject', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def reject_visit(visit_id):
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()
    data = request.get_json() or {}
    reason = (data.get("reason") or "").strip()

    if not reason:
        return jsonify({"msg": "Missing reject reason"}), 400

    if not is_visit_status_transition_allowed(visit.status, VISIT_STATUS_REJECTED):
        return jsonify({"msg": f"Visit status transition not allowed: {visit.status} -> {VISIT_STATUS_REJECTED}"}), 400

    if visit.status != VISIT_STATUS_REJECTED:
        user_id = get_jwt_identity()
        visit.status = VISIT_STATUS_REJECTED
        visit.rejected_by = int(user_id)
        visit.rejected_at = utcnow()
        visit.reject_reason = reason

        log = OperationLog(
            user_id=int(user_id),
            action_type='nurse_reject',
            target_type='visit',
            target_id=visit.id,
            summary=f"驳回处方: {visit.patient.name if visit.patient else '未知'}",
            details=json.dumps({"reason": reason}, ensure_ascii=False)
        )
        db.session.add(log)
        db.session.commit()

    return jsonify({"msg": "Visit rejected"}), 200

@bp.route('/nurse/visits/<int:visit_id>/items/<int:item_id>/modify', methods=['PUT'])
@role_required('nurse')
@serialized_stock_mutation
def modify_prescription_item(visit_id, item_id):
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()

    if visit.status != VISIT_STATUS_NURSE_VERIFIED:
        return jsonify({"msg": f"Visit must be {VISIT_STATUS_NURSE_VERIFIED} to modify items"}), 400

    if visit.payment is not None or Payment.query.filter_by(visit_id=visit.id).first() is not None:
        return jsonify({"msg": "Visit already has payment, cannot modify items"}), 400

    item = PrescriptionItem.query.filter_by(id=item_id, visit_id=visit.id).first()
    if item is None:
        return jsonify({"msg": "Prescription item not found"}), 404

    data = request.get_json() or {}

    if item.drug and not item.drug.billable:
        return jsonify({"msg": "院内不计费耗材禁止改价"}), 400
    reason = (data.get("modify_reason") or "").strip()
    if not reason:
        return jsonify({"msg": "Missing modify_reason"}), 400

    if "quantity" in data and data.get("quantity") is not None:
        try:
            req_qty = int(data.get("quantity"))
        except Exception:
            return jsonify({"msg": "Invalid quantity"}), 400
        if req_qty != int(item.quantity or 0):
            return jsonify({"msg": "Quantity is immutable"}), 400

    new_price = data.get("new_price")
    new_amount = data.get("new_amount")

    if new_price is None and new_amount is None:
        return jsonify({"msg": "Missing new_price or new_amount"}), 400

    try:
        new_price_val = _parse_nonnegative_money(new_price, "new_price") if new_price is not None else None
        new_amount_val = _parse_nonnegative_money(new_amount, "new_amount") if new_amount is not None else None
    except ValueError:
        return jsonify({"msg": "Invalid new_price/new_amount"}), 400

    qty = int(item.quantity or 0)
    if qty <= 0:
        return jsonify({"msg": "Invalid prescription item quantity"}), 400

    if new_price_val is None:
        new_price_val = round(new_amount_val / qty, 2)
    if new_amount_val is None:
        new_amount_val = round(new_price_val * qty, 2)

    if new_price is not None and new_amount is not None:
        expected = new_price_val * qty
        if abs(expected - new_amount_val) > 0.01:
            return jsonify({"msg": "new_amount does not match new_price * quantity"}), 400

    if item.original_price is None:
        item.original_price = item.price_at_visit
    if item.original_amount is None:
        item.original_amount = item.amount

    user_id = get_jwt_identity()
    now = utcnow()

    item.new_price = new_price_val
    item.new_amount = new_amount_val
    item.modified_by = int(user_id)
    item.modified_at = now
    item.modify_reason = reason

    item.price_at_visit = new_price_val
    item.amount = new_amount_val

    visit.total_amount = _recompute_visit_total(visit)
    log = OperationLog(
        user_id=int(user_id),
        action_type='nurse_modify_price',
        target_type='prescription_item',
        target_id=item.id,
        summary=f"改价: {item.drug.name if item.drug else '未知'} ¥{item.original_price}→¥{new_price_val}",
        details=json.dumps({
            "visit_id": visit.id,
            "drug_name": item.drug.name if item.drug else '',
            "old_price": item.original_price,
            "new_price": new_price_val,
            "old_amount": item.original_amount,
            "new_amount": new_amount_val,
            "reason": reason
        }, ensure_ascii=False)
    )
    db.session.add(log)
    db.session.commit()

    return jsonify({
        "data": {
            "visit_id": visit.id,
            "item_id": item.id,
            "new_price": item.new_price,
            "new_amount": item.new_amount,
            "total_amount": visit.total_amount,
        }
    }), 200


@bp.route('/nurse/visits/<int:visit_id>/service-items', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def add_service_item(visit_id):
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()

    if visit.status != VISIT_STATUS_NURSE_VERIFIED:
        return jsonify({"msg": f"Visit must be {VISIT_STATUS_NURSE_VERIFIED} to add service items"}), 400

    if visit.payment is not None or Payment.query.filter_by(visit_id=visit.id).first() is not None:
        return jsonify({"msg": "Visit already has payment, cannot add service items"}), 400

    data = request.get_json() or {}
    drug_id = data.get('drug_id')
    quantity = data.get('quantity')

    if drug_id is None:
        return jsonify({"msg": "Missing drug_id"}), 400

    try:
        if isinstance(quantity, bool) or (isinstance(quantity, float) and not quantity.is_integer()):
            raise ValueError("Invalid quantity")
        quantity = int(quantity) if quantity is not None else 1
    except Exception:
        return jsonify({"msg": "Invalid quantity"}), 400

    if quantity <= 0:
        return jsonify({"msg": "Quantity must be > 0"}), 400

    drug = db.get_or_404(Drug, drug_id)
    if drug.status != 1:
        return jsonify({"msg": "不能追加已停用的诊疗项目或耗材"}), 400
    if drug.type not in (2, 3):
        return jsonify({"msg": "Only service/consumable items (type=2/3) can be added by nurse"}), 400

    try:
        check_supply_change(visit, drug, quantity)
    except ValueError as exc:
        return jsonify({"msg": str(exc)}), 400

    user_id = get_jwt_identity()
    now = utcnow()

    try:
        amount = _parse_nonnegative_money(Decimal(str(drug.price or 0)) * quantity)
    except ValueError:
        return jsonify({"msg": "项目金额无效"}), 400
    purchase_cost = round(float(drug.purchase_price or 0) * quantity, 2)
    item = PrescriptionItem(
        visit_id=visit.id,
        drug_id=drug.id,
        quantity=quantity,
        price_at_visit=float(drug.price or 0),
        amount=amount,
        purchase_cost=purchase_cost,
        modified_by=int(user_id),
        modified_at=now,
        modify_reason="护士新增诊疗项目" if drug.type == 2 else "护士新增耗材"
    )
    db.session.add(item)

    visit.total_amount = _recompute_visit_total(visit)
    db.session.flush()

    log = OperationLog(
        user_id=int(user_id),
        action_type='nurse_add_service',
        target_type='prescription_item',
        target_id=item.id,
        summary=f"护士追加{'项目' if drug.type == 2 else '耗材'}: {drug.name} x{quantity} ¥{amount}",
        details=json.dumps({
            "visit_id": visit.id,
            "drug_name": drug.name,
            "drug_type": drug.type,
            "quantity": quantity,
            "price": float(drug.price or 0),
            "amount": amount,
        }, ensure_ascii=False)
    )
    db.session.add(log)
    db.session.commit()

    return jsonify({
        "data": {
            "visit_id": visit.id,
            "item_id": item.id,
            "drug_name": drug.name,
            "type": drug.type,
            "specification": drug.specification,
            "quantity": item.quantity,
            "unit_price": item.price_at_visit,
            "amount": item.amount,
            "total_amount": visit.total_amount,
        }
    }), 201


@bp.route('/nurse/visits/<int:visit_id>/service-items/<int:item_id>', methods=['PUT'])
@role_required('nurse')
@serialized_stock_mutation
def update_service_item(visit_id, item_id):
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()

    if visit.status != VISIT_STATUS_NURSE_VERIFIED:
        return jsonify({"msg": f"Visit must be {VISIT_STATUS_NURSE_VERIFIED} to update service items"}), 400

    if visit.payment is not None or Payment.query.filter_by(visit_id=visit.id).first() is not None:
        return jsonify({"msg": "Visit already has payment, cannot update service items"}), 400

    item = PrescriptionItem.query.filter_by(id=item_id, visit_id=visit.id).first()
    if item is None:
        return jsonify({"msg": "Prescription item not found"}), 404

    if item.drug.type not in (2, 3):
        return jsonify({"msg": "Only service/consumable items (type=2/3) can be modified by nurse"}), 400

    data = request.get_json() or {}
    quantity = data.get('quantity')

    if quantity is None:
        return jsonify({"msg": "Missing quantity"}), 400

    try:
        if isinstance(quantity, bool) or (isinstance(quantity, float) and not quantity.is_integer()):
            raise ValueError("Invalid quantity")
        quantity = int(quantity)
    except Exception:
        return jsonify({"msg": "Invalid quantity"}), 400

    if quantity <= 0:
        return jsonify({"msg": "Quantity must be > 0"}), 400

    user_id = get_jwt_identity()
    now = utcnow()
    try:
        check_supply_change(visit, item.drug, quantity, replacing_id=item.id)
    except ValueError as exc:
        return jsonify({"msg": str(exc)}), 400

    old_quantity = item.quantity
    old_amount = item.amount

    item.quantity = quantity
    if quantity != old_quantity:
        item.amount = round(float(item.price_at_visit or 0) * quantity, 2)
        if item.new_amount is not None:
            item.new_amount = item.amount
    item.purchase_cost = round(float(item.drug.purchase_price or 0) * quantity, 2)
    item.modified_by = int(user_id)
    item.modified_at = now
    item.modify_reason = "护士修改诊疗项目数量"

    visit.total_amount = _recompute_visit_total(visit)
    db.session.add(OperationLog(
        user_id=int(user_id),
        action_type='nurse_update_service_item',
        target_type='prescription_item',
        target_id=item.id,
        summary=f"护士修改项目数量: {item.drug.name} {old_quantity}→{quantity}",
        details=json.dumps({
            "visit_id": visit.id,
            "drug_name": item.drug.name,
            "old_quantity": old_quantity,
            "new_quantity": quantity,
            "old_amount": old_amount,
            "new_amount": item.amount,
        }, ensure_ascii=False),
    ))
    db.session.commit()

    return jsonify({
        "data": {
            "visit_id": visit.id,
            "item_id": item.id,
            "quantity": item.quantity,
            "amount": item.amount,
            "total_amount": visit.total_amount,
        }
    }), 200


@bp.route('/nurse/visits/<int:visit_id>/service-items/<int:item_id>', methods=['DELETE'])
@role_required('nurse')
@serialized_stock_mutation
def delete_service_item(visit_id, item_id):
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()

    if visit.status != VISIT_STATUS_NURSE_VERIFIED:
        return jsonify({"msg": f"Visit must be {VISIT_STATUS_NURSE_VERIFIED} to delete service items"}), 400

    if visit.payment is not None or Payment.query.filter_by(visit_id=visit.id).first() is not None:
        return jsonify({"msg": "Visit already has payment, cannot delete service items"}), 400

    item = PrescriptionItem.query.filter_by(id=item_id, visit_id=visit.id).first()
    if item is None:
        return jsonify({"msg": "Prescription item not found"}), 404

    if item.drug.type not in (2, 3):
        return jsonify({"msg": "Only service/consumable items (type=2/3) can be deleted by nurse"}), 400

    user_id = get_jwt_identity()
    db.session.delete(item)
    visit.total_amount = _recompute_visit_total(visit)
    db.session.add(OperationLog(
        user_id=int(user_id),
        action_type='nurse_delete_service_item',
        target_type='prescription_item',
        target_id=item.id,
        summary=f"护士删除项目: {item.drug.name} x{item.quantity}",
        details=json.dumps({
            "visit_id": visit.id,
            "drug_name": item.drug.name,
            "quantity": item.quantity,
            "amount": item.amount,
        }, ensure_ascii=False),
    ))
    db.session.commit()

    return jsonify({
        "data": {
            "visit_id": visit.id,
            "total_amount": visit.total_amount,
        }
    }), 200


@bp.route('/nurse/services/search', methods=['GET'])
@role_required('nurse')
def search_services():
    keyword = (request.args.get('keyword') or "").strip()
    services = sale_candidates(keyword, nurse=True)
    free = available(services)
    today = local_now().date()
    data = []
    for service in services:
        data.append({
            "id": service.id,
            "name": service.name,
            "specification": service.specification,
            "billable": service.billable,
            "price": service.price,
            "unit": service.unit,
            "type": service.type,
            "batch_no": service.batch_no,
            "expiry_date": service.expiry_date.isoformat() if service.expiry_date else None,
            "stock": free[service.id] if service.type == 3 else None,
            "expired": bool(service.expiry_date and service.expiry_date < today),
        })

    return jsonify({"data": data}), 200

def _issue_items(visit, items, plans, user_id, movement_time):
    visit.delivery_state = "delivered"
    visit.delivered_by = user_id
    visit.delivered_at = movement_time
    group_ledger_before = {}
    for code, (group, _) in plans.items():
        primary_drug, _primary_amount = _stock_group_ledger_variant(group)
        group_ledger_before[code] = (primary_drug, int(primary_drug.stock or 0))
    ordinary_ledger_before = {}
    for item in items:
        if item.drug is None or item.drug.stock_group_code:
            continue
        if item.drug.type in (1, 3) or item.drug.type is None:
            ordinary_ledger_before.setdefault(
                item.drug.id,
                (item.drug, int(item.drug.stock or 0)),
            )

    for group, plan in plans.values():
        apply_stock(group, plan.after)

    for item in items:
        if item.drug.id in ordinary_ledger_before:
            item.drug.stock -= item.quantity

    if visit.verified_by is None:
        visit.verified_by = user_id
    if visit.verified_at is None:
        visit.verified_at = movement_time

    for code, (primary_drug, old_stock) in group_ledger_before.items():
        plan = plans[code][1]
        db.session.add(InventoryRecord(
            base_delta=-plan.issued_units,
            sealed_delta=plan.after.sealed_packs - plan.before.sealed_packs,
            drug_id=primary_drug.id,
            nurse_id=user_id,
            visit_id=visit.id,
            old_stock=old_stock,
            new_stock=int(primary_drug.stock or 0),
            operation_type=INVENTORY_OPERATION_DISPENSE,
            remark=f"处方出库: visit={visit.id}",
            timestamp=movement_time,
        ))
    for drug, old_stock in ordinary_ledger_before.values():
        db.session.add(InventoryRecord(
            drug_id=drug.id,
            nurse_id=user_id,
            visit_id=visit.id,
            old_stock=old_stock,
            new_stock=int(drug.stock or 0),
            operation_type=INVENTORY_OPERATION_DISPENSE,
            remark=f"处方出库: visit={visit.id}",
            timestamp=movement_time,
        ))


@bp.route('/nurse/visits/<int:visit_id>/deliver', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def deliver_visit(visit_id):
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()
    if (visit.status != VISIT_STATUS_COMPLETED or visit.delivery_state != "waiting"
            or not visit.payment or visit.payment.status != "completed"):
        return jsonify({"msg": "该处方不在已收款待发药队列"}), 400
    items = visit.items.all()
    lock_stock_rows(items)
    try:
        plans = check_stock(((i.drug, i.quantity, i.is_scattered) for i in items), visit)
        user_id = int(get_jwt_identity())
        _issue_items(visit, items, plans, user_id, utcnow())
        snapshot = json.loads(visit.payment.receipt_snapshot)
        snapshot.update(stock_plan=describe_plans(plans), delivery_state="delivered")
        visit.payment.receipt_snapshot = json.dumps(snapshot, ensure_ascii=False)
        db.session.add(OperationLog(user_id=user_id, action_type="nurse_deliver",
                                    target_type="visit", target_id=visit.id, summary="待发药处方交付"))
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"msg": str(exc)}), 400
    return jsonify({"msg": "发药完成"})


@bp.route('/nurse/visits/<int:visit_id>/execute', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def execute_visit(visit_id):
    import math
    visit = Visit.query.filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()

    if visit.status != VISIT_STATUS_NURSE_VERIFIED:
        return jsonify({"msg": f"Visit must be {VISIT_STATUS_NURSE_VERIFIED} before execution"}), 400

    if visit.payment is not None or Payment.query.filter_by(visit_id=visit.id).first() is not None:
        return jsonify({"msg": "Visit already has payment"}), 400

    items = list(visit.items or [])
    lock_stock_rows(items)

    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify({"msg": "收费请求必须为 JSON 对象"}), 400
    defer = data.get("defer_delivery", False)
    if type(defer) is not bool or (defer and not any(i.drug and i.drug.type != 2 for i in items)):
        return jsonify({"msg": "待发药仅适用于包含库存物品的处方"}), 400
    payment_method = data.get('payment_method', 'cash')
    employee_discount = data.get('employee_discount', False)
    actual_amount = data.get('actual_amount')  # 向后兼容旧版单一实收金额
    actual_consultation_fee = data.get('actual_consultation_fee')  # 实收诊查费（新版职工优惠分项）
    actual_drug_amount = data.get('actual_drug_amount')  # 实收物资及项目金额（兼容旧字段名）

    visit.total_amount = _recompute_visit_total(visit)

    try:
        consultation_due = _parse_nonnegative_money(
            visit.consultation_fee or 0, "consultation_fee"
        )
        final_amount = _parse_nonnegative_money(visit.total_amount or 0, "total_amount")
        for item in items:
            if item.drug and not item.drug.billable and any((
                    item.amount, item.new_amount, item.price_at_visit, item.new_price)):
                return jsonify({"msg": "不计费耗材含收费金额，请退回复核"}), 400
            _parse_nonnegative_money(item.amount or 0, "item_amount")
            _parse_nonnegative_money(item.price_at_visit or 0, "item_price")
    except ValueError as exc:
        return jsonify({"msg": "处方金额不合法，无法收费", "field": str(exc)}), 400

    if not isinstance(payment_method, str) or payment_method not in _ALLOWED_PAYMENT_METHODS:
        return jsonify({"msg": "Invalid payment_method", "field": "payment_method"}), 400
    if not isinstance(employee_discount, bool):
        return jsonify({"msg": "Invalid employee_discount", "field": "employee_discount"}), 400

    original_amount = None
    actual_consultation_fee_val = None
    actual_drug_amount_val = None

    try:
        if employee_discount:
            if not visit.patient or visit.patient.patient_type != 'staff':
                return jsonify({"msg": "职工优惠仅适用于教职工档案", "field": "employee_discount"}), 400
            has_consult = actual_consultation_fee is not None
            has_items = actual_drug_amount is not None
            if has_consult != has_items:
                return jsonify({"msg": "优惠分项金额必须同时提供", "field": "employee_discount"}), 400

            if has_consult and has_items:
                if actual_amount is not None:
                    return jsonify({"msg": "不能同时提交分项实收和旧版实收总额", "field": "actual_amount"}), 400
                actual_consultation_fee_val = _parse_nonnegative_money(
                    actual_consultation_fee, "actual_consultation_fee"
                )
                actual_drug_amount_val = _parse_nonnegative_money(
                    actual_drug_amount, "actual_drug_amount"
                )
                items_due = round(max(final_amount - consultation_due, 0), 2)
                if actual_consultation_fee_val > consultation_due:
                    return jsonify({"msg": "实收诊查费不能高于应收", "field": "actual_consultation_fee"}), 400
                if actual_drug_amount_val > items_due:
                    return jsonify({"msg": "实收物资及项目金额不能高于应收", "field": "actual_drug_amount"}), 400
                original_amount = final_amount
                final_amount = round(actual_consultation_fee_val + actual_drug_amount_val, 2)
            elif actual_amount is not None:
                final_amount = _parse_nonnegative_money(actual_amount, "actual_amount")
                if final_amount > round(float(visit.total_amount or 0), 2):
                    return jsonify({"msg": "实收金额不能高于应收", "field": "actual_amount"}), 400
                original_amount = round(float(visit.total_amount or 0), 2)
            else:
                return jsonify({"msg": "职工优惠必须提供实收金额", "field": "employee_discount"}), 400
        elif any(value is not None for value in (actual_amount, actual_consultation_fee, actual_drug_amount)):
            return jsonify({"msg": "非优惠结算不能提交优惠金额", "field": "employee_discount"}), 400
    except ValueError as exc:
        return jsonify({"msg": "金额格式不正确", "field": str(exc)}), 400

    try:
        plans = check_stock(((i.drug, i.quantity, i.is_scattered) for i in items), visit)
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"msg": str(exc)}), 400

    try:
        movement_time = utcnow()
        user_id = int(get_jwt_identity())
        visit.hold_until = None
        if defer:
            visit.delivery_state = "waiting"
        else:
            _issue_items(visit, items, plans, user_id, movement_time)

        payment = Payment(
            visit_id=visit.id,
            nurse_id=user_id,
            amount=final_amount,
            payment_date=movement_time,
            payment_method=payment_method,
            is_employee_discount=employee_discount,
            original_amount=original_amount,
            actual_consultation_fee=actual_consultation_fee_val,
            actual_drug_amount=actual_drug_amount_val
        )
        db.session.add(payment)

        # 生成小票数据快照
        snapshot = {
            "patient_name": visit.patient.name if visit.patient else "未知",
            "patient_student_id": visit.patient.student_id if visit.patient else "",
            "diagnosis": visit.diagnosis or "",
            "doctor_advice": visit.doctor_advice or "",
            "special_note": visit.special_note or "",
            "items": []
        }
        for item in visit.items:
            drug = item.drug
            snapshot["items"].append({
                "split_line": item.split_line,
                "batch_no": drug.batch_no if drug else None,
                "drug_name": drug.name if drug else "（已删除药品）",
                "type": drug.type if drug else None,
                "specification": drug.specification if drug else "",
                "quantity": item.quantity,
                "usage": item.usage,
                "dosage": item.dosage,
                "frequency": item.frequency,
                "timing": item.timing,
                "is_intravenous": item.is_intravenous,
                "infusion_group": item.infusion_group,
                "infusion_dosage_value": item.infusion_dosage_value,
                "infusion_dosage_unit": item.infusion_dosage_unit,
                "infusion_method": item.infusion_method,
            })
        snapshot["delivery_state"] = visit.delivery_state
        snapshot["planned_stock" if defer else "stock_plan"] = describe_plans(plans)
        payment.receipt_snapshot = json.dumps(snapshot, ensure_ascii=False)

        visit.status = VISIT_STATUS_COMPLETED

        log = OperationLog(
            user_id=int(user_id),
            action_type='nurse_execute',
            target_type='visit',
            target_id=visit.id,
            summary=f"执行收费: {visit.patient.name if visit.patient else '未知'} ¥{final_amount}",
            details=json.dumps({
                "payment_method": payment_method,
                "amount": final_amount,
                "employee_discount": employee_discount,
                "original_amount": original_amount,
                "actual_consultation_fee": actual_consultation_fee_val,
                "actual_drug_amount": actual_drug_amount_val
            }, ensure_ascii=False)
        )
        db.session.add(log)

        db.session.commit()

        return jsonify({
            "data": {
                "delivery_state": visit.delivery_state,
                "payment_id": payment.id,
                "amount": payment.amount,
                "original_amount": payment.original_amount,
                "paid_at": _format_local_dt(payment.payment_date)
            }
        }), 200

    except ValueError as exc:
        db.session.rollback()
        return jsonify({"msg": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Visit execution failed: visit_id=%s", visit_id)
        return jsonify({"msg": "收费执行失败，请稍后重试"}), 500

@bp.route('/nurse/payments/<int:payment_id>/print', methods=['PUT'])
@role_required('nurse')
def mark_printed(payment_id):
    payment = db.get_or_404(Payment, payment_id)
    try:
        payment.receipt_printed = True
        db.session.commit()
        return jsonify({"msg": "Receipt marked as printed"}), 200
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Receipt print status update failed: payment_id=%s", payment_id)
        return jsonify({"msg": "标记打印失败，请稍后重试"}), 500

@bp.route('/nurse/drugs', methods=['GET'])
@role_required(['nurse', 'admin'])
def list_drugs():
    keyword = request.args.get('keyword', '')
    name = request.args.get('name', '')
    specification = request.args.get('specification', '')
    batch_no = request.args.get('batch_no', '')
    inbound_start = request.args.get('inbound_start', '')
    inbound_end = request.args.get('inbound_end', '')
    pack = request.args.get('pack', 'all')
    query = Drug.query.filter(Drug.status == 1).filter(or_(Drug.type.in_([1, 3]), Drug.type.is_(None)))
    if pack == 'scattered':
        query = query.filter(Drug.variant_type == "retail")
    elif pack == 'packed':
        query = query.filter(or_(Drug.variant_type.is_(None), Drug.variant_type != "retail"))
    if keyword:
        query = query.filter(
            (Drug.name.contains(keyword, autoescape=True)) |
            (Drug.specification.contains(keyword, autoescape=True))
        )
    if name:
        query = query.filter(Drug.name.contains(name, autoescape=True))
    if specification:
        query = query.filter(Drug.specification.contains(specification, autoescape=True))
    if batch_no:
        query = query.filter(Drug.batch_no.contains(batch_no, autoescape=True))
    if inbound_start:
        try:
            start_dt = parse_local_datetime(inbound_start)
            query = query.filter(Drug.inbound_at >= start_dt)
        except ValueError:
            return jsonify({"msg": "Invalid inbound_start"}), 400
    if inbound_end:
        try:
            end_dt = parse_local_datetime(inbound_end, is_end=True)
            if inbound_start and start_dt >= end_dt:
                return jsonify({"msg": "入库开始时间不能晚于结束时间"}), 400
            query = query.filter(Drug.inbound_at < end_dt)
        except ValueError:
            return jsonify({"msg": "Invalid inbound_end"}), 400

    page, per_page = parse_pagination()
    query = query.order_by(*nulls_last_asc(Drug.storage_location), Drug.id.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    page_group_codes = {
        drug.stock_group_code for drug in pagination.items if drug.stock_group_code
    }
    page_groups = (
        DrugStockGroup.query.filter(DrugStockGroup.group_code.in_(page_group_codes)).all()
        if page_group_codes else []
    )
    page_group_map = {group.group_code: group for group in page_groups}
    free, conflicts = availability(pagination.items, page_group_map)
    data = []
    for drug in pagination.items:
        group = page_group_map.get(drug.stock_group_code)
        data.append({
            "id": drug.id,
            "name": drug.name,
            "base_name": drug.base_name,
            "type": drug.type,
            "specification": drug.specification,
            "unit": drug.unit,
            "price": drug.price,
            "stock": drug.stock,
            "supplier_hold": drug.supplier_hold,
            "available_stock": free[drug.id],
            "hold_conflict": drug.id in conflicts,
            "batch_no": drug.batch_no,
            "variant_type": drug.variant_type,
            "stock_group_code": drug.stock_group_code,
            "unit_amount": drug.unit_amount,
            "version": group.pack_drug.version if group and group.pack_drug else drug.version,
            "group_total_units": group.total_units if group else None,
            "group_sealed_packs": group.pack_drug.stock if group and group.pack_drug else None,
            "group_loose_units": (group.total_units - group.pack_drug.stock * group.pack_amount
                                  if group and group.pack_drug else None),
            "group_pack_amount": group.pack_amount if group else None,
            "group_retail_amount": group.retail_amount if group else None,
            "group_unit_name": group.unit_name if group else None,
            "has_scattered": drug.has_scattered,
            "scattered_price": drug.scattered_price,
            "conversion_rate": drug.conversion_rate,
            "inbound_at": _format_local_dt(drug.inbound_at),
            "storage_location": drug.storage_location,
            "expiry_date": drug.expiry_date.isoformat() if drug.expiry_date else None
        })

    return jsonify({
        "data": data,
        "meta": {
            "page": page,
            "per_page": per_page,
            "total": pagination.total
        }
    }), 200


@bp.route('/nurse/my-history', methods=['GET'])
@role_required('nurse')
def get_my_history():
    """获取历史处方记录（所有护士可见），支持按护士、医生、日期范围、患者姓名、状态筛选及分页"""
    # 可选的筛选参数
    nurse_id = request.args.get('nurse_id', type=int, default=None)
    doctor_id = request.args.get('doctor_id', type=int, default=None)
    date_from = request.args.get('date_from', default=None)
    date_to = request.args.get('date_to', default=None)
    search_name = request.args.get('search_name', default=None)
    status = request.args.get('status', default=None)

    # 分页参数
    page, per_page = parse_pagination()

    query = Visit.query.options(
        db.joinedload(Visit.patient),
        db.joinedload(Visit.doctor),
        db.joinedload(Visit.payment),
    )

    # 护士筛选：通过 verified_by / rejected_by / revoked_by / payment.nurse_id 关联
    if nurse_id is not None:
        payment_visit_ids = db.session.query(Payment.visit_id).filter(Payment.nurse_id == nurse_id).subquery()
        query = query.filter(
            or_(
                Visit.verified_by == nurse_id,
                Visit.rejected_by == nurse_id,
                Visit.revoked_by == nurse_id,
                Visit.id.in_(payment_visit_ids)
            )
        )

    # 医生筛选
    if doctor_id is not None:
        query = query.filter(Visit.doctor_id == doctor_id)

    # 日期范围筛选
    if date_from:
        try:
            dt_from = parse_local_datetime(date_from)
            query = query.filter(Visit.timestamp >= dt_from)
        except ValueError:
            return jsonify({"msg": "Invalid date_from"}), 400
    if date_to:
        try:
            dt_to = parse_local_datetime(date_to, is_end=True)
            if date_from and dt_from >= dt_to:
                return jsonify({"msg": "Invalid date range"}), 400
            query = query.filter(Visit.timestamp < dt_to)
        except ValueError:
            return jsonify({"msg": "Invalid date_to"}), 400

    # 患者姓名搜索（服务器端）
    if search_name:
        query = query.join(Visit.patient).filter(Patient.name.contains(search_name, autoescape=True))

    # 状态筛选（服务器端）
    if status == "waiting":
        query = query.filter(Visit.delivery_state == "waiting")
    elif status:
        query = query.filter(Visit.status == status)

    # 分页查询
    pagination = query.order_by(Visit.timestamp.desc()).paginate(page=page, per_page=per_page, error_out=False)
    visits = pagination.items

    data = []
    for visit in visits:
        payment = visit.payment
        data.append({
            "visit_id": visit.id,
            "patient_name": visit.patient.name if visit.patient else "未知",
            "student_id": visit.patient.student_id if visit.patient else "",
            "created_at": _format_local_dt(visit.timestamp, "%Y-%m-%d %H:%M"),
            "diagnosis": _normalize_diagnosis_text_for_output(visit.diagnosis) if visit.diagnosis else "",
            "doctor_name": visit.doctor.real_name if visit.doctor else "未知",
            "doctor_id": visit.doctor_id,
            "total_amount": visit.total_amount,
            "status": visit.status,
            "delivery_state": visit.delivery_state,
            "payment_method": payment.payment_method if payment else None,
            "payment_id": payment.id if payment else None,
            "payment_amount": float(payment.amount) if payment and payment.amount is not None else None,
            "payment_original_amount": float(payment.original_amount) if payment and payment.original_amount is not None else None,
            "paid_at": _format_local_dt(payment.payment_date) if payment else None,
            "verified_at": _format_local_dt(visit.verified_at, "%Y-%m-%d %H:%M:%S") if visit.verified_at else None,
            "rejected_at": _format_local_dt(visit.rejected_at, "%Y-%m-%d %H:%M:%S") if visit.rejected_at else None,
            "reject_reason": visit.reject_reason,
            "revoked_at": _format_local_dt(visit.revoked_at, "%Y-%m-%d %H:%M:%S") if visit.revoked_at else None,
            "revoke_reason": visit.revoke_reason,
        })

    return jsonify({
        "data": data,
        "meta": {
            "page": page,
            "per_page": per_page,
            "total": pagination.total
        }
    }), 200


@bp.route('/nurse/staff-list', methods=['GET'])
@role_required('nurse')
def get_nurse_staff_list():
    """返回护士和医生列表，用于前端筛选下拉"""
    users = User.query.filter(User.role.in_(["doctor", "nurse"])).order_by(User.role.asc(), User.real_name.asc()).all()
    doctors = []
    nurses = []
    for u in users:
        item = {"id": u.id, "real_name": u.real_name}
        if u.role == "doctor":
            doctors.append(item)
        elif u.role == "nurse":
            nurses.append(item)
    return jsonify({"data": {"doctors": doctors, "nurses": nurses}}), 200


@bp.route('/nurse/visits/<int:visit_id>/revoke', methods=['POST'])
@role_required('nurse')
@serialized_stock_mutation
def revoke_visit(visit_id):
    """
    撤销已完成的交易：
    1. 仅允许未交付订单释放预留，不增加实物库存
    2. 保留 Payment 记录并标记为已撤销
    3. 标记 Visit 状态为 revoked（已撤销），保留审核痕迹
    4. 记录审计信息
    """
    visit = Visit.query.options(
        db.joinedload(Visit.payment),
    ).filter_by(id=visit_id).with_for_update().populate_existing().first_or_404()

    # 校验状态
    if visit.status != VISIT_STATUS_COMPLETED:
        return jsonify({"msg": "只有已完成的处方才能撤销交易"}), 400

    # 校验当前护士是否为经手人
    user_id = int(get_jwt_identity())
    payment = visit.payment or Payment.query.filter_by(visit_id=visit.id).first()

    is_handler = (visit.verified_by == user_id) or (payment and payment.nurse_id == user_id)
    if not is_handler:
        return jsonify({"msg": "只有经手护士才能撤销该交易"}), 403

    # 校验撤销原因
    data = request.get_json()
    reason = data.get("reason") if isinstance(data, dict) else None
    if not isinstance(reason, str) or not reason.strip():
        return jsonify({"msg": "请提供撤销原因"}), 400
    reason = reason.strip()

    try:
        if visit.delivery_state != "waiting" or not payment or payment.status != "completed":
            return jsonify({"msg": "已交付或交付状态未知，禁止撤销回库"}), 400
        visit.delivery_state = "cancelled"
        revoke_time = utcnow()
        # 2. 保留 Payment 记录并标记为已撤销
        if payment:
            payment.status = 'revoked'

        # 3. 标记 Visit 状态为已撤销（保留审核痕迹）
        visit.status = VISIT_STATUS_REVOKED

        # 4. 记录审计信息
        visit.revoked_by = user_id
        visit.revoked_at = revoke_time
        visit.revoke_reason = reason

        log = OperationLog(
            user_id=int(user_id),
            action_type='nurse_revoke',
            target_type='visit',
            target_id=visit.id,
            summary=f"撤销交易: {visit.patient.name if visit.patient else '未知'}",
            details=json.dumps({
                "reason": reason,
                "payment_id": payment.id if payment else None,
                "payment_amount": payment.amount if payment else None,
                "payment_method": payment.payment_method if payment else None,
            }, ensure_ascii=False)
        )
        db.session.add(log)

        db.session.commit()

        return jsonify({"msg": "交易已成功撤销"}), 200

    except ValueError as exc:
        db.session.rollback()
        return jsonify({"msg": str(exc)}), 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Visit revoke failed: visit_id=%s", visit_id)
        return jsonify({"msg": "撤销失败，请稍后重试"}), 500
