import io
import json
import os
import tempfile
import unittest

import pandas as pd
from datetime import timedelta

from backend.app import create_app, db
from backend.app.models import Drug, InventoryRecord, OperationLog, ParkedVisit, Patient, User, utcnow
from backend.app.utils.pagination import MAX_PAGE_SIZE


class AdminSafetyWorkflowsTestCase(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = os.path.join(self.temp_dir.name, "app.db")

        class TestConfig:
            TESTING = True
            SECRET_KEY = "test-secret-key-that-is-long-enough"
            JWT_SECRET_KEY = "test-jwt-key-that-is-long-enough"
            SQLALCHEMY_DATABASE_URI = "sqlite:///" + db_path
            SQLALCHEMY_TRACK_MODIFICATIONS = False
            CORS_ORIGINS = []

        self.app = create_app(TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.client = self.app.test_client()

        admin = User(username="admin-test", real_name="管理员", role="admin")
        admin.set_password("123456")
        db.session.add(admin)
        db.session.commit()
        self.admin = admin
        login = self.client.post(
            "/api/auth/login",
            json={"username": "admin-test", "password": "123456"},
        )
        self.headers = {"Authorization": f"Bearer {login.get_json()['access_token']}"}

    def test_edit_form_keeps_existing_expired_date(self):
        expired = utcnow().date() - timedelta(days=10)
        drug = Drug(name="历史药品", type=1, stock=5, price=10, expiry_date=expired)
        db.session.add(drug)
        db.session.commit()
        url = f"/api/admin/drugs/{drug.id}"
        payload = {"name": drug.name, "type": 1, "stock": 5, "price": 10,
                   "expiry_date": expired.isoformat(), "storage_location": "A2"}
        self.assertEqual(self.client.put(url, headers=self.headers, json=payload).status_code, 200)
        db.session.refresh(drug)
        self.assertEqual((drug.storage_location, drug.expiry_date), ("A2", expired))
        payload["expiry_date"] = (expired + timedelta(days=1)).isoformat()
        self.assertEqual(self.client.put(url, headers=self.headers, json=payload).status_code, 400)
        self.assertEqual(self.client.put(url, headers=self.headers, json={"stock": -1}).status_code, 400)

    def test_edit_form_keeps_service_stock_marker(self):
        service = Drug(name="诊疗项目", type=2, stock=-1, price=10, variant_type="service")
        db.session.add(service)
        db.session.commit()
        response = self.client.put(
            f"/api/admin/drugs/{service.id}", headers=self.headers,
            json={"name": service.name, "type": 2, "stock": -1, "price": 12},
        )
        self.assertEqual(response.status_code, 200)
        db.session.refresh(service)
        self.assertEqual((service.price, service.stock), (12, -1))
        self.assertEqual(InventoryRecord.query.count(), 0)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.ctx.pop()
        self.temp_dir.cleanup()

    def test_excel_import_merges_existing_batch(self):
        workbook = io.BytesIO()
        pd.DataFrame([{
            "序号": 1,
            "药  名": "导入药品",
            "规格": "10片/盒",
            "单位": "盒",
            "散装价": None,
            "购进价": 4.0,
            "盒装价": 8.0,
            "库存": 5,
            "批号": "XLS-B1",
        }]).to_excel(workbook, index=False)
        workbook_bytes = workbook.getvalue()

        response = self.client.post(
            "/api/admin/drugs/import_xls",
            headers=self.headers,
            data={"file": (io.BytesIO(workbook_bytes), "drugs.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            "/api/admin/drugs/import_xls",
            headers=self.headers,
            data={"file": (io.BytesIO(workbook_bytes), "drugs.xlsx")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)

        drugs = Drug.query.filter_by(name="导入药品", specification="10片/盒", batch_no="XLS-B1").all()
        self.assertEqual(len(drugs), 1)
        self.assertEqual(drugs[0].stock, 10)

    def test_patient_id_card_update_validates_format_and_duplicates(self):
        first = Patient(name="患者一", id_card="11010519491231002X")
        second = Patient(name="患者二")
        db.session.add_all([first, second])
        db.session.commit()

        duplicate = self.client.put(
            f"/api/admin/patients/{second.id}",
            headers=self.headers,
            json={"id_card": first.id_card},
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertIsNone(db.session.get(Patient, second.id).id_card)

        invalid = self.client.put(
            f"/api/admin/patients/{second.id}",
            headers=self.headers,
            json={"id_card": "123"},
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIsNone(db.session.get(Patient, second.id).id_card)

    def test_smart_inventory_requires_confirmation_and_preserves_batches(self):
        duplicate_a = Drug(
            name="药品A", type=1, specification="10片/盒", unit="盒",
            price=10, purchase_price=5, stock=2, status=1, batch_no="B1",
        )
        duplicate_b = Drug(
            name="药品A", type=1, specification="10片/盒", unit="盒",
            price=10, purchase_price=5, stock=3, status=1, batch_no="B1",
        )
        other_batch = Drug(
            name="药品A", type=1, specification="10片/盒", unit="盒",
            price=10, purchase_price=5, stock=7, status=1, batch_no="B2",
        )
        db.session.add_all([duplicate_a, duplicate_b, other_batch])
        db.session.flush()
        db.session.add_all([
            InventoryRecord(drug_id=duplicate_a.id, nurse_id=self.admin.id, old_stock=0, new_stock=2, remark="入库"),
            InventoryRecord(drug_id=duplicate_b.id, nurse_id=self.admin.id, old_stock=0, new_stock=3, remark="入库"),
        ])
        db.session.commit()

        scan = self.client.post(
            "/api/admin/drugs/smart-inventory",
            headers=self.headers,
            json={"threshold": 30},
        )
        self.assertEqual(scan.status_code, 200)
        scan_data = scan.get_json()["data"]
        self.assertTrue(scan_data["merge_confirmation_required"])
        self.assertEqual(len(scan_data["merge_candidates"]), 1)
        self.assertEqual(Drug.query.count(), 3)

        merge = self.client.post(
            "/api/admin/drugs/smart-inventory",
            headers=self.headers,
            json={
                "threshold": 30,
                "confirm_merge": True,
                "merge_candidate_ids": [
                    candidate["record_ids"] for candidate in scan_data["merge_candidates"]
                ],
            },
        )
        self.assertEqual(merge.status_code, 200)
        self.assertEqual(Drug.query.count(), 2)
        merged = Drug.query.filter_by(batch_no="B1").one()
        self.assertEqual(merged.stock, 5)
        self.assertEqual(Drug.query.filter_by(batch_no="B2").one().stock, 7)
        self.assertIsNotNone(OperationLog.query.filter_by(action_type="smart_inventory_merge").first())
        merge_record = InventoryRecord.query.filter_by(
            drug_id=merged.id,
            remark="智能盘库确认合并重复记录",
        ).one()
        self.assertEqual(merge_record.old_stock, merge_record.new_stock)
        total_delta = sum(
            record.new_stock - record.old_stock
            for record in InventoryRecord.query.filter_by(drug_id=merged.id).all()
        )
        self.assertEqual(total_delta, merged.stock)

    def test_sqlite_backup_get_downloads_database_file(self):
        response = self.client.get("/api/admin/backup", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "application/vnd.sqlite3")
        self.assertGreater(len(response.data), 0)
        backup_dir = os.path.join(self.temp_dir.name, "backups")
        self.assertEqual(len(os.listdir(backup_dir)), 1)
        response.close()
        self.assertEqual(len(os.listdir(backup_dir)), 0)

    def test_smart_inventory_rejects_stale_confirmation(self):
        drugs = [
            Drug(
                name="候选变化药品", type=1, specification="1盒", unit="盒",
                price=10, purchase_price=5, stock=1, status=1, batch_no="STALE",
            )
            for _ in range(2)
        ]
        db.session.add_all(drugs)
        db.session.commit()
        scan = self.client.post(
            "/api/admin/drugs/smart-inventory",
            headers=self.headers,
            json={"threshold": 30},
        ).get_json()["data"]
        preview_ids = scan["merge_candidates"][0]["record_ids"]

        db.session.add(Drug(
            name="候选变化药品", type=1, specification="1盒", unit="盒",
            price=10, purchase_price=5, stock=1, status=1, batch_no="STALE",
        ))
        db.session.commit()
        response = self.client.post(
            "/api/admin/drugs/smart-inventory",
            headers=self.headers,
            json={
                "threshold": 30,
                "confirm_merge": True,
                "merge_candidate_ids": [preview_ids],
            },
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Drug.query.filter_by(batch_no="STALE").count(), 3)

    def test_admin_user_password_policy(self):
        weak = self.client.post(
            "/api/admin/users",
            headers=self.headers,
            json={
                "username": "weak-user",
                "real_name": "弱密码用户",
                "role": "finance",
                "password": "123456",
            },
        )
        self.assertEqual(weak.status_code, 400)

        strong = self.client.post(
            "/api/admin/users",
            headers=self.headers,
            json={
                "username": "strong-user",
                "real_name": "强密码用户",
                "role": "finance",
                "password": "strong-password-123",
            },
        )
        self.assertEqual(strong.status_code, 201)

    def test_admin_patient_list_caps_page_size(self):
        response = self.client.get(
            "/api/admin/patients?page=0&size=1000000",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        meta = response.get_json()["meta"]
        self.assertEqual(meta["page"], 1)
        self.assertEqual(meta["per_page"], MAX_PAGE_SIZE)

    def test_patient_deletion_writes_audit_log_without_full_id_card(self):
        patient = Patient(
            name="待删除人员",
            student_id="DEL-001",
            id_card="11010519491231002X",
            patient_type="student",
        )
        db.session.add(patient)
        db.session.commit()

        response = self.client.delete(
            f"/api/admin/patients/{patient.id}",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(db.session.get(Patient, patient.id))

        log = OperationLog.query.filter_by(action_type="delete_patient").one()
        details = json.loads(log.details)
        self.assertEqual(details["id_card_suffix"], "002X")
        self.assertNotIn("id_card", details)

    def test_patient_with_parked_visit_cannot_be_deleted(self):
        patient = Patient(name="挂单人员", student_id="DEL-002", patient_type="student")
        db.session.add(patient)
        db.session.flush()
        db.session.add(ParkedVisit(
            patient_id=patient.id,
            doctor_id=self.admin.id,
            expires_at=utcnow() + timedelta(hours=1),
        ))
        db.session.commit()

        response = self.client.delete(
            f"/api/admin/patients/{patient.id}",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIsNotNone(db.session.get(Patient, patient.id))
        self.assertIsNone(OperationLog.query.filter_by(action_type="delete_patient").first())

    def test_update_drug_stock_change_writes_inventory_record(self):
        drug = Drug(
            name="库存编辑药品",
            type=1,
            specification="1盒",
            unit="盒",
            price=10,
            purchase_price=5,
            stock=5,
            status=1,
        )
        db.session.add(drug)
        db.session.commit()

        response = self.client.put(
            f"/api/admin/drugs/{drug.id}",
            headers=self.headers,
            json={"stock": 8, "version": drug.version},
        )
        self.assertEqual(response.status_code, 200)

        db.session.expire_all()
        self.assertEqual(db.session.get(Drug, drug.id).stock, 8)
        record = InventoryRecord.query.filter_by(
            drug_id=drug.id,
            remark="管理员编辑库存",
        ).one()
        self.assertEqual(record.old_stock, 5)
        self.assertEqual(record.new_stock, 8)

    def test_update_drug_stock_change_handles_legacy_null_fields(self):
        drug = Drug(
            name="老数据药品",
            type=None,
            specification="1盒",
            unit="盒",
            price=10,
            purchase_price=5,
            stock=None,
            status=1,
        )
        db.session.add(drug)
        db.session.commit()

        response = self.client.put(
            f"/api/admin/drugs/{drug.id}",
            headers=self.headers,
            json={"stock": 3, "version": drug.version},
        )
        self.assertEqual(response.status_code, 200)

        db.session.expire_all()
        self.assertEqual(db.session.get(Drug, drug.id).stock, 3)
        record = InventoryRecord.query.filter_by(
            drug_id=drug.id,
            remark="管理员编辑库存",
        ).one()
        self.assertEqual(record.old_stock, 0)
        self.assertEqual(record.new_stock, 3)

    def test_drug_deletion_writes_audit_log(self):
        drug = Drug(
            name="待删除药品",
            type=1,
            specification="1盒",
            unit="盒",
            price=10,
            purchase_price=5,
            stock=1,
            status=0,
        )
        db.session.add(drug)
        db.session.commit()

        response = self.client.delete(
            f"/api/admin/drugs/{drug.id}",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(db.session.get(Drug, drug.id))

        log = OperationLog.query.filter_by(action_type="delete_drug").one()
        details = json.loads(log.details)
        self.assertEqual(details["name"], "待删除药品")
        self.assertEqual(details["stock"], 1)


if __name__ == "__main__":
    unittest.main()
