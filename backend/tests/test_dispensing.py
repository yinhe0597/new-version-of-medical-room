import json
import unittest
from datetime import timedelta

from flask_jwt_extended import create_access_token

from backend.app import create_app, db
from backend.app.models import Drug, DrugStockGroup, InventoryRecord, Patient, Payment, User, Visit
from backend.app.services.time_utils import local_now
from backend.tests.test_drug_inbound_stock import TestConfig


class DispensingTests(unittest.TestCase):
    def setUp(self):
        config = TestConfig()
        if self._testMethodName == "test_concurrent_checkouts_and_atomic_rollback":
            from pathlib import Path
            from tempfile import TemporaryDirectory
            temp = TemporaryDirectory()
            self.addCleanup(temp.cleanup)
            config.SQLALCHEMY_DATABASE_URI = "sqlite:///" + (Path(temp.name) / "stock.db").as_posix()
        self.app = create_app(config)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()
        self.patient = Patient(name="模拟", student_id="T")
        db.session.add(self.patient)
        self.headers = {}
        for role in ("doctor", "nurse", "admin"):
            user = User(username=role, role=role, real_name=role)
            db.session.add(user)
            db.session.flush()
            token = create_access_token(identity=str(user.id), additional_claims={"ver": user.token_version})
            self.headers[role] = {"Authorization": "Bearer " + token}
        db.session.commit()
        self.payload = dict(type=1, name="模拟A", batch_no="Lot",
                            pack_specification="10片/盒", pack_price=10, purchase_price=5,
                            inbound_quantity=2, retail_enabled=True, min_sale_unit="1片",
                            min_sale_price=1.2, expiry_date=str(local_now().date() + timedelta(days=50)))
        data = self.post("nurse/inbound", self.payload, 201)
        self.g = DrugStockGroup.query.filter_by(group_code=data["group_code"]).one()
        self.p, self.r = self.g.pack_drug, self.g.retail_drug

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()

    def post(self, path, payload, status=200, role=None):
        r = self.client.post("/api/" + path, headers=self.headers[role or path.split("/")[0]], json=payload)
        self.assertEqual(r.status_code, status, r.get_json())
        return r.get_json().get("data")

    def order(self, *rows, status=201):
        items = [dict(drug_id=d.id, quantity=q, is_scattered=s, usage="模拟") for d, q, s in rows]
        result = self.post("doctor/visits", dict(patient_id=self.patient.id, diagnosis="模拟", items=items), status)
        if status == 201:
            return result["visit_id"]

    def step(self, visit, action, status=200, **payload):
        return self.post(f"nurse/visits/{visit}/{action}", payload, status)

    def test_ambiguous_units_and_unverified_legacy_are_blocked(self):
        self.order((self.p, 1, True), status=400)
        old = Drug(type=1, name="旧", price=10, stock=2, has_scattered=True,
                   conversion_rate=10, scattered_price=1.2)
        db.session.add(old)
        db.session.commit()
        self.order((old, 1, True), status=400)
        self.assertEqual(Visit.query.count(), 0)

    def test_no_repacking_at_order_or_review(self):
        visit = self.order((self.p, 1, False))
        self.p.stock = 0
        db.session.commit()
        self.step(visit, "verify", 400)
        self.order((self.p, 1, False), status=400)
        self.step(visit, "reject", reason="调整")
        self.order((self.r, 20, False))
        self.assertEqual(self.g.total_units, 20)

    def test_mixed_and_expired(self):
        self.order((self.p, 1, False), (self.r, 11, False), status=400)
        visit = self.order((self.p, 1, False), (self.r, 10, False))
        self.p.expiry_date = self.r.expiry_date = local_now().date() - timedelta(days=1)
        db.session.commit()
        self.step(visit, "verify", 400)
        self.order((self.r, 1, False), status=400)

    def pay(self, *rows):
        visit = self.order(*rows)
        self.step(visit, "verify")
        return visit, self.step(visit, "execute")

    def test_charged_by_portion_and_no_direct_reversal(self):
        visit, result = self.pay((self.r, 3, False))
        self.assertEqual((self.g.total_units, self.p.stock, self.r.stock), (17, 1, 17))
        receipt = json.loads(Payment.query.one().receipt_snapshot)
        self.assertEqual(receipt["stock_plan"][self.g.group_code]["opened_packs"], 1)
        self.assertEqual(float(result["amount"]), round(3.6 + float(db.session.get(Visit, visit).consultation_fee or 0), 2))
        before = (self.g.total_units, self.p.stock, self.r.stock)
        self.step(visit, "revoke", 400, reason="已交付")
        self.assertEqual((self.g.total_units, self.p.stock, self.r.stock), before)
        self.assertEqual(InventoryRecord.query.filter_by(visit_id=visit).count(), 1)

    def test_mixed_reversal_after_another_issue(self):
        vid, _ = self.pay((self.r, 2, False), (self.p, 1, False))
        self.pay((self.r, 5, False))
        self.step(vid, "revoke", 400, reason="错误数量", confirmed_sealed_packs={self.g.group_code: 2})
        self.step(vid, "revoke", 400, reason="退一盒", confirmed_sealed_packs={self.g.group_code: 1})
        self.assertEqual((self.g.total_units, self.p.stock, self.r.stock), (3, 0, 3))

    def test_two_orders_cannot_reserve_same_stock(self):
        first = self.order((self.p, 2, False))
        self.step(first, "verify")
        self.order((self.p, 2, False), status=400)
        self.step(first, "execute")
        self.step(first, "execute", 400)
        self.assertEqual(Payment.query.count(), 1)
        self.assertEqual(self.g.total_units, 0)
        self.assertEqual(Visit.query.count(), 1)

    def test_no_repack_at_payment(self):
        vid = self.order((self.p, 1, False))
        self.step(vid, "verify")
        self.p.stock = 0
        db.session.commit()
        self.step(vid, "execute", 400)
        self.assertEqual(Payment.query.count(), 0)

    def test_count_physical_loose_and_fill_missing_expiry(self):
        self.p.expiry_date = self.r.expiry_date = None
        db.session.commit()
        payload = dict(group_code=self.g.group_code, actual_packs=0, actual_loose_units=20,
                       version=self.p.version, expected_packs=2, expected_units=20, remark="确认", expiry_date=self.payload["expiry_date"])
        self.post("nurse/inventory/group", payload)
        self.post("nurse/inventory/group", payload, 409)
        self.assertEqual((self.p.stock, self.r.stock, str(self.r.expiry_date)), (0, 20, self.payload["expiry_date"]))
        self.order((self.p, 1, False), status=400)
        self.order((self.r, 20, False))

    def test_refill_retains_loose_and_rejects_stale_counts(self):
        self.pay((self.r, 3, False))
        refill = dict(group_code=self.g.group_code, batch_no="Lot", packs=2,
                      version=self.p.version, request_id="trial", expected_packs=1, expected_units=17, expiry_date=self.payload["expiry_date"])
        self.post("nurse/inventory/refill", dict(refill, batch_no="Other"), 400)
        self.post("nurse/inventory/refill", refill)
        self.post("nurse/inventory/refill", refill)
        self.assertEqual((self.g.total_units, self.p.stock, self.r.stock), (37, 3, 37))
        from backend.app.api.nurse import _compute_monthly_report
        day = local_now().date().isoformat()
        row = next(row for row in _compute_monthly_report(day, day)[0] if row.get("stock_group_code") == self.g.group_code)
        self.assertEqual((row["inbound"], row["outbound"], row["closing_stock"]), (40, 3, 37))

    def test_search_and_preview_distinguish_batches_and_sale_units(self):
        result = self.client.get("/api/doctor/drugs/search", headers=self.headers["doctor"]).get_json()
        retail = next(x for x in result["data"] if x["id"] == self.r.id)
        self.assertEqual((retail["batch_no"], retail["expiry_date"]), ("Lot", self.payload["expiry_date"]))
        visit = self.order((self.r, 3, False), (self.p, 1, False))
        def detail():
            return self.client.get(f"/api/nurse/visits/{visit}", headers=self.headers["nurse"]).get_json()["data"]
        plan = detail()["stock_plan"][self.g.group_code]
        self.assertEqual((plan["opened_packs"], plan["loose_after"], plan["unit_name"]), (1, 7, "片"))
        self.p.stock = 0
        db.session.commit()
        self.assertTrue(detail()["stock_error"])

    def legacy(self, loose=0):
        pack = Drug(type=1, name="旧A", batch_no="OLD", specification="10片/盒", unit="盒",
                    price=10, purchase_price=5, stock=2)
        retail = Drug(type=1, name="旧A散", batch_no="OLD", specification="1片", unit="片",
                      price=1.2, stock=loose)
        db.session.add_all([pack, retail])
        db.session.commit()
        return pack, retail, dict(pack_id=pack.id, retail_id=retail.id, expected_packs=2, expected_portions=loose,
                                  batch_no="OLD", pack_specification="10片/盒", min_sale_unit="1片",
                                  min_sale_price=1.2, expiry_date=self.payload["expiry_date"], confirmed=True)

    def test_empty_legacy_loose_can_sell_from_sealed_stock_after_review(self):
        p, r, link = self.legacy()
        old_visit, _ = self.pay((p, 1, False))
        data = self.post("nurse/inventory/link", dict(link, expected_packs=1), 201)
        self.assertEqual((p.status, r.status, p.stock, r.stock), (0, 0, 0, 0))
        self.step(old_visit, "revoke", 400, reason="不能退到停用行")
        g = DrugStockGroup.query.filter_by(group_code=data["group_code"]).one()
        self.assertEqual((g.pack_drug.stock, g.retail_drug.stock), (1, 10))
        self.pay((g.retail_drug, 3, False))
        self.assertEqual((g.pack_drug.stock, g.total_units), (0, 7))
        self.post("nurse/inventory/link", link, 400)

    def test_link_rejects_unverified_mismatches_and_open_orders(self):
        p, r, link = self.legacy(12)
        for override in [dict(batch_no="wrong"), dict(confirmed=False), dict(expected_portions=10),
                         dict(pack_specification="20片/盒"), dict(min_sale_unit="2片")]:
            self.post("nurse/inventory/link", dict(link, **override), 400)
        self.order((r, 1, False))
        self.post("nurse/inventory/link", link, 409)
        self.assertEqual((p.stock, r.stock, p.status, r.status), (2, 12, 1, 1))

    def test_transfer_counts_all_open_stock_without_fake_inbound(self):
        p, r, link = self.legacy(12)
        self.post("nurse/inventory/link", dict(link, min_sale_price=0.1), 400)
        self.assertEqual((p.stock, r.stock, p.status, r.status), (2, 12, 1, 1))
        data = self.post("nurse/inventory/link", link, 201)
        g = DrugStockGroup.query.filter_by(group_code=data["group_code"]).one()
        self.assertEqual((g.pack_drug.stock, g.retail_drug.stock, g.total_units), (2, 32, 32))
        from backend.app.api.nurse import _compute_monthly_report
        day = local_now().date().isoformat()
        row = next(row for row in _compute_monthly_report(day, day)[0] if row.get("stock_group_code") == g.group_code)
        self.assertEqual((row["inbound"], row["adjustment"]), (0, 32))

    def test_cancel_before_opening_and_reject_invalid_confirmation(self):
        vid, _ = self.pay((self.r, 3, False))
        for value in (-1, True, 2, 1.5):
            self.step(vid, "revoke", 400, reason="核对", confirmed_sealed_packs={self.g.group_code: value})
        self.step(vid, "revoke", 400, reason="尚未拆封", confirmed_sealed_packs={self.g.group_code: 1})
        self.assertEqual((self.p.stock, self.g.total_units), (1, 17))

    def test_outbound_report_and_excel_charge_per_portion(self):
        from io import BytesIO
        from openpyxl import load_workbook
        data = self.post("nurse/inbound", dict(self.payload, batch_no="B2", min_sale_unit="2片", min_sale_price=2.5), 201)
        retail = db.session.get(Drug, data["retail_drug_id"])
        vid, _ = self.pay((retail, 3, False))
        self.assertEqual(retail.stock, 7)
        day = local_now().date().isoformat()
        path = "/api/admin/statistics/drug-outbound"
        args = dict(headers=self.headers["admin"], query_string=dict(start_date=day, end_date=day))
        row = self.client.get(path, **args).get_json()["data"]["details"][0]
        self.assertEqual((row["is_scattered"], row["unit"], row["quantity"], row["amount"]), (True, "份", 3, 7.5))
        workbook = load_workbook(BytesIO(self.client.get(path + "/export", **args).data))
        cells = list(workbook["outbound"].values)[1]
        self.assertEqual(cells[9:14], ("份", "是", 3, 2.5, 7.5))
        self.step(vid, "revoke", 400, reason="已交付")
        db.session.get(Visit, vid).delivered_at -= timedelta(days=1)
        db.session.commit()
        self.assertEqual(self.client.get(path, **args).get_json()["data"]["details"], [])

    def test_concurrent_checkouts_and_atomic_rollback(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from unittest.mock import patch

        visits = [self.order((self.r, 15, False))] * 2
        self.step(visits[0], "verify")
        with patch("backend.app.api.nurse.describe_plans", side_effect=ValueError("snapshot failed")):
            self.step(visits[0], "execute", 400)
        self.assertEqual((self.g.total_units, self.p.stock, self.r.stock), (20, 2, 20))
        self.assertEqual(Payment.query.count(), 0)
        self.assertEqual(InventoryRecord.query.filter_by(visit_id=visits[0]).count(), 0)
        db.session.remove()
        barrier = Barrier(2)

        def execute(vid):
            with self.app.test_client() as client:
                barrier.wait(timeout=10)
                return client.post(f"/api/nurse/visits/{vid}/execute", json={},
                                   headers=self.headers["nurse"]).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(execute, visits)), [200, 400])
        self.assertEqual(Payment.query.count(), 1)
        self.assertEqual(DrugStockGroup.query.one().total_units, 5)

    def test_cannot_reintroduce_price_based_conversion(self):
        payload = dict(name="测试", specification="10片/盒", unit="盒", price=10, stock=2)
        split = dict(has_scattered=True, scattered_price=1.2, conversion_rate=10)
        self.post("admin/drugs", dict(payload, **split), 400)
        data = self.post("admin/drugs", payload, 201)
        response = self.client.put("/api/admin/drugs/" + str(data["id"]), headers=self.headers["admin"], json=split)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(db.session.get(Drug, data["id"]).has_scattered)

    def test_csv_and_excel_do_not_import_ambiguous_split_rows(self):
        from io import BytesIO
        from openpyxl import Workbook

        def upload(path, file, name):
            result = self.client.post("/api/admin/drugs/" + path, headers=self.headers["admin"],
                                      data={"file": (file, name)})
            self.assertEqual(result.status_code, 200, result.get_json())
            self.assertEqual(result.get_json()["data"]["failed"], 1)
        csv = "name,specification,unit,price,stock,has_scattered,conversion_rate,scattered_price\nX,10片/盒,盒,10,2,1,10,1.2\n"
        upload("import", BytesIO(csv.encode()), "legacy.csv")
        same = "name,specification,unit,price,stock,batch_no\n模拟A,10片/盒,盒,10,2,Lot\n"
        upload("import", BytesIO(same.encode()), "same.csv")
        self.assertEqual(Drug.query.filter_by(name="模拟A").count(), 1)
        book = Workbook()
        book.active.append(["序号", "药  名", "规格", "单位", "散装价", "购进价", "盒装价"])
        book.active.append([1, "X", "10片/盒", "盒", None, 5, 10])
        book.active.append([1, "X散", "1片", "片", 12, 0.5, 1.2])
        stream = BytesIO()
        book.save(stream)
        stream.seek(0)
        upload("import_xls", stream, "legacy.xlsx")
        self.assertIsNone(Drug.query.filter_by(name="X").first())

    def test_enable_retail_for_pack_only_batch_without_double_count(self):
        original = self.post("nurse/inbound", dict(self.payload, batch_no="BOX", retail_enabled=False), 201)
        pack = db.session.get(Drug, original["pack_drug_id"])
        link = dict(pack_id=pack.id, batch_no="BOX", expected_packs=2, expected_portions=0, confirmed=True,
                    expiry_date=self.payload["expiry_date"], pack_specification="10片/盒",
                    min_sale_unit="1片", min_sale_price=1.2)
        self.post("nurse/inventory/link", dict(link, min_sale_price=0.5), 400)
        self.assertEqual((pack.stock, pack.status), (2, 1))
        created = self.post("nurse/inventory/link", link, 201)
        previous = DrugStockGroup.query.filter_by(group_code=original["group_code"]).one()
        self.assertEqual((previous.total_units, pack.stock, pack.status), (0, 0, 0))
        current = DrugStockGroup.query.filter_by(group_code=created["group_code"]).one()
        self.post("nurse/inventory/link", dict(link, pack_id=current.pack_drug_id), 400)
        self.pay((current.retail_drug, 3, False))
        self.assertEqual((current.total_units, current.pack_drug.stock), (17, 1))
        from backend.app.api.nurse import _compute_monthly_report
        day = local_now().date().isoformat()
        rows = {r.get("stock_group_code"): r for r in _compute_monthly_report(day, day)[0]}
        self.assertEqual(rows[previous.group_code]["closing_stock"], 0)
        self.assertEqual(rows[current.group_code]["closing_stock"], 17)
        self.assertEqual(rows[previous.group_code]["adjustment"] + rows[current.group_code]["adjustment"], 0)

    def test_inventory_filter_by_sale_variant(self):
        for mode, drug in [("scattered", self.r), ("packed", self.p)]:
            result = self.client.get("/api/nurse/drugs?pack=" + mode, headers=self.headers["nurse"])
            self.assertEqual([row["id"] for row in result.get_json()["data"]], [drug.id])

    def supply(self, lot="C1", stock=3):
        payload = dict(type=3, name="模拟耗材", specification="小号", batch_no=lot, unit="个",
                       purchase_price=0.5, price=1.25, inbound_quantity=stock,
                       expiry_date=self.payload["expiry_date"])
        return db.session.get(Drug, self.post("nurse/inbound", payload, 201)["drug_id"])

    def test_full_name_and_batch_search_find_newer_lots(self):
        for idx in range(24):
            last = self.supply(f"C{idx:02d}")
        def lookup(keyword):
            return self.client.get("/api/doctor/drugs/search", query_string={"keyword": keyword},
                                   headers=self.headers["doctor"]).get_json()["data"]
        self.assertIn(last.id, {row["id"] for row in lookup("模拟耗材")})
        self.assertEqual([row["id"] for row in lookup("C23")], [last.id])
        self.assertLessEqual(len(lookup("")), 20)

    def test_nurse_can_identify_consumable_batch_before_adding(self):
        supply = self.supply()
        self.supply("C2")
        rows = self.client.get("/api/nurse/services/search?keyword=C1", headers=self.headers["nurse"]).get_json()["data"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["id"], rows[0]["batch_no"], rows[0]["expiry_date"], rows[0]["stock"]),
                         (supply.id, "C1", self.payload["expiry_date"], 3))

    def test_nurse_added_supply_cannot_exceed_balance_or_expiry(self):
        supply = self.supply()
        vid = self.order((self.p, 1, False), (supply, 2, False))
        self.step(vid, "verify")
        self.step(vid, "service-items", 400, drug_id=supply.id, quantity=2)
        supply.expiry_date = local_now().date() - timedelta(days=1)
        db.session.commit()
        self.step(vid, "service-items", 400, drug_id=supply.id, quantity=1)
        self.assertEqual(len(list(db.session.get(Visit, vid).items)), 2)
        self.assertEqual((supply.stock, Payment.query.count()), (3, 0))

    def test_quantity_change_replaces_one_line_without_overselling(self):
        supply = self.supply(stock=5)
        vid = self.order((self.p, 1, False), (supply, 2, False))
        self.step(vid, "verify")
        line = self.step(vid, "service-items", 201, drug_id=supply.id, quantity=1)
        url = f"/api/nurse/visits/{vid}/service-items/{line['item_id']}"
        def update(qty):
            return self.client.put(url, json={"quantity": qty}, headers=self.headers["nurse"]).status_code
        self.assertEqual(update(4), 400)
        self.assertEqual(update(3), 200)
        self.assertEqual((supply.stock, Payment.query.count()), (5, 0))
        self.step(vid, "execute")
        self.assertEqual((supply.stock, Payment.query.count()), (0, 1))

    def test_expired_consumable_cannot_be_increased(self):
        supply = self.supply()
        vid = self.order((supply, 1, False))
        self.step(vid, "verify")
        supply.expiry_date = local_now().date() - timedelta(days=1)
        db.session.commit()
        line = list(db.session.get(Visit, vid).items)[0]
        url = f"/api/nurse/visits/{vid}/service-items/{line.id}"
        response = self.client.put(url, json={"quantity": 2}, headers=self.headers["nurse"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual((line.quantity, supply.stock), (1, 3))

    def test_daily_inventory_report(self):
        from datetime import datetime, time
        from io import BytesIO
        from openpyxl import load_workbook
        from backend.app.models import DailyStockSnapshot, StockDailyReport
        from backend.app.services.time_utils import local_naive_to_utc
        from backend.app.services.stock_audit import generate_daily_reports
        supply = self.supply()
        day = local_now().date() - timedelta(days=1)
        boundary = local_naive_to_utc(datetime.combine(day, time.min))
        for row in InventoryRecord.query.all():
            row.timestamp = boundary + timedelta(hours=1)
        for offset, amount in ((0, 0), (1, 19)):
            db.session.add(DailyStockSnapshot(drug_id=self.r.id, date=day + timedelta(days=offset),
                           created_at=boundary + timedelta(days=offset), base_units=amount, stock=amount))
        db.session.commit()
        generate_daily_reports(self.app)
        generate_daily_reports(self.app)
        self.assertEqual(StockDailyReport.query.count(), 1)
        path = "admin/stock-audit/daily"
        result = self.period_data(path, day=str(day))
        self.assertEqual((result["differences"], result["unverified"]), (1, 1))
        rows = {r["drug_id"]: r for r in result["rows"]}
        self.assertEqual(rows[self.p.id]["difference"], -1)
        self.assertIsNone(rows[supply.id]["difference"])
        self.assertFalse(result["changed"])
        url = "/api/" + path
        params = dict(day=str(day))
        self.assertEqual(self.client.get(url, headers=self.headers["nurse"], query_string=params).status_code, 403)
        response = self.client.get(url + "/export", headers=self.headers["admin"], query_string=params)
        book = load_workbook(BytesIO(response.data))
        self.assertEqual(book.active.max_row, 3)
        DailyStockSnapshot.query.filter_by(date=day).one().base_units = 1
        db.session.commit()
        review = self.period_data(path, **params)
        self.assertTrue(review["changed"])
        self.assertFalse(review["review"]["logs_changed"])
        change, = review["review"]["stock_changes"]
        self.assertEqual((change["drug_id"], change["batch_no"]), (self.p.id, "Lot"))
        self.assertIn("期初 0 → 1", change["message"])
        self.assertIn("差异 -1 → -2", change["message"])
        response = self.client.get(url + "/export", headers=self.headers["admin"], query_string=params)
        book = load_workbook(BytesIO(response.data))
        self.assertEqual(book["归档后变化"]["C2"].value, change["message"])
        db.session.execute(db.text("UPDATE stock_daily_report SET payload='{}'"))
        db.session.commit()
        for suffix in ("", "/export"):
            self.assertEqual(self.client.get(url + suffix, headers=self.headers["admin"],
                                             query_string=params).status_code, 409)

    def test_daily_log_changes(self):
        from backend.app.models import OperationLog
        from backend.app.services.stock_audit import generate_daily_reports
        from backend.app.models import utcnow
        log = OperationLog(user_id=1, action_type="audit_test", summary="原始记录",
                           timestamp=utcnow() - timedelta(days=1))
        db.session.add(log)
        db.session.commit()
        generate_daily_reports(self.app)
        path = "admin/stock-audit/daily"
        self.assertFalse(self.period_data(path)["changed"])
        db.session.execute(db.text("UPDATE operation_log SET summary='changed' WHERE id=:id"), {"id": log.id})
        db.session.commit()
        result = self.period_data(path)
        self.assertEqual(result["alerts"], [])
        self.assertTrue(result["review"]["logs_changed"])
        self.assertEqual(result["review"]["stock_changes"], [])
        alert, = result["review"]["integrity_alerts"]
        self.assertEqual(alert["code"], "modified")
        self.assertIn(f"#{log.id}", alert["message"])

    def test_daily_invalid_and_missing(self):
        path = "/api/admin/stock-audit/daily"
        for value in ("abc", "9999-12-31", str(local_now().date())):
            self.assertEqual(self.client.get(path, headers=self.headers["admin"],
                                             query_string=dict(day=value)).status_code, 400)
        self.assertFalse(self.period_data("admin/stock-audit/daily")["available"])

    def test_protected_audit_rows(self):
        from backend.app.models import OperationLog
        row = OperationLog.query.first()
        row.summary = "changed"
        with self.assertRaises(ValueError):
            db.session.commit()
        db.session.rollback()
        with self.assertRaises(ValueError):
            OperationLog.query.delete()
        db.session.rollback()
        db.session.delete(row)
        with self.assertRaises(ValueError):
            db.session.commit()
        db.session.rollback()

    def test_audit_integrity_and_alerts(self):
        from backend.app.models import OperationLog
        path = "admin/stock-audit"
        self.assertEqual(self.client.get("/api/" + path, headers=self.headers["nurse"]).status_code, 403)
        self.assertEqual(self.period_data(path)["verified"], 1)
        self.post("nurse/inventory/group", dict(group_code=self.g.group_code, actual_packs=1, actual_loose_units=9,
                  version=self.p.version, expected_packs=2, expected_units=20, remark="损耗"))
        for _ in range(3):
            vid = self.order((self.r, 2, False))
            self.step(vid, "verify")
            self.step(vid, "execute", defer_delivery=True)
            self.step(vid, "revoke", reason="模拟")
        data = self.period_data(path)
        self.assertEqual({x["code"] for x in data["alerts"]}, {"count_loss", "repeat_cancel"})
        self.assertEqual(data["verified"], OperationLog.query.count())
        db.session.execute(db.text("UPDATE operation_log SET summary='changed' WHERE id=1"))
        db.session.execute(db.text("DELETE FROM operation_log WHERE id=2"))
        db.session.commit()
        result = self.period_data(path)
        self.assertEqual({x["code"] for x in result["alerts"]}, {"modified", "deleted", "repeat_cancel"})

    def test_audit_unsigned_and_ordinary_loss(self):
        from backend.app.models import utcnow
        supply = self.supply()
        self.post("nurse/inventory", dict(drug_id=supply.id, version=supply.version, new_stock=1, remark="损耗"))
        db.session.execute(db.text("INSERT INTO operation_log (action_type,timestamp) VALUES ('legacy',:ts)"),
                           dict(ts=utcnow().strftime("%Y-%m-%d %H:%M:%S")))
        db.session.commit()
        result = self.period_data("admin/stock-audit")
        self.assertEqual(result["unsigned"], 1)
        self.assertEqual({x["code"] for x in result["alerts"]}, {"unsigned", "count_loss"})

    def test_audit_same_second_pages(self):
        from backend.app.models import OperationLog, utcnow
        stamp = utcnow().replace(microsecond=0)
        for i in range(7):
            db.session.add(OperationLog(user_id=1, action_type="audit_test", target_id=i, timestamp=stamp))
            db.session.add(InventoryRecord(drug_id=self.p.id, old_stock=i, new_stock=i + 1, timestamp=stamp))
        db.session.commit()
        for path, model in (("admin/operation-logs", OperationLog), ("nurse/inventory/records", InventoryRecord)):
            with self.subTest(path=path):
                ids = [row.id for row in model.query.order_by(model.timestamp.desc(), model.id.desc())]
                pages = [r["id"] for page in range(1, 6)
                         for r in self.period_data(path, page=page, size=2)]
                self.assertEqual(pages, ids)

    def test_audit_group_and_prescription(self):
        payload = dict(group_code=self.g.group_code, batch_no="Lot", expiry_date=self.payload["expiry_date"],
                       packs=1, expected_packs=2, expected_units=20, version=1, request_id="audit-refill")
        self.post("nurse/inventory/refill", payload)
        self.post("nurse/inventory/refill", payload)
        self.post("nurse/inventory/group", dict(group_code=self.g.group_code, actual_packs=2,
                  actual_loose_units=9, version=self.p.version, expected_packs=3, expected_units=30, remark="损耗"))
        vid = self.order((self.r, 2, False))
        self.order((self.r, 100, False), status=400)
        for action, before, after in (("stock_refill", 20, 30), ("stock_count", 30, 29)):
            rows = self.period_data("admin/operation-logs", action_type=action)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual((row["user_role"], row["target_id"]), ("nurse", self.p.id))
            details = json.loads(row["details"])
            self.assertEqual((details["before_units"], details["after_units"]), (before, after))
        row, = self.period_data("admin/operation-logs", action_type="doctor_prescribe")
        self.assertEqual((row["user_role"], row["target_id"]), ("doctor", vid))
        self.step(vid, "verify")
        records = self.period_data("admin/operation-logs", target_type="visit", target_id=vid)
        self.assertEqual([r["action_type"] for r in records], ["nurse_verify", "doctor_prescribe"])
        self.assertEqual(self.period_data("admin/operation-logs", target_type="visit", target_id=vid + 1), [])
        for invalid in (dict(target_type="visit"), dict(target_id="abc", target_type="visit")):
            response = self.client.get("/api/admin/operation-logs", headers=self.headers["admin"], query_string=invalid)
            self.assertEqual(response.status_code, 400)

    def test_snapshot_partial_retry(self):
        from run_prod import take_daily_snapshot
        from backend.app.models import DailyStockSnapshot
        day = local_now().date()
        db.session.add(DailyStockSnapshot(drug_id=self.p.id, date=day, stock=7))
        db.session.commit()
        take_daily_snapshot(self.app, day)
        take_daily_snapshot(self.app, day)
        rows = DailyStockSnapshot.query.filter_by(date=day).all()
        self.assertEqual({s.drug_id: s.stock for s in rows}, {self.p.id: 7, self.r.id: 0})

    def test_snapshot_after_split_and_count(self):
        from run_prod import take_daily_snapshot
        from backend.app.models import DailyStockSnapshot
        day = local_now().date()
        for row in InventoryRecord.query.all():
            row.timestamp -= timedelta(days=2)
        db.session.commit()
        self.pay((self.r, 3, False))
        self.post("nurse/inventory/group", dict(group_code=self.g.group_code, actual_packs=0,
                  actual_loose_units=16, version=self.p.version, expected_units=17, expected_packs=1, remark="实盘"))
        take_daily_snapshot(self.app, day)
        by_id = {s.drug_id: s for s in DailyStockSnapshot.query.filter_by(date=day)}
        self.assertEqual((by_id[self.p.id].stock, by_id[self.r.id].base_units, by_id[self.r.id].stock),
                         (2, 20, 20))

    def test_snapshot_same_second_dispense(self):
        from unittest.mock import patch
        from run_prod import take_daily_snapshot
        from backend.app.services.time_utils import local_naive_to_utc
        from backend.app.api.nurse import _compute_monthly_report
        day = local_now().date()
        stamp = local_naive_to_utc(local_now().replace(hour=0, minute=0, second=5, microsecond=0))
        for row in InventoryRecord.query.all():
            row.timestamp = stamp - timedelta(seconds=1)
        db.session.commit()
        with patch("backend.app.models.utcnow", return_value=stamp):
            take_daily_snapshot(self.app, day)
        self.pay((self.r, 3, False))
        record = InventoryRecord.query.filter(InventoryRecord.visit_id.isnot(None)).one()
        record.timestamp = stamp
        db.session.commit()
        rows, error = _compute_monthly_report(str(day), str(day))
        self.assertIsNone(error)
        row, = rows
        self.assertEqual([row[k] for k in ("opening_stock", "inbound", "outbound", "closing_stock")],
                         [0, 20, 3, 17])

    def test_physical_remainder(self):
        data = self.post("nurse/inbound", dict(self.payload, batch_no="Odd", min_sale_unit="2片", min_sale_price=3), 201)
        g = DrugStockGroup.query.filter_by(group_code=data["group_code"]).one()
        self.post("nurse/inventory/group", dict(group_code=g.group_code, actual_packs=1, actual_loose_units=9,
                                               version=g.pack_drug.version, expected_units=20, expected_packs=2, remark="损耗"))
        self.assertEqual((g.total_units, g.pack_drug.stock, g.retail_drug.stock), (19, 1, 9))
        self.pay((g.retail_drug, 5, False))
        day = str(local_now().date())
        result = self.client.get("/api/nurse/inventory/monthly-report", headers=self.headers["nurse"],
                                 query_string=dict(start_date=day, end_date=day)).json["data"]
        row = next(x for x in result if x.get("stock_group_code") == g.group_code)
        self.assertEqual([row[k] for k in ("opening_stock", "inbound", "outbound", "adjustment", "closing_stock")],
                         [0, 20, 10, -1, 9])

    def test_replay_after_balance_returns(self):
        payload = dict(group_code=self.g.group_code, batch_no="Lot", expiry_date=self.payload["expiry_date"],
                       packs=1, expected_packs=2, expected_units=20, version=1, request_id="sample-001")
        self.post("nurse/inventory/refill", payload)
        self.pay((self.p, 1, False))
        self.post("nurse/inventory/refill", payload)
        self.assertEqual(self.g.total_units, 20)
        self.post("nurse/inventory/refill", dict(payload, packs=3), 409)
        self.post("nurse/inventory/group", dict(group_code=self.g.group_code, actual_packs=1,
                  actual_retail_units=0, remark="旧客户端"), 409)
        self.post("nurse/inventory/group", dict(group_code=self.g.group_code, actual_packs=1,
                  actual_loose_units=1, remark="旧快照", expected_packs=2, expected_units=20, version=1), 409)

    def test_hold_lifecycle(self):
        from backend.app.models import utcnow
        vid = self.order((self.r, 15, False))
        self.order((self.p, 1, False), status=400)
        v = db.session.get(Visit, vid)
        before = v.hold_until
        self.step(vid, "verify")
        self.assertEqual(v.hold_until, before)
        v.hold_until = utcnow() - timedelta(seconds=1)
        db.session.commit()
        self.step(vid, "execute", 400)
        second = self.order((self.p, 2, False))
        self.step(vid, "reserve", 400)
        self.step(second, "reject", reason="取消")
        self.step(vid, "reserve")
        self.step(vid, "execute")
        self.assertEqual(self.g.total_units, 5)

    def test_waiting_holds_stock_until_delivery(self):
        vid = self.order((self.r, 15, False))
        self.step(vid, "verify")
        self.step(vid, "execute", defer_delivery=True)
        self.assertEqual((self.g.total_units, self.p.stock), (20, 2))
        self.assertFalse(InventoryRecord.query.filter_by(visit_id=vid).count())
        self.order((self.p, 1, False), status=400)
        self.assertIsNone(db.session.get(Visit, vid).hold_until)
        self.step(vid, "deliver")
        self.step(vid, "deliver", 400)
        self.assertEqual((self.g.total_units, self.p.stock), (5, 0))
        self.assertEqual(InventoryRecord.query.filter_by(visit_id=vid).count(), 1)
        self.assertEqual(Payment.query.count(), 1)
        self.assertEqual(db.session.get(Visit, vid).delivery_state, "delivered")

    def test_cancel_waiting_releases_without_restock(self):
        vid = self.order((self.p, 2, False))
        self.step(vid, "verify")
        self.step(vid, "execute", defer_delivery=True)
        self.step(vid, "revoke", reason="未发已退费")
        self.step(vid, "deliver", 400)
        self.assertFalse(InventoryRecord.query.filter_by(visit_id=vid).count())
        self.assertEqual((self.g.total_units, self.p.stock), (20, 2))
        self.order((self.p, 2, False))

    def test_short_count_freezes_batch_until_cancelled(self):
        vid = self.order((self.p, 1, False))
        self.step(vid, "verify")
        self.step(vid, "execute", defer_delivery=True)
        self.post("nurse/inventory/group", dict(group_code=self.g.group_code, actual_packs=0,
                  actual_loose_units=20, version=self.p.version, expected_packs=2, expected_units=20, remark="全部开封"))
        self.step(vid, "deliver", 400)
        def inventory():
            rows = self.client.get("/api/nurse/drugs", headers=self.headers["nurse"]).json["data"]
            return next(x for x in rows if x["id"] == self.r.id)
        self.assertTrue(inventory()["hold_conflict"])
        self.assertEqual(inventory()["available_stock"], 0)
        self.order((self.r, 1, False), status=400)
        self.step(vid, "revoke", reason="未交付退款")
        self.assertFalse(inventory()["hold_conflict"])
        self.assertEqual(inventory()["available_stock"], 20)
        self.assertEqual((self.p.stock, self.r.stock), (0, 20))

    def test_waiting_supply_no_oversell_after_short_count(self):
        supply = self.supply()
        vid = self.order((supply, 3, False))
        self.step(vid, "verify")
        self.step(vid, "execute", defer_delivery=True)
        self.post("nurse/inventory", dict(drug_id=supply.id, new_stock=2, version=supply.version, remark="少一"))
        self.step(vid, "deliver", 400)
        self.order((supply, 1, False), status=400)
        self.step(vid, "revoke", reason="取消")
        self.assertEqual(supply.stock, 2)

    def test_nonbillable_supply_tracks_cost_without_charging(self):
        payload = dict(type=3, name="模拟院内耗材", specification="小号", batch_no="NB1", unit="个",
                       purchase_price=0.5, price=0, inbound_quantity=5, expiry_date=self.payload["expiry_date"])
        self.post("nurse/inbound", payload, 400)
        self.post("nurse/inbound", dict(payload, billable=False, price=1), 400)
        key = self.post("nurse/inbound", dict(payload, billable=False), 201)["drug_id"]
        supply = db.session.get(Drug, key)
        vid = self.order((supply, 2, False))
        self.step(vid, "verify")
        self.step(vid, "service-items", 201, drug_id=key, quantity=1)
        visit = db.session.get(Visit, vid)
        self.assertEqual(sum(x.purchase_cost for x in visit.items), 1.5)
        for path, role, data in [(f"admin/drugs/{key}", "admin", dict(price=1)),
                                 (f"nurse/visits/{vid}/items/{visit.items.first().id}/modify",
                                  "nurse", dict(new_price=1, modify_reason="测试"))]:
            response = self.client.put("/api/" + path, headers=self.headers[role], json=data)
            self.assertEqual(response.status_code, 400, response.json)
        result = self.step(vid, "execute")
        self.assertEqual(result["amount"], visit.consultation_fee)
        self.assertEqual(supply.stock, 2)

    def test_verified_fefo_pricing_and_recheck(self):
        common = dict(self.payload, verified_identity=True, manufacturer="测试厂", dosage_form="片剂",
                      pack_specification="5mg×10片/盒", inbound_quantity=1)
        def lot(batch, days, price, **extra):
            payload = dict(common, batch_no=batch, min_sale_price=price,
                           expiry_date=str(local_now().date() + timedelta(days=days)))
            payload.update(extra)
            return self.post("nurse/inbound", payload, 201)["retail_drug_id"]
        self.post("nurse/inbound", dict(common, batch_no="no-strength", pack_specification="×10片/盒"), 400)
        late = lot("L", 50, 1.2)
        lot("wrong", 1, 1.1, manufacturer="其他厂")
        lot("form", 2, 1.1, dosage_form="分散片")
        lot("strength", 3, 1.1, pack_specification="10mg×10片/盒")
        lot("unknown", 4, 1.1, verified_identity=False)
        early = lot("E", 10, 1.3)
        row = dict(drug_id=late, quantity=14, usage="模拟")
        self.post("doctor/batch-plan", dict(row, drug_id=self.r.id), 400)
        self.post("doctor/batch-plan", dict(row, quantity=21), 400)
        self.post("doctor/batch-plan", dict(row, quantity=10), 400)
        plan = self.post("doctor/batch-plan", row)
        self.assertEqual([(x["drug_id"], x["quantity"]) for x in plan], [(early, 10), (late, 4)])
        payload = dict(patient_id=self.patient.id, diagnosis="模拟", items=[row])
        self.post("doctor/visits", payload, 400)
        row["confirmed_batches"] = plan
        db.session.get(Drug, early).price = 1.4
        db.session.commit()
        self.post("doctor/visits", payload, 409)
        row["confirmed_batches"] = self.post("doctor/batch-plan", row)
        vid = self.post("doctor/visits", payload, 201)["visit_id"]
        visit = db.session.get(Visit, vid)
        self.assertEqual(visit.items.count(), 2)
        self.assertEqual([x.split_line for x in visit.items], [1, 1])
        self.assertAlmostEqual(visit.total_amount - visit.consultation_fee, 18.8)
        self.step(vid, "verify")
        self.step(vid, "execute")
        self.assertEqual([db.session.get(Drug, key).stock for key in (early, late)], [0, 6])

    def test_supplier_hold_and_return(self):
        def change(drug, action, qty, status=200):
            self.post("nurse/supplier-return", dict(drug_id=drug.id, version=drug.version, action=action,
                      quantity=qty, reason="模拟退供"), status)
        change(self.r, "freeze", 1, 400)
        change(self.p, "freeze", 1)
        self.assertEqual((self.p.stock, self.r.stock), (2, 20))
        self.order((self.r, 11, False), status=400)
        self.pay((self.r, 7, False))
        self.assertEqual((self.p.stock, self.r.stock), (1, 13))
        change(self.p, "confirm", 1)
        change(self.p, "confirm", 1, 400)
        self.assertEqual((self.p.stock, self.r.stock, self.g.total_units), (0, 3, 3))
        rows = InventoryRecord.query.filter_by(operation_type="supplier_return").all()
        self.assertEqual(sorted((r.base_delta, r.sealed_delta) for r in rows), [(-10, -1), (0, 0)])
        from backend.app.api.nurse import _compute_monthly_report
        day = str(local_now().date())
        report = next(r for r in _compute_monthly_report(day, day)[0] if r.get("stock_group_code") == self.g.group_code)
        self.assertEqual((report["adjustment"], report["outbound"], report["closing_stock"]), (-10, 7, 3))
        supply = self.supply()
        self.order((supply, 2, False))
        change(supply, "freeze", 2, 400)
        change(supply, "freeze", 1)
        self.order((supply, 1, False), status=400)
        change(supply, "release", 1)
        self.assertEqual(supply.stock, 3)
        change(supply, "freeze", 1)
        change(supply, "confirm", 1)
        self.assertEqual(supply.stock, 2)
        self.order((supply, 1, False), status=400)

    def test_patient_return_quarantine(self):
        vid = self.order((self.r, 3, False))
        self.step(vid, "verify")
        self.step(vid, "execute", defer_delivery=True)
        payload = dict(visit_id=vid, reason="模拟隔离", items=[])
        self.post("nurse/returns", payload, 400)
        self.step(vid, "deliver")
        line = db.session.get(Visit, vid).items.one()
        payload["items"] = [dict(item_id=line.id, quantity=2, returned=0)]
        self.post("nurse/returns", dict(payload, items=payload["items"] * 2), 400)
        result = self.post("nurse/returns", payload, 201)
        self.assertEqual(result["amount_cents"], 240)
        self.post("nurse/returns", payload, 409)
        payload["items"][0]["returned"] = 2
        self.post("nurse/returns", payload, 400)
        path = f"admin/returns/{result['id']}/review"
        self.post(path, dict(approve=True), 403, role="nurse")
        self.post(path, dict(approve=False, note="待核对"))
        self.post(path, dict(approve=True, note="已核对"))
        self.post(path, dict(approve=True), 409)
        self.assertEqual((self.g.total_units, self.p.stock), (17, 1))
        self.assertEqual(InventoryRecord.query.filter_by(visit_id=vid).count(), 1)
        self.assertEqual(Payment.query.one().status, "completed")


    def period_data(self, path, **params):
        response = self.client.get("/api/" + path, headers=self.headers["admin"], query_string=params)
        self.assertEqual(response.status_code, 200, response.data)
        return response.json["data"]

    def previous_month_payment(self):
        from backend.app.services.time_utils import local_naive_to_utc
        vid = self.order((self.r, 3, False))
        self.step(vid, "verify")
        self.step(vid, "execute", defer_delivery=True)
        previous = local_now().replace(day=1) - timedelta(days=1)
        payment = Payment.query.one()
        payment.payment_date = local_naive_to_utc(previous)
        db.session.commit()
        return vid, payment.amount, str(previous.date())

    def day_report(self, day):
        return self.period_data("admin/statistics/revenue", start_date=day, end_date=day)

    def check_today_event(self, label, revenue, cost):
        from io import BytesIO
        from openpyxl import load_workbook
        day = str(local_now().date())
        categories = self.period_data("finance/revenue/by-type", start_time=day, end_time=day)
        self.assertEqual(categories["drug_revenue"], revenue)
        for field in ("doctor_id", "nurse_id"):
            self.assertEqual(self.period_data("admin/statistics/revenue", **{field: 99999})["total"], 0)
        result = self.client.get("/api/admin/statistics/revenue/export", headers=self.headers["admin"])
        sheet = load_workbook(BytesIO(result.data)).worksheets[0]
        row, = list(sheet.values)[1:]
        self.assertEqual((row[6], row[11], row[12]), (label, revenue, cost))

    def test_cross_month_cancellation(self):
        vid, amount, day = self.previous_month_payment()
        self.step(vid, "revoke", reason="未领药退款")
        self.assertEqual(self.day_report(day)["total_revenue"], amount)
        today = self.day_report(str(local_now().date()))
        self.assertEqual(today["total_revenue"], -amount)
        self.assertEqual(today["total_cost"], 0)
        self.assertEqual(today["details"][0]["event_type"], "cancellation")
        self.check_today_event("待发药撤销", -amount, 0)
        dashboard = self.period_data("finance/dashboard/summary")
        self.assertEqual(dashboard["prev_month_revenue"], amount)
        self.assertEqual(dashboard["month_revenue"], -amount)
        self.assertEqual(self.period_data("finance/profit-trend")[-1]["revenue"], -amount)
        self.assertEqual(self.g.total_units, 20)

    def test_cross_month_delivery(self):
        vid, amount, day = self.previous_month_payment()
        self.assertEqual(self.day_report(day)["total_revenue"], amount)
        self.assertEqual(self.day_report(day)["total_cost"], 0)
        self.step(vid, "deliver")
        self.assertEqual(self.day_report(day)["total_cost"], 0)
        today = self.day_report(str(local_now().date()))
        self.assertEqual(today["total_revenue"], 0)
        self.assertEqual(today["total_profit"], -1.5)
        self.assertEqual(today["details"][0]["event_type"], "delivery")
        self.check_today_event("发药成本", 0, 1.5)
        self.assertEqual(self.period_data("finance/dashboard/summary")["month_cost"], 1.5)
        self.assertEqual(self.period_data("finance/profit-trend")[-1]["cost"], 1.5)
        self.assertEqual(self.g.total_units, 17)

    def test_actual_refund_in_cents(self):
        from backend.app.models import PatientReturn, utcnow
        finance = User(username="finance", role="finance")
        db.session.add(finance)
        self.patient.patient_type = "staff"
        db.session.commit()
        token = create_access_token(identity=str(finance.id), additional_claims={"ver": finance.token_version})
        self.headers["finance"] = {"Authorization": "Bearer " + token}
        vid = self.order((self.r, 3, False))
        self.step(vid, "verify")
        self.step(vid, "execute", employee_discount=True, actual_consultation_fee=0, actual_drug_amount=1.01)
        item = db.session.get(Visit, vid).items.one()
        nurse = User.query.filter_by(role="nurse").one()
        def revenue():
            day = str(local_now().date())
            return self.client.get("/api/admin/statistics/revenue", headers=self.headers["admin"],
                                   query_string=dict(start_date=day, end_date=day)).json["data"]
        self.assertEqual(revenue()["total_revenue"], 1.01)
        for old, qty, cents in [(0, 1, 33), (1, 2, 68)]:
            data = self.post("nurse/returns", dict(visit_id=vid, reason="隔离",
                             items=[dict(item_id=item.id, quantity=qty, returned=old)]), 201)
            self.assertEqual(data["amount_cents"], cents)
            key = data["id"]
            path = f"finance/returns/{key}/confirm"
            body = dict(amount_cents=cents, reference=f"test-{key}")
            self.post(path, body, 409)
            self.post(f"admin/returns/{key}/review", dict(approve=True, note="通过"))
            self.post(path, body, 403, role="nurse")
            self.post(path, dict(body, amount_cents=999), 400)
            if old:
                self.post(f"admin/refund-delegates/{nurse.id}", dict(enabled=True))
                self.post(path, dict(body, reference="test-1"), 409, role="nurse")
                self.post(path, body, role="nurse")
                self.post(f"admin/refund-delegates/{nurse.id}", dict(enabled=False))
            else:
                self.post(path, body)
            self.post(path, body, 409)
        self.assertAlmostEqual(revenue()["total_revenue"], 0)
        self.assertEqual(self.g.total_units, 17)
        payment = Payment.query.one()
        payment.visit.delivered_at = payment.payment_date = utcnow() - timedelta(days=40)
        db.session.commit()
        self.assertAlmostEqual(revenue()["drug_revenue"], -1.01)
        self.assertEqual(PatientReturn.query.filter_by(state="refunded").count(), 2)
        from io import BytesIO
        from openpyxl import load_workbook

        def get(url):
            result = self.client.get("/api/" + url, headers=self.headers["finance"])
            self.assertEqual(result.status_code, 200)
            return result

        self.assertEqual(get("finance/dashboard/summary").json["data"]["today_revenue"], -1.01)
        self.assertEqual(get("finance/revenue/by-type").json["data"]["drug_revenue"], -1.01)
        self.assertEqual(get("finance/profit-trend").json["data"][-1]["revenue"], -1.01)
        rows = get("returns").json["data"]["rows"]
        self.assertTrue(all(not x["reason"] and not x["note"] for x in rows))
        export = load_workbook(BytesIO(get("admin/statistics/revenue/export").data))
        records = list(export.worksheets[0].values)[1:]
        self.assertEqual(sorted(row[11] for row in records), [-0.68, -0.33])
        self.assertTrue(all(row[6] == "退药冲减" for row in records))

    def test_patient_return_zero_and_legacy(self):
        from backend.app.models import PatientReturn
        supply = self.supply()
        supply.price = 0
        supply.billable = False
        db.session.commit()
        vid, _ = self.pay((supply, 1, False))
        visit = db.session.get(Visit, vid)
        payload = dict(visit_id=vid, reason="隔离", items=[
            dict(item_id=visit.items.one().id, quantity=1, returned=0)])
        visit.delivery_state = None
        db.session.commit()
        self.post("nurse/returns", payload, 400)
        visit.delivery_state = "delivered"
        db.session.commit()
        key = self.post("nurse/returns", payload, 201)["id"]
        self.post(f"admin/returns/{key}/review", dict(approve=True, note="已核实"))
        self.assertEqual(db.session.get(PatientReturn, key).state, "closed")
        self.assertEqual(supply.stock, 2)

    def test_internal_loan_and_issue(self):
        path = "nurse/internal-issues"
        data = dict(drug_id=self.r.id, quantity=13, version=self.p.version, department="模拟科室",
                    recipient="模拟经办人", kind="loan")
        vid = self.order((self.p, 1, False))
        self.post(path, data, 400)
        self.step(vid, "reject", reason="模拟")
        key = self.post(path, data, 201)["id"]
        self.post(path, data, 409)
        self.assertEqual((self.p.stock, self.r.stock), (0, 7))
        close = f"{path}/{key}"
        restore = dict(action="return", quantity=10, remaining=13, checked=True)
        self.post(close, dict(restore, checked=False), 400)
        self.post(close, restore)
        self.post(close, restore, 409)
        self.assertEqual((self.g.total_units, self.p.stock, self.r.stock), (17, 0, 17))
        self.post(close, dict(action="consume", quantity=4, remaining=3), 400)
        self.post(close, dict(action="consume", quantity=3, remaining=3))
        self.post(close, dict(action="consume", quantity=3, remaining=3), 409)
        supply = self.supply()
        self.post(path, dict(data, kind="issue", drug_id=supply.id, quantity=2, version=supply.version), 201)
        rows = self.client.get("/api/" + path, headers=self.headers["nurse"]).json["data"]["rows"]
        self.assertEqual([(x["remaining"], x["consumed"]) for x in rows], [(0, 2), (0, 3)])
        self.assertEqual((supply.stock, self.g.total_units, Payment.query.count()), (1, 17, 0))

    def test_internal_loan_locks_legacy_batch(self):
        pack, _, link = self.legacy()
        self.post("nurse/internal-issues", dict(drug_id=pack.id, version=pack.version, department="院内",
                  recipient="经办", quantity=1, kind="loan"), 201)
        self.post("nurse/inventory/link", dict(link, expected_packs=1), 409)
        resp = self.client.delete(f"/api/admin/drugs/{pack.id}", headers=self.headers["admin"])
        self.assertEqual(resp.status_code, 409)

    def test_smart_alerts_by_physical_group(self):
        _, standalone, _ = self.legacy(loose=1)
        def scan(threshold=30, only=False):
            return self.post("admin/drugs/smart-inventory", dict(threshold=threshold, expiry_threshold=90,
                                                                scattered_only=only))
        alerts = scan(30, True)
        self.assertEqual([x["id"] for x in alerts["warnings"]], [self.r.id])
        self.assertNotIn(standalone.id, [x["id"] for x in alerts["warnings"]])
        self.assertEqual(len(alerts["expiry_warnings"]), 1)
        self.assertEqual(alerts["expiry_warnings"][0]["stock"], 20)
        self.order((self.r, 17, False))
        alerts = scan(4)
        self.assertEqual([x["stock"] for x in alerts["warnings"] if x["batch_no"] == "Lot"], [3])
        self.assertEqual(alerts["expiry_warnings"][0]["stock"], 20)
