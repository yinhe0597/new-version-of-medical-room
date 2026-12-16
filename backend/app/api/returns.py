"""Patient returns stay in physical isolation, outside saleable stock."""
import json
from collections import Counter
from flask import jsonify, request
from flask_jwt_extended import get_jwt_identity

from backend.app import db
from backend.app.api import bp
from backend.app.models import OperationLog, PatientReturn, User, Visit, utcnow
from backend.app.services.revenue import allocate_payment_revenue, _money
from backend.app.services.stock_lock import serialized_stock_mutation
from backend.app.services.time_utils import format_local_datetime
from backend.app.utils.decorators import role_required


def _eligible(visit):
    return (visit.status == "completed" and visit.delivery_state == "delivered"
            and visit.payment and visit.payment.status == "completed")


def _remaining(visit):
    used = Counter()
    for record in PatientReturn.query.filter_by(visit_id=visit.id).with_for_update():
        for part in json.loads(record.items):
            used[part["item_id"]] += part["quantity"]
    items = sorted(visit.items, key=lambda x: x.id)
    actual = allocate_payment_revenue(visit.payment, visit, items)
    lines = {}
    for kind, key in [(1, "drug"), (3, "consumable")]:
        rows = [x for x in items if x.drug and x.drug.type == kind]
        weights = [int(_money(x.new_amount if x.new_amount is not None else x.amount) * 100) for x in rows]
        total = sum(weights)
        cents = int(_money(actual[key]) * 100)
        cumulative = allocated = 0
        for item, weight in zip(rows, weights):
            # Cumulative rounding keeps each category equal to its paid cents.
            cumulative += weight
            end = (cents * cumulative + total // 2) // total if total else 0
            lines[item.id] = dict(item_id=item.id, name=item.drug.name, batch=item.drug.batch_no,
                                  specification=item.drug.specification, category=key,
                                  issued=item.quantity, returned=used[item.id], paid_cents=end - allocated)
            allocated = end
    return lines


def _audit(record, action):
    db.session.add(OperationLog(user_id=int(get_jwt_identity()), action_type=action,
                                target_type="patient_return", target_id=record.id,
                                summary=f"退药单 {record.id} · {record.state} · {record.amount_cents} 分",
                                details=json.dumps(dict(visit_id=record.visit_id, note=record.review_note))))
    db.session.commit()


@bp.get("/nurse/returns/<int:visit_id>/items")
@role_required("nurse")
def return_items(visit_id):
    visit = db.get_or_404(Visit, visit_id)
    if not _eligible(visit):
        return jsonify(msg="仅可登记已交付的有效收费单"), 400
    return jsonify(data=list(_remaining(visit).values()))


@bp.post("/nurse/returns")
@role_required("nurse")
@serialized_stock_mutation
def register_return():
    data = request.get_json()
    if not isinstance(data, dict) or type(data.get("visit_id")) is not int:
        return jsonify(msg="请核对原处方"), 400
    visit = Visit.query.filter_by(id=data["visit_id"]).with_for_update().populate_existing().first_or_404()
    reason, items = data.get("reason"), data.get("items")
    if (not _eligible(visit) or not isinstance(reason, str) or not 0 < len(reason.strip()) <= 200
            or not isinstance(items, list) or not items):
        return jsonify(msg="请核对交付状态、退药原因和明细"), 400
    remaining = _remaining(visit)
    parts = []
    for part in items:
        if not isinstance(part, dict) or type(part.get("item_id")) is not int:
            return jsonify(msg="无效明细"), 400
        line = remaining.pop(part["item_id"], None)
        qty = part.get("quantity")
        if not line or type(qty) is not int or qty <= 0:
            return jsonify(msg="请核对原单明细与数量"), 400
        old, issued = line["returned"], line["issued"]
        if type(part.get("returned")) is not int or part["returned"] != old:
            return jsonify(msg="退药数量已变，请刷新后核对"), 409
        if old + qty > issued:
            return jsonify(msg="超过剩余可退数量"), 400
        paid = line["paid_cents"]
        refund = paid * (old + qty) // issued - paid * old // issued
        parts.append(dict(line, quantity=qty, cents=refund))
    record = PatientReturn(visit_id=visit.id, registered_by=int(get_jwt_identity()), registered_at=utcnow(),
                           reason=reason.strip(), items=json.dumps(parts, ensure_ascii=False),
                           amount_cents=sum(x["cents"] for x in parts), state="isolated")
    db.session.add(record)
    db.session.flush()
    _audit(record, "return_register")
    return jsonify(data=dict(id=record.id, amount_cents=record.amount_cents)), 201


@bp.get("/returns")
@role_required(["admin", "nurse", "finance"])
def list_returns():
    actor = db.session.get(User, int(get_jwt_identity()))
    private = actor.role != "finance"
    delegates = []
    if actor.role == "admin":
        delegates = [dict(id=u.id, name=u.real_name or u.username, enabled=u.can_confirm_refunds)
                     for u in User.query.filter_by(role="nurse", is_active=True).order_by(User.id)]
    rows = PatientReturn.query.order_by(PatientReturn.id.desc()).paginate(per_page=30, error_out=False)
    can_confirm = actor.role == "finance" or (actor.role == "nurse" and actor.can_confirm_refunds)
    return jsonify(data=dict(total=rows.total, delegates=delegates, can_confirm=can_confirm, rows=[
        dict(id=r.id, visit_id=r.visit_id, amount_cents=r.amount_cents, state=r.state,
             refunded_at=format_local_datetime(r.refunded_at) if r.refunded_at else None,
             reference=r.reference if actor.role != "nurse" or can_confirm else None,
             registered_at=format_local_datetime(r.registered_at), reason=r.reason if private else None,
             note=r.review_note if private else None, items=json.loads(r.items)) for r in rows.items]))


@bp.post("/admin/returns/<int:key>/review")
@role_required("admin")
@serialized_stock_mutation
def review_return(key):
    record = PatientReturn.query.filter_by(id=key).with_for_update().first_or_404()
    if record.state not in ("isolated", "held"):
        return jsonify(msg="此单已经复核通过"), 409
    data = request.get_json()
    if not isinstance(data, dict) or type(data.get("approve")) is not bool:
        return jsonify(msg="请选择复核结果"), 400
    note = data.get("note")
    if not isinstance(note, str) or not 0 < len(note.strip()) <= 200:
        return jsonify(msg="请填写复核意见"), 400
    record.review_note = note.strip()
    record.state = "approved" if data["approve"] else "held"
    if data["approve"] and record.amount_cents == 0:
        record.state = "closed"
    record.reviewed_by, record.reviewed_at = int(get_jwt_identity()), utcnow()
    _audit(record, "return_review")
    return jsonify(msg="复核已保存，实物继续隔离")


@bp.post("/admin/refund-delegates/<int:key>")
@role_required("admin")
@serialized_stock_mutation
def delegate_refunds(key):
    nurse = User.query.filter_by(id=key, role="nurse").with_for_update().populate_existing().first_or_404()
    data = request.get_json()
    if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
        return jsonify(msg="请指定授权状态"), 400
    nurse.can_confirm_refunds = data["enabled"]
    db.session.add(OperationLog(user_id=int(get_jwt_identity()), target_type="user", target_id=nurse.id,
                                action_type="refund_delegate",
                                summary="授权代确认退款" if nurse.can_confirm_refunds else "撤销代确认退款"))
    db.session.commit()
    return jsonify(msg="授权已更新")


@bp.post("/finance/returns/<int:key>/confirm")
@role_required(["finance", "nurse"])
@serialized_stock_mutation
def confirm_refund(key):
    actor = User.query.filter_by(id=int(get_jwt_identity())).with_for_update().populate_existing().one()
    if not actor.is_active or not (actor.role == "finance" or (actor.role == "nurse" and actor.can_confirm_refunds)):
        return jsonify(msg="未获退款确认授权"), 403
    record = PatientReturn.query.filter_by(id=key).with_for_update().populate_existing().first_or_404()
    if record.state != "approved" or not _eligible(record.visit):
        return jsonify(msg="请核对审批状态和原收款单，禁止重复确认"), 409
    data = request.get_json()
    if (not isinstance(data, dict) or type(data.get("amount_cents")) is not int
            or data["amount_cents"] != record.amount_cents):
        return jsonify(msg="实退金额须与复核金额一致"), 400
    ref = data.get("reference")
    if not isinstance(ref, str) or not 0 < len(ref.strip()) <= 96:
        return jsonify(msg="请填写实际退款凭证号"), 400
    if PatientReturn.query.filter_by(reference=ref.strip()).with_for_update().first():
        return jsonify(msg="该退款凭证已使用"), 409
    record.state = "refunded"
    record.reference = ref.strip()
    record.refunded_at = utcnow()
    record.refunded_by = actor.id
    _audit(record, "refund_nurse" if actor.role == "nurse" else "refund_finance")
    return jsonify(msg="已按实退金额冲减")
