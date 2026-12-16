"""Exercise the Flask API against a fresh temporary DB. Only catalog labels are read."""
import argparse
import csv
import json
import secrets
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from time import monotonic

from backend.app import create_app, db
from backend.app.models import Drug, DrugStockGroup, InventoryRecord, Payment, User, Visit
from backend.app.services.time_utils import local_now


def load_rows(folder, table):
    with (folder / (table + ".csv")).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def check(actual, expected, field):
    if actual != expected:
        raise AssertionError(f"{field}: got {actual!r}, expected {expected!r}")


def cents(value):
    return int(round(Decimal(str(value)) * 100))


class Trial:
    def __init__(self, app):
        self.client = app.test_client()
        self.headers = {}
        self.stats = Counter()
        self.totals = Counter()
        self.stock = {}
        self.results = []
        self.start = local_now().date()
        self.calls = 0
        with app.app_context():
            db.create_all()
            for role in ("doctor", "nurse", "admin"):
                user = User(username=role, role=role, real_name="模拟" + role)
                password = secrets.token_urlsafe(24)
                user.set_password(password)
                db.session.add(user)
                db.session.commit()
                response = self.client.post("/api/auth/login", json=dict(username=role, password=password))
                check(response.status_code, 200, "login")
                self.headers[role] = {"Authorization": "Bearer " + response.json["access_token"]}

    def api(self, path, payload=None, status=200, method=None, **query):
        self.calls += 1
        response = self.client.open("/api/" + path, method=method or ("GET" if payload is None else "POST"),
                                    headers=self.headers[path.split("/")[0]], json=payload, query_string=query)
        body = response.get_json() or {}
        if response.status_code != status:
            raise AssertionError(f"{path}: {response.status_code} != {status}, {body.get('msg')}")
        return body.get("data")

    def discover(self, name, spec, ids, kind):
        def present(term):
            rows = self.api("doctor/drugs/search", keyword=term)
            return ids.issubset({row["id"] for row in rows if not row["out_of_stock"]})
        if present(name):
            return "name"
        self.stats[kind + "_name_miss"] += 1
        if spec and present(spec):
            return "spec"
        raise AssertionError(f"{kind} not found by name or specification")

    def journey(self, app, index, drug, material, service):
        seq = f"SIM{index:04d}"
        expiry = str(self.start + timedelta(days=30 + index % 360))
        unit = {"片剂": "片", "胶囊剂": "粒", "颗粒剂": "袋"}[drug["剂型"]]
        size = (10, 12, 16, 20, 24)[index % 5]
        portion = 1 + (index // 5) % 2
        packs = 3 + index % 7
        pieces = 12 + index % 19
        spec = (drug["规格"].strip() + "×" if drug["规格"].strip() else "") + f"{size}{unit}/盒"
        price = 71 + index % 23
        pack_price = size * price
        loose_price = portion * price + 11
        billable = material["是否可计费"] == "可计费"
        if not billable:
            self.stats["nonbillable"] += 1
        mat_price = 35 + index % 301 if billable else 0
        fee = (index % 4) * 100
        supply = dict(type=3, billable=billable, name=material["品名"], specification=material["规格型号"],
                      unit=material["包装单位"], batch_no=seq, price=mat_price / 100,
                      purchase_price=0.2, inbound_quantity=pieces, expiry_date=expiry)
        medicine = dict(type=1, name=drug["通用名"], pack_specification=spec, batch_no=seq,
                        pack_price=pack_price / 100, purchase_price=size * 0.4, inbound_quantity=packs,
                        retail_enabled=True, min_sale_unit=f"{portion}{unit}",
                        min_sale_price=loose_price / 100, expiry_date=expiry)
        item = self.api("nurse/inbound", medicine, 201)
        pack_id, retail_id = item["pack_drug_id"], item["retail_drug_id"]
        code = item["group_code"]
        material_id = self.api("nurse/inbound", supply, 201)["drug_id"]
        if index % 10 == 0:
            self.api("nurse/inbound", medicine, 409)
            self.api("nurse/inbound", supply, 409)
            self.stats["duplicate_pairs"] += 1
        if index % 4 == 0:
            self.api("nurse/inventory/refill", dict(group_code=code, batch_no=seq, expiry_date=expiry,
                                                   version=1, request_id=seq, expected_packs=packs, expected_units=size * packs, packs=2))
            packs += 2
            self.stats["pack_refills"] += 1
        if index % 5 == 0:
            self.api(f"admin/drugs/{material_id}/inbound", dict(version=1, request_id="s" + seq, quantity=3, remark="模拟补货"))
            pieces += 3
            self.stats["supply_refills"] += 1
        opened = int(index % 4 == 1)
        if opened:
            self.api("nurse/inventory/group", dict(group_code=code, actual_packs=packs - 1,
                                                  version=1, actual_loose_units=size, expected_packs=packs,
                                                  expected_units=size * packs, remark="模拟实盘已开一件"))
            self.stats["counts"] += 1
        patient = self.api("doctor/patient", dict(name="演练" + seq, student_id=seq, age=20,
                                                 gender="女" if index % 2 else "男"), 201)
        boxes = (0, 1, 1, 0, 2)[index % 5]
        portions = (1, 0, size // portion + 1, size // portion, 2)[index % 5]
        quantity = 1 + index % 6
        issue = boxes * size + portions * portion
        split = (max(0, portions * portion - opened * size) + size - 1) // size
        self.stats["split_packs"] += split
        self.stats["mixed" if boxes and portions else "whole" if boxes else "portions"] += 1
        drug_search = self.discover(medicine["name"], spec, {pack_id, retail_id}, "drug")
        supply_search = self.discover(supply["name"], supply["specification"], {material_id}, "supply")
        add_later = index % 3 == 0
        lines = [(pack_id, boxes), (retail_id, portions), (material_id, 0 if add_later else quantity)]
        order = dict(patient_id=patient["id"], diagnosis="流程模拟", consultation_fee=fee / 100,
                     items=[dict(drug_id=key, quantity=q, usage="仅流程测试", is_scattered=False)
                            for key, q in lines if q])
        vid = self.api("doctor/visits", order, 201)["visit_id"]
        path = f"nurse/visits/{vid}"
        pending = self.api("nurse/pending-visits")
        check([r["status"] for r in pending if r["visit_id"] == vid], ["pending"], "pending")
        before = self.api(path)
        check(before["stock_error"], None, "availability")
        check(before["stock_plan"][code]["opened_packs"], split, "split preview")
        self.api(path + "/verify", {})
        if add_later:
            candidates = self.api("nurse/services/search", keyword=supply["name"])
            matches = [r for r in candidates if r["batch_no"] == seq and r["type"] == 3]
            check([(r["id"], r["stock"], r["expiry_date"]) for r in matches],
                  [(material_id, pieces, expiry)], "nurse selection")
            edits = path + "/service-items"
            self.api(edits, dict(drug_id=material_id, quantity=pieces + 1), 400)
            added = self.api(edits, dict(drug_id=matches[0]["id"], quantity=1), 201)
            target = edits + "/" + str(added["item_id"])
            self.api(target, dict(quantity=pieces + 1), 400, "PUT")
            self.api(target, dict(quantity=quantity), method="PUT")
            self.stats["oversized_rejected"] += 2
            self.stats["nurse_supplies"] += 1
        service_fee = 0
        if index % 4 == 2:
            projects = self.api("nurse/services/search", keyword=f"S{index - 1 - (index - 1) % 100}")
            check([r["id"] for r in projects if r["type"] == 2], [service], "service selection")
            self.api(path + "/service-items", dict(drug_id=service, quantity=1), 201)
            service_fee = 325
            self.stats["services"] += 1
        verified = self.api(path)
        check(verified["status"], "nurse_verified", "verify")
        check(cents(verified["total_amount"]), fee + boxes * pack_price + portions * loose_price
              + mat_price * quantity + service_fee, "post-edit amount")
        if billable and index % 8 == 3:
            mid = next(row["item_id"] for row in verified["items"] if row["type"] == 3)
            mat_price -= 5
            self.api(path + f"/items/{mid}/modify", dict(new_price=mat_price / 100,
                                                       modify_reason="模拟调价"), method="PUT")
            self.stats["changes"] += 1
        drug_cents = boxes * pack_price + portions * loose_price
        payable = fee + drug_cents + mat_price * quantity + service_fee
        method = ("cash", "card", "other")[(index // 3 + index) % 3]
        deferred = index % 10 in (3, 4, 7)
        payment = self.api(path + "/execute", dict(payment_method=method, defer_delivery=deferred))
        if index % 10 == 3:
            self.api(path + "/deliver", {})
            self.stats["later_delivery"] += 1
        check(cents(payment["amount"]), payable, "payment")
        self.api(f"nurse/payments/{payment['payment_id']}/print", {}, method="PUT")
        receipt = self.api(path)
        check(receipt["status"], "completed", "completed")
        snapshot = receipt["receipt_snapshot"]
        check(snapshot["planned_stock" if receipt["delivery_state"] == "waiting" else "stock_plan"][code]["issued_units"], issue, "issued units")
        check(len(snapshot["items"]), int(boxes > 0) + int(portions > 0) + 1 + int(service_fee > 0), "receipt")
        if index % 10 == 2:
            self.api(path + "/execute", dict(payment_method=method), 400)
            self.stats["duplicate_checkout"] += 1
        revoked = index % 10 == 7 or index % 10 == 4
        if revoked:
            self.api(path + "/revoke", dict(reason="模拟未发药撤销"))
            self.api(path + "/revoke", dict(reason="重复"), 400)
            self.stats["revoked"] += 1
        else:
            self.totals.update(total_revenue=payable, drug_revenue=drug_cents, consumable_revenue=mat_price * quantity,
                               consultation_revenue=fee, service_revenue=service_fee)
            self.stats["net_sales"] += 1
        after = size * packs - (0 if revoked else issue)
        sealed = packs - opened - (0 if revoked else boxes + split)
        mat_after = pieces - (0 if revoked else quantity)
        with app.app_context():
            group = DrugStockGroup.query.filter_by(group_code=code).one()
            check((group.total_units, group.pack_drug.stock, group.retail_drug.stock),
                  (after, sealed, after // portion), "stock")
            check(db.session.get(Drug, material_id).stock, mat_after, "supply")
            check(db.session.get(Visit, vid).status, "revoked" if revoked else "completed", "status")
            paid = Payment.query.filter_by(visit_id=vid).one()
            check((paid.receipt_printed, paid.status == "revoked"), (True, revoked), "receipt/payment")
            movements = InventoryRecord.query.filter_by(visit_id=vid).all()
            expected = [(retail_id, "dispense", issue // portion), (material_id, "dispense", quantity)]
            if revoked:
                expected = []
            check(sorted((r.drug_id, r.operation_type, r.old_stock - r.new_stock) for r in movements),
                  sorted(expected), "ledger")
        self.stock[pack_id] = (size * packs, 0 if revoked else issue, 0, after)
        self.stock[material_id] = (pieces, 0 if revoked else quantity, 0, mat_after)
        self.results.append(dict(case=index, batch=seq, drug=drug["资料编号"], material=material["资料编号"],
                                 drug_search=drug_search, supply_search=supply_search, visit=vid,
                                 method=method, issued=issue, split=split, sealed=sealed, loose=after - sealed * size,
                                 supply_out=quantity, supply_balance=mat_after, paid_cents=payable, revoked=revoked))

    def reconcile(self):
        dates = dict(start_date=str(self.start), end_date=str(local_now().date()))
        revenue = self.api("admin/statistics/revenue", **dates)
        for key, value in self.totals.items():
            check(cents(revenue[key]), value, key)
        rows = self.api("nurse/inventory/monthly-report", **dates)
        check(len(rows), len(self.stock), "report rows")
        for row in rows:
            actual = tuple(row[k] for k in ("opening_stock", "inbound", "outbound", "adjustment", "closing_stock"))
            check(actual, (0, *self.stock[row["drug_id"]]), f"monthly {row['drug_id']}")
        outbound = self.api("admin/statistics/drug-outbound", **dates)["summary"]
        check(cents(outbound["total_amount"]), self.totals["drug_revenue"] + self.totals["consumable_revenue"],
              "outbound amount")
        check(self.api("nurse/pending-visits"), [], "queue")


def run(folder, limit, report):
    rng = Random(20261216)
    drugs = [r for r in load_rows(folder, "drugs") if r["剂型"] in ("片剂", "胶囊剂", "颗粒剂")]
    rng.shuffle(drugs)
    drugs = list({row["通用名"]: row for row in drugs}.values())
    materials = [r for r in load_rows(folder, "consumables") if r["是否可计费"] in ("可计费", "不可计费")]
    rng.shuffle(materials)
    services = load_rows(folder, "services")
    if not 1 <= limit <= len(drugs):
        raise ValueError("Not enough distinct catalog names")
    started = monotonic()
    with TemporaryDirectory() as tmp:
        class Config:
            TESTING = True
            SCHEDULER_ENABLED = False
            SECRET_KEY = secrets.token_hex(32)
            JWT_SECRET_KEY = secrets.token_hex(32)
            SQLALCHEMY_DATABASE_URI = "sqlite:///" + (Path(tmp) / "trial.db").as_posix()
        app = create_app(Config)
        try:
            trial = Trial(app)
            for idx in range(limit):
                if idx % 100 == 0:
                    row = services[idx // 100]
                    service = trial.api("nurse/inbound", dict(type=2, name=row["项目名称"], batch_no=f"S{idx}",
                                        unit=row["计价单位"], specification="模拟项目", price=3.25), 201)["drug_id"]
                try:
                    trial.journey(app, idx + 1, drugs[idx], materials[idx % len(materials)], service)
                    if (idx + 1) % 100 == 0 or idx + 1 == limit:
                        trial.reconcile()
                        print("reconciled", idx + 1, "calls", trial.calls, "seconds", round(monotonic() - started, 2),
                              dict(trial.stats), flush=True)
                except Exception:
                    print("failed at", idx + 1, drugs[idx]["资料编号"], materials[idx % len(materials)]["资料编号"])
                    raise
            print("totals (cents)", dict(trial.totals))
            if report:
                with report.open("x", encoding="utf-8") as output:
                    json.dump(dict(calls=trial.calls, counts=trial.stats, totals_cents=trial.totals, cases=trial.results),
                              output, ensure_ascii=False, indent=2)
        finally:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--cases", type=int, default=1000)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    run(args.catalog, args.cases, args.report)
