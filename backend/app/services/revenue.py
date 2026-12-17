from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


CENT = Decimal("0.01")
REVENUE_KEYS = ("consultation", "drug", "service", "consumable")


def _decimal(value):
    try:
        result = Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")
    return result if result.is_finite() else Decimal("0")


def _money(value):
    return _decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _allocate(total, weights, keys):
    total = _money(total)
    positive_weights = {key: max(_decimal(weights.get(key)), Decimal("0")) for key in keys}
    weight_total = sum(positive_weights.values(), Decimal("0"))
    result = {key: Decimal("0") for key in keys}
    if weight_total == 0:
        # 沿用历史无权重记录归入药品的规则，仅兜底本次待分摊金额。
        result["drug"] = total
        return result

    for key in keys:
        result[key] = (total * positive_weights[key] / weight_total).quantize(
            CENT, rounding=ROUND_HALF_UP
        )

    residual = total - sum(result.values(), Decimal("0"))
    # 保留最大权重优先的规则，但不能从某一分类扣除超过其余额的尾差。
    for key in sorted(keys, key=positive_weights.get, reverse=True):
        if not residual:
            break
        correction = max(residual, -result[key])
        result[key] += correction
        residual -= correction
    return result


def allocate_revenue(
    amount,
    consultation_fee,
    weights,
    cost,
    explicit_consult=None,
    explicit_items=None,
):
    """Allocate a payment across revenue categories from pre-aggregated weights.

    ``weights`` contains the original drug/service/consumable amounts per visit.
    Callers may obtain them from ORM items or from a SQL aggregate; the rounding
    behavior stays identical because every item amount is rounded before summing.
    """
    original = {key: Decimal("0") for key in REVENUE_KEYS}
    original["consultation"] = max(_money(consultation_fee), Decimal("0"))
    for key in ("drug", "service", "consumable"):
        original[key] = max(_money(weights.get(key, 0)), Decimal("0"))
    cost = max(_money(cost), Decimal("0"))

    actual_total = max(_money(amount), Decimal("0"))

    if explicit_consult is not None and explicit_items is not None:
        consultation = max(_money(explicit_consult), Decimal("0"))
        item_total = max(_money(explicit_items), Decimal("0"))
        if abs((consultation + item_total) - actual_total) <= CENT:
            actual = {key: Decimal("0") for key in REVENUE_KEYS}
            actual["consultation"] = min(consultation, actual_total)
            actual.update(_allocate(
                actual_total - actual["consultation"],
                original,
                ("drug", "service", "consumable"),
            ))
        else:
            actual = _allocate(actual_total, original, REVENUE_KEYS)
    else:
        actual = _allocate(actual_total, original, REVENUE_KEYS)

    return {
        "consultation": float(actual["consultation"]),
        "drug": float(actual["drug"]),
        "service": float(actual["service"]),
        "consumable": float(actual["consumable"]),
        "total": float(actual_total),
        "cost": float(cost),
        "profit": float(actual_total - cost),
        "original_total": float(sum(original.values(), Decimal("0"))),
    }


def allocate_payment_revenue(payment, visit, items):
    """Return an actual-revenue breakdown that always reconciles to Payment.amount."""
    weights = {key: Decimal("0") for key in ("drug", "service", "consumable")}
    cost = Decimal("0")

    for item in items:
        amount = item.new_amount if item.new_amount is not None else item.amount
        amount = max(_money(amount), Decimal("0"))
        drug = getattr(item, "drug", None)
        drug_type = int(getattr(drug, "type", 1) or 1)
        if drug_type == 1:
            weights["drug"] += amount
        elif drug_type == 3:
            weights["consumable"] += amount
        else:
            weights["service"] += amount
        cost += max(_money(getattr(item, "purchase_cost", 0)), Decimal("0"))

    return allocate_revenue(
        getattr(payment, "amount", 0),
        getattr(visit, "consultation_fee", 0),
        weights,
        cost,
        explicit_consult=getattr(payment, "actual_consultation_fee", None),
        explicit_items=getattr(payment, "actual_drug_amount", None),
    )


