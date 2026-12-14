import unittest

from backend.app import create_app, db
from backend.app.models import Drug, DrugStockGroup, Patient, User, Visit


class TestConfig:
    TESTING = True
    SECRET_KEY = "test"
    JWT_SECRET_KEY = "test-jwt-secret-key-at-least-32-bytes"
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_TRACK_MODIFICATIONS = False


class PrescriptionValidationAndVerifyTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.client = self.app.test_client()

        self.doctor = User(username="doctor", real_name="张医生", role="doctor")
        self.doctor.set_password("123456")
        self.nurse = User(username="nurse", real_name="李护士", role="nurse")
        self.nurse.set_password("123456")
        db.session.add(self.doctor)
        db.session.add(self.nurse)

        self.patient = Patient(student_id="2024001", name="张三", gender="男", phone="13800000000")
        db.session.add(self.patient)

        self.drug = Drug(
            name="药品A",
            type=1,
            specification="20 mg×100粒/瓶",
            unit="瓶",
            price=10.0,
            purchase_price=8.0,
            stock=10,
            status=1,
        )
        db.session.add(self.drug)
        db.session.commit()

        d_login = self.client.post("/api/auth/login", json={"username": "doctor", "password": "123456"})
        self.assertEqual(d_login.status_code, 200)
        self.doctor_headers = {"Authorization": f"Bearer {d_login.get_json()['access_token']}"}

        n_login = self.client.post("/api/auth/login", json={"username": "nurse", "password": "123456"})
        self.assertEqual(n_login.status_code, 200)
        self.nurse_headers = {"Authorization": f"Bearer {n_login.get_json()['access_token']}"}

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def test_create_visit_requires_diagnosis(self):
        payload = {
            "patient_id": self.patient.id,
            "consultation_fee": 0,
            "items": [
                {
                    "drug_id": self.drug.id,
                    "quantity": 1,
                    "usage": "口服",
                    "dosage": "1粒",
                    "frequency": "每日1次",
                    "timing": "餐后",
                    "days": 1,
                }
            ],
        }
        resp = self.client.post("/api/doctor/visits", json=payload, headers=self.doctor_headers)
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data.get("field"), "diagnosis")

    def test_create_visit_accumulates_stock_group_usage(self):
        group_code = "group-stock-test"
        pack_drug = Drug(
            name="药品A整装",
            type=1,
            specification="10片/盒",
            unit="盒",
            price=10.0,
            purchase_price=8.0,
            stock=0,
            status=1,
            stock_group_code=group_code,
            unit_amount=10,
            base_name="药品A",
            variant_type="pack",
        )
        retail_drug = Drug(
            name="药品A散装",
            type=1,
            specification="1片",
            unit="片",
            price=1.0,
            purchase_price=0.8,
            stock=0,
            status=1,
            stock_group_code=group_code,
            unit_amount=1,
            base_name="药品A",
            variant_type="retail",
        )
        db.session.add_all([pack_drug, retail_drug])
        db.session.flush()
        db.session.add(DrugStockGroup(
            group_code=group_code,
            batch_no="B1",
            base_name="药品A",
            unit_name="片",
            total_units=10,
            pack_amount=10,
            retail_amount=1,
            pack_drug_id=pack_drug.id,
            retail_drug_id=retail_drug.id,
            created_by=self.doctor.id,
        ))
        db.session.commit()

        payload = {
            "patient_id": self.patient.id,
            "diagnosis": "感冒",
            "items": [
                {"drug_id": retail_drug.id, "quantity": 6, "usage": "口服", "dosage": "1片", "days": 1},
                {"drug_id": retail_drug.id, "quantity": 6, "usage": "口服", "dosage": "1片", "days": 1},
            ],
        }
        response = self.client.post("/api/doctor/visits", json=payload, headers=self.doctor_headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Insufficient stock", response.get_json()["msg"])

    def test_create_visit_accumulates_ordinary_stock_usage(self):
        response = self.client.post(
            "/api/doctor/visits",
            headers=self.doctor_headers,
            json={
                "patient_id": self.patient.id,
                "diagnosis": "感冒",
                "items": [
                    {"drug_id": self.drug.id, "quantity": 6, "usage": "口服"},
                    {"drug_id": self.drug.id, "quantity": 6, "usage": "口服"},
                ],
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Insufficient stock", response.get_json()["msg"])
        self.assertEqual(Visit.query.count(), 0)
        self.assertEqual(self.drug.stock, 10)

    def test_create_visit_rejects_fractional_and_boolean_quantities(self):
        for quantity in (1.5, True, False):
            with self.subTest(quantity=quantity):
                response = self.client.post(
                    "/api/doctor/visits", headers=self.doctor_headers,
                    json={"patient_id": self.patient.id, "diagnosis": "感冒", "items": [
                        {"drug_id": self.drug.id, "quantity": quantity, "usage": "口服"},
                    ]},
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["field"], "quantity")
                self.assertEqual(Visit.query.count(), 0)

    def _submit_item(self, **fields):
        return self.client.post("/api/doctor/visits", headers=self.doctor_headers, json={
            "patient_id": self.patient.id, "diagnosis": "测试",
            "items": [{"drug_id": self.drug.id, "quantity": 1, "usage": "测试", **fields}],
        })

    def test_prescription_days_must_be_whole(self):
        for days in (1.5, True):
            with self.subTest(days=days):
                response = self._submit_item(days=days)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["field"], "days")
        self.assertEqual(Visit.query.count(), 0)
        self.assertEqual(self._submit_item(days="2").status_code, 201)

    def test_prescription_infusion_requires_positive_finite_value(self):
        fields = {"is_intravenous": True, "infusion_method": "静滴", "infusion_dosage_unit": "ml"}
        for value in (0, -1, True, "Infinity", "NaN"):
            with self.subTest(value=value):
                response = self._submit_item(infusion_dosage_value=value, **fields)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["field"], "infusion_dosage")
        self.assertEqual(Visit.query.count(), 0)
        self.assertEqual(self._submit_item(infusion_dosage_value=1.5, **fields).status_code, 201)

    def test_create_visit_requires_items(self):
        payload = {
            "patient_id": self.patient.id,
            "diagnosis": "感冒",
            "items": [],
        }
        resp = self.client.post("/api/doctor/visits", json=payload, headers=self.doctor_headers)
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data.get("field"), "items")

    def test_create_visit_requires_at_least_one_usage_field(self):
        payload = {
            "patient_id": self.patient.id,
            "diagnosis": "感冒",
            "items": [
                {
                    "drug_id": self.drug.id,
                    "quantity": 1,
                    "usage": "",
                    "dosage": "",
                    "frequency": "",
                    "timing": "",
                    "days": 1,
                }
            ],
        }
        resp = self.client.post("/api/doctor/visits", json=payload, headers=self.doctor_headers)
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertEqual(data.get("field"), "prescription")
        self.assertEqual(data.get("item_index"), 0)

    def test_nurse_verify_checks_stock(self):
        payload = {
            "patient_id": self.patient.id,
            "diagnosis": "感冒",
            "items": [
                {
                    "drug_id": self.drug.id,
                    "quantity": 1,
                    "usage": "口服",
                    "dosage": "1粒",
                    "frequency": "每日1次",
                    "timing": "餐后",
                    "days": 1,
                }
            ],
        }
        resp = self.client.post("/api/doctor/visits", json=payload, headers=self.doctor_headers)
        self.assertEqual(resp.status_code, 201)
        visit_id = resp.get_json()["data"]["visit_id"]

        self.drug.stock = 0
        db.session.commit()

        vresp = self.client.post(f"/api/nurse/visits/{visit_id}/verify", json={}, headers=self.nurse_headers)
        self.assertEqual(vresp.status_code, 400)

    def test_nurse_verify_checks_stock_when_drug_type_is_null(self):
        null_type_drug = Drug(
            name="药品NullType",
            type=None,
            specification="10 mg×10粒/盒",
            unit="盒",
            price=5.0,
            purchase_price=4.0,
            stock=10,
            status=1,
        )
        db.session.add(null_type_drug)
        db.session.commit()

        payload = {
            "patient_id": self.patient.id,
            "diagnosis": "感冒",
            "items": [
                {
                    "drug_id": null_type_drug.id,
                    "quantity": 1,
                    "usage": "口服",
                    "dosage": "1粒",
                    "frequency": "每日1次",
                    "timing": "餐后",
                    "days": 1,
                }
            ],
        }
        resp = self.client.post("/api/doctor/visits", json=payload, headers=self.doctor_headers)
        self.assertEqual(resp.status_code, 201)
        visit_id = resp.get_json()["data"]["visit_id"]

        null_type_drug.stock = 0
        db.session.commit()

        vresp = self.client.post(f"/api/nurse/visits/{visit_id}/verify", json={}, headers=self.nurse_headers)
        self.assertEqual(vresp.status_code, 400)

    def test_create_visit_success(self):
        payload = {
            "patient_id": self.patient.id,
            "diagnosis": "感冒",
            "consultation_fee": 0,
            "items": [
                {
                    "drug_id": self.drug.id,
                    "quantity": 1,
                    "usage": "口服",
                    "dosage": "1粒",
                    "frequency": "每日1次",
                    "timing": "餐后",
                    "days": 1,
                }
            ],
        }
        resp = self.client.post("/api/doctor/visits", json=payload, headers=self.doctor_headers)
        self.assertEqual(resp.status_code, 201)
        vid = resp.get_json()["data"]["visit_id"]
        v = db.session.get(Visit, vid)
        self.assertIsNotNone(v)

    def test_create_visit_rejects_negative_consultation_fee(self):
        payload = {
            "patient_id": self.patient.id,
            "diagnosis": "感冒",
            "consultation_fee": -1,
            "items": [{
                "drug_id": self.drug.id,
                "quantity": 1,
                "usage": "口服",
                "days": 1,
            }],
        }
        response = self.client.post(
            "/api/doctor/visits",
            json=payload,
            headers=self.doctor_headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json().get("field"), "consultation_fee")


if __name__ == "__main__":
    unittest.main()

