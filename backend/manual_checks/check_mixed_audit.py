"""Seeded API journeys and an independent operator/stock/revenue audit on disposable MySQL."""
from collections import Counter
from datetime import timedelta
from random import Random

from flask_jwt_extended import create_access_token

from backend.app import db
from backend.app.models import Drug, DrugStockGroup, InventoryRecord, OperationLog, Patient, Payment, User, Visit
from backend.app.services.time_utils import local_now
from backend.manual_checks.check_stock_journeys import cents, check


def simulate(app, seed, limit):
    rng = Random(seed)
    client = app.test_client()
    headers, users, batches = {}, {}, []
    counts, expected = Counter(), Counter()
    expiry = str(local_now().date() + timedelta(days=180))
    with app.app_context():
        if Drug.query.first() or User.query.first():
            raise RuntimeError("Disposable empty database required")
        patient = Patient(name="模拟学生", student_id="TEST")
        db.session.add(patient)
        for role in ("doctor", "admin", "nurse", "finance"):
            user = User(username=role, role=role, real_name=role)
            db.session.add(user)
            db.session.flush()
            users[role] = user.id
            token = create_access_token(identity=str(user.id), additional_claims={"ver": user.token_version})
            headers[role] = {"Authorization": "Bearer " + token}
        db.session.commit()
        pid = patient.id

    def post(action, path, payload, status=200, target=None, kind="visit"):
        role = path.split("/")[0]
        response = client.post("/api/" + path, json=payload, headers=headers[role])
        check(response.status_code, status, (seed, sum(counts.values()), action, response.json.get("msg")))
        counts[action] += 1
        result = response.json.get("data") or {}
        if target is not None:
            key = result[target] if isinstance(target, str) else target
            expected[action, users[role], kind, key] += 1
        return result

    for i in range(12):
        batch = f"M{seed}-{i}"
        size = rng.choice([10, 12, 16, 20, 24])
        packs = rng.randint(12, 30)
        row = post("nurse_inbound", "nurse/inbound", dict(type=1, name=f"模拟药{i}", batch_no=batch,
                   pack_specification=f"{size}片/盒", pack_price=size, purchase_price=size / 2,
                   inbound_quantity=packs, retail_enabled=True, min_sale_unit="1片", min_sale_price=1.2,
                   expiry_date=expiry), 201, "pack_drug_id", "drug")
        batches.append(dict(pack=row["pack_drug_id"], retail=row["retail_drug_id"], code=row["group_code"],
                            batch=batch, size=size, sealed=packs, total=packs * size))
    supplies = []
    for i in range(2):
        data = post("nurse_inbound", "nurse/inbound", dict(type=3, name=f"耗材{i}", batch_no=f"S{i}",
                    specification="小号", unit="个", price=i, billable=bool(i), purchase_price=0.2,
                    inbound_quantity=9000, expiry_date=expiry), 201, "drug_id", "drug")
        supplies.append(data["drug_id"])
    left = dict.fromkeys(supplies, 9000)
    revenue = 0
    delivered = {}
    while sum(counts.values()) < limit:
        remaining = limit - sum(counts.values())
        b = rng.choice(batches)
        pack, retail, size = b["pack"], b["retail"], b["size"]
        with app.app_context():
            version = db.session.get(Drug, pack).version
        base = dict(version=version, expected_packs=b["sealed"], expected_units=b["total"], group_code=b["code"])
        choice = rng.randrange(100)
        if remaining < 8 or b["sealed"] < 4 or choice < 5:
            qty = rng.randint(2, 15)
            post("stock_refill", "nurse/inventory/refill", dict(base, packs=qty, request_id=f"mix-{seed}-{remaining}",
                 expiry_date=expiry, batch_no=b["batch"]), 200, pack, "drug")
            b["sealed"] += qty
            b["total"] += qty * size
            continue
        if choice < 12:
            b["sealed"] -= 1
            b["total"] += rng.choice([-1, 0, 1])
            post("stock_count", "nurse/inventory/group", dict(base, actual_packs=b["sealed"],
                 actual_loose_units=b["total"] - b["sealed"] * size, remark="实盘"), 200, pack, "drug")
            continue
        if choice < 21:
            for action in ("freeze", rng.choice(["release", "confirm"])):
                with app.app_context():
                    version = db.session.get(Drug, pack).version
                post("supplier_" + action, "nurse/supplier-return", dict(drug_id=pack, version=version,
                     action=action, quantity=1, reason="模拟"), 200, pack, "drug")
            if action == "confirm":
                b["sealed"] -= 1
                b["total"] -= size
            continue
        qty = rng.randint(1, size + 3)
        boxes = rng.randrange(2)
        if choice < 35:
            kind = rng.choice(["loan", "issue"])
            path = "nurse/internal-issues"
            key = post("internal_" + kind, path, dict(drug_id=retail, quantity=qty, version=version,
                       department="模拟科室", recipient="模拟", kind=kind), 201, "id", "internal_issue")["id"]
            boxes = 0
            restore = 0
            if kind == "loan":
                action = rng.choice(["return", "consume"])
                post("internal_" + action, f"{path}/{key}", dict(action=action, quantity=qty,
                     remaining=qty, checked=True), 200, key, "internal_issue")
                restore = qty if action == "return" else 0
        else:
            restore = 0
            index = rng.randrange(2)
            supply = supplies[index]
            number = rng.randint(1, 3)
            lines = [(retail, qty), (pack, boxes), (supply, number)]
            order = dict(patient_id=pid, diagnosis="模拟", items=[
                dict(drug_id=k, quantity=q, usage="模拟", is_scattered=False) for k, q in lines if q])
            if choice >= 96:
                order["items"][0]["quantity"] = b["total"] + 1
                post("overstock_blocked", "doctor/visits", order, 400)
                continue
            vid = post("doctor_prescribe", "doctor/visits", order, 201, "visit_id")["visit_id"]
            path = f"nurse/visits/{vid}/"
            if choice < 41:
                post("nurse_reject", path + "reject", dict(reason="模拟"), 200, vid)
                continue
            post("nurse_verify", path + "verify", {}, 200, vid)
            paid = post("nurse_execute", path + "execute", dict(defer_delivery=choice < 62), 200, vid)
            value = qty * 120 + boxes * size * 100 + number * index * 100
            check(cents(paid["amount"]), value, (seed, vid))
            if choice < 49:
                post("nurse_revoke", path + "revoke", dict(reason="模拟"), 200, vid)
                continue
            if choice < 62:
                post("nurse_deliver", path + "deliver", {}, 200, vid)
            if choice >= 86:
                post("duplicate_blocked", path + "execute", {}, 400)
            left[supply] -= number
            revenue += value
            delivered[vid] = (retail, boxes * size + qty, supply, number)
            if 62 <= choice < 71:
                with app.app_context():
                    line = db.session.get(Visit, vid).items.filter_by(drug_id=retail).one().id
                back = rng.randint(1, qty)
                data = post("return_register", "nurse/returns", dict(visit_id=vid, reason="模拟",
                            items=[dict(item_id=line, quantity=back, returned=0)]), 201, "id", "patient_return")
                key = data["id"]
                check(data["amount_cents"], back * 120, (seed, vid))
                post("return_review", f"admin/returns/{key}/review", dict(approve=True, note="模拟"),
                     200, key, "patient_return")
                post("refund_finance", f"finance/returns/{key}/confirm", dict(amount_cents=back * 120,
                     reference=f"TEST-{seed}-{vid}"), 200, key, "patient_return")
                revenue -= back * 120
        b["sealed"] -= boxes
        b["total"] -= boxes * size + qty
        while b["sealed"] * size > b["total"]:
            b["sealed"] -= 1
        b["total"] += restore
    return audit(app, headers, batches, left, counts, expected, delivered, revenue)