def refunds_in_period(start, end, doctor_id=None, nurse_id=None):
    from backend.app.models import PatientReturn, Payment, Visit

    query = PatientReturn.query.filter(PatientReturn.state == "refunded",
                                       PatientReturn.refunded_at >= start, PatientReturn.refunded_at < end)
    if doctor_id or nurse_id:
        query = query.join(Visit, Visit.id == PatientReturn.visit_id).join(Payment, Payment.visit_id == Visit.id)
        if doctor_id:
            query = query.filter(Visit.doctor_id == doctor_id)
        if nurse_id:
            query = query.filter(Payment.nurse_id == nurse_id)
    return query.all()


def refund_breakdown(record):
    import json

    # Quarantined items are not resold, so their original cost is not reversed.
    parts = json.loads(record.items)
    total = -record.amount_cents / 100
    return dict(total=total, cost=0, profit=total, consultation=0, service=0,
                drug=-sum(p["cents"] for p in parts if p["category"] == "drug") / 100,
                consumable=-sum(p["cents"] for p in parts if p["category"] == "consumable") / 100)


def revenue_events(start, end, doctor_id=None, nurse_id=None, *, details=False):
    """收款、待发药撤销、延迟交付成本和退药退款各按实际发生时间入账。"""
    from backend.app import db
    from backend.app.models import Payment, Visit
    from backend.app.services.revenue_query import fetch_revenue_weights

    cancelled = db.and_(Payment.status == "revoked", Visit.delivery_state == "cancelled",
                        Visit.revoked_at.isnot(None))
    active = db.or_(Payment.status.is_(None), Payment.status != "revoked")

    def in_period(column):
        return db.and_(column >= start, column < end)

    query = Payment.query.join(Visit).filter(db.or_(
        db.and_(active, db.or_(in_period(Payment.payment_date), in_period(Visit.delivered_at))),
        db.and_(cancelled, db.or_(in_period(Payment.payment_date), in_period(Visit.revoked_at))),
    ))
    if doctor_id:
        query = query.filter(Visit.doctor_id == doctor_id)
    if nurse_id:
        query = query.filter(Payment.nurse_id == nurse_id)
    if details:
        query = query.options(
            db.joinedload(Payment.visit).joinedload(Visit.patient),
            db.joinedload(Payment.visit).joinedload(Visit.doctor),
            db.joinedload(Payment.nurse),
        )
    payments = query.options(db.joinedload(Payment.visit)).order_by(Payment.id.desc()).all()
    weights_by_visit = fetch_revenue_weights([p.visit_id for p in payments])
    events = []
    for p in payments:
        visit = p.visit
        weights = weights_by_visit.get(p.visit_id, {})
        # 历史订单无交付时间，沿用收款时计成本的规则。
        cost_at = visit.delivered_at or p.payment_date
        if visit.delivery_state in ("waiting", "cancelled"):
            cost_at = None
        receipt = allocate_revenue(
            p.amount, visit.consultation_fee, weights,
            weights.get("cost", 0) if cost_at == p.payment_date else 0,
            explicit_consult=p.actual_consultation_fee, explicit_items=p.actual_drug_amount,
        )
        if start <= p.payment_date < end:
            events.append((p.payment_date, p, "payment", None, receipt))
        if p.status == "revoked" and start <= visit.revoked_at < end:
            reversal = {key: -value for key, value in receipt.items()}
            events.append((visit.revoked_at, p, "cancellation", None, reversal))
        if cost_at and cost_at != p.payment_date and start <= cost_at < end:
            issue = allocate_revenue(0, 0, {}, weights.get("cost", 0))
            if issue["cost"]:
                events.append((cost_at, p, "delivery", None, issue))
    events.extend((r.refunded_at, r.visit.payment, "refund", r, refund_breakdown(r))
                  for r in refunds_in_period(start, end, doctor_id, nurse_id))
    return sorted(events, key=lambda event: event[0], reverse=True)