def audit(app, headers, batches, left, counts, expected, delivered, revenue):
    client = app.test_client()
    with app.app_context():
        logs = OperationLog.query.all()
        actual = Counter((r.action_type, r.user_id, r.target_type, r.target_id) for r in logs)
        ids = {r.id for r in logs}
        ledger = InventoryRecord.query.all()
        movements = Counter()
        issues = Counter()
        for r in ledger:
            if not r.nurse_id:
                raise AssertionError(("missing actor", r.id))
            delta = r.new_stock - r.old_stock if r.base_delta is None else r.base_delta
            movements[r.drug_id] += delta
            if r.visit_id:
                issues[r.visit_id, r.drug_id] += -delta
        for vid, (retail, qty, supply, number) in delivered.items():
            check(issues.pop((vid, retail)), qty, vid)
            check(issues.pop((vid, supply)), number, vid)
        check(len(issues), 0, "extra issues")
        check(Payment.query.count(), counts["nurse_execute"], "payments")
        check(Visit.query.count(), counts["doctor_prescribe"], "prescriptions")
        for b in batches:
            g = DrugStockGroup.query.filter_by(group_code=b["code"]).one()
            check((g.total_units, g.pack_drug.stock, g.retail_drug.stock, movements[b["retail"]]),
                  (b["total"], b["sealed"], b["total"], b["total"]), b["code"])
        for key, balance in left.items():
            check((db.session.get(Drug, key).stock, movements[key]), (balance, balance), key)
        result = Counter(logs=len(logs), ledger=len(ledger), missing=sum((expected - actual).values()),
                         extra=sum((actual - expected).values()), delivered=len(delivered), cents=revenue)
    path = "/api/admin/operation-logs"
    check(client.get(path, headers=headers["nurse"]).status_code, 403, "permissions")
    seen = []
    for i in range(0, len(ids), 100):
        body = client.get(path, headers=headers["admin"], query_string=dict(page=i // 100 + 1, size=100)).json
        check(body["meta"]["total"], len(ids), "total")
        seen.extend(r["id"] for r in body["data"])
    result["page_duplicates"] = len(seen) - len(set(seen))
    result["page_missing"] = len(ids - set(seen))
    filtered = client.get(path, headers=headers["admin"], query_string=dict(action_type="nurse_execute")).json
    check(filtered["meta"]["total"], counts["nurse_execute"], "filter")
    report = client.get("/api/admin/statistics/revenue", headers=headers["admin"]).json
    check(cents(report["data"]["total_revenue"]), revenue, "revenue")
    return dict(counts=counts, audit=result)


def run_seed(seed):
    from unittest.mock import patch
    from backend.app import create_app
    from backend.manual_checks.check_mysql_stock import private_mysql
    from scripts.validate_mysql_alembic import run_upgrade

    with private_mysql() as sandbox:
        with patch("scripts.validate_mysql_alembic.migration_config", sandbox.config):
            run_upgrade(sandbox, "race")
        app = create_app(sandbox.config(sandbox.url("race")))
        try:
            result = simulate(app, seed, 10000)
        finally:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
    print(seed, result["audit"], flush=True)
    return result


def main():
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context

    with ProcessPoolExecutor(5, mp_context=get_context("spawn")) as pool:
        results = list(pool.map(run_seed, range(20261217, 20261227)))
    counts = sum((r["counts"] for r in results), Counter())
    totals = sum((r["audit"] for r in results), Counter())
    print("counts", counts)
    print("audit", totals)
    check(sum(counts.values()), 100000, "business calls")
    check(totals["logs"], 100000 - counts["duplicate_blocked"] - counts["overstock_blocked"], "log count")
    for result in results:
        for field in ("missing", "extra", "page_duplicates", "page_missing"):
            check(result["audit"][field], 0, field)


if __name__ == "__main__":
    main()
