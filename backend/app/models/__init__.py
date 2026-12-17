from datetime import datetime, timezone
from sqlalchemy.dialects.mysql import LONGTEXT
from werkzeug.security import generate_password_hash, check_password_hash
from backend.app import db


def utcnow():
    """Return naive UTC for compatibility with existing database columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

VISIT_STATUS_PENDING = "pending"
VISIT_STATUS_NURSE_VERIFIED = "nurse_verified"
VISIT_STATUS_COMPLETED = "completed"
VISIT_STATUS_REJECTED = "rejected"
VISIT_STATUS_REVOKED = "revoked"
VISIT_STATUS_PAUSED = "paused"  # 仅前端 UI 使用，不进入 Visit 状态机

INVENTORY_OPERATION_INBOUND = "inbound"
INVENTORY_OPERATION_ADJUSTMENT = "adjustment"
INVENTORY_OPERATION_MERGE = "merge"
INVENTORY_OPERATION_DISPENSE = "dispense"
INVENTORY_OPERATION_REVERSAL = "reversal"

VISIT_ALLOWED_STATUS_TRANSITIONS = {
    VISIT_STATUS_PENDING: {VISIT_STATUS_NURSE_VERIFIED, VISIT_STATUS_REJECTED},
    VISIT_STATUS_NURSE_VERIFIED: {VISIT_STATUS_COMPLETED, VISIT_STATUS_REJECTED},
    VISIT_STATUS_COMPLETED: {VISIT_STATUS_REVOKED},
    VISIT_STATUS_REJECTED: set(),
    VISIT_STATUS_REVOKED: set(),
}

def get_allowed_visit_status_transitions(from_status):
    return tuple(sorted(VISIT_ALLOWED_STATUS_TRANSITIONS.get(from_status, set())))

def is_visit_status_transition_allowed(from_status, to_status):
    if from_status == to_status:
        return True
    return to_status in VISIT_ALLOWED_STATUS_TRANSITIONS.get(from_status, set())

class User(db.Model):
    can_confirm_refunds = db.Column(db.Boolean, nullable=False, server_default="0", default=False)
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), index=True, unique=True)
    password_hash = db.Column(db.String(256))
    real_name = db.Column(db.String(64))
    role = db.Column(db.String(20))
    token_version = db.Column(db.Integer, default=0, nullable=True)
    is_active = db.Column(
        db.Boolean,
        default=True,
        server_default="1",
        nullable=False,
        index=True,
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
        self.token_version = int(self.token_version or 0) + 1

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    visits = db.relationship('Visit', backref='doctor', foreign_keys='Visit.doctor_id', lazy='dynamic')
    payments = db.relationship('Payment', backref='nurse', foreign_keys='Payment.nurse_id', lazy='dynamic')
    text_templates = db.relationship('TextTemplate', backref='doctor', foreign_keys='TextTemplate.doctor_id', lazy='dynamic')

    def __repr__(self):
        return f'<User {self.username}>'

class Patient(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.String(20), index=True, unique=True, nullable=True)
    name = db.Column(db.String(64), index=True)
    gender = db.Column(db.String(10))
    class_name = db.Column(db.String(100), nullable=True)
    phone = db.Column(db.String(20), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    grade = db.Column(db.String(50), nullable=True)
    college = db.Column(db.String(100), nullable=True)
    major = db.Column(db.String(100), nullable=True)
    # Bounded strings keep these indexes portable to MySQL (TEXT indexes need prefixes).
    name_pinyin = db.Column(db.String(255), index=True, nullable=True)
    name_initials = db.Column(db.String(255), index=True, nullable=True)
    is_temporary = db.Column(db.Boolean, default=False, index=True)
    age = db.Column(db.Integer, nullable=True)
    id_card = db.Column(db.String(20), nullable=True, index=True)
    counselor_name = db.Column(db.String(64), nullable=True)
    patient_type = db.Column(db.String(20), default='student', index=True)
    department = db.Column(db.String(100), nullable=True)
    shop_name = db.Column(db.String(100), nullable=True)

    visits = db.relationship('Visit', backref='patient', lazy='dynamic')

    def __repr__(self):
        return f'<Patient {self.name}>'

class Drug(db.Model):
    supplier_hold = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    billable = db.Column(db.Boolean, nullable=False, default=True, server_default="1")
    version = db.Column(db.Integer, nullable=False, server_default="1", default=1)
    __mapper_args__ = {"version_id_col": version}
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(128), index=True)
    type = db.Column(db.Integer, default=1)
    specification = db.Column(db.String(50))
    unit = db.Column(db.String(10))
    price = db.Column(db.Double)
    stock = db.Column(db.Integer, default=0)
    status = db.Column(db.Integer, default=1)
    batch_no = db.Column(db.String(50), nullable=True)
    inbound_at = db.Column(db.DateTime, nullable=True)
    
    # 新增字段以支持整散装和进货价
    purchase_price = db.Column(db.Double, default=0.0)
    has_scattered = db.Column(db.Boolean, default=False)
    scattered_price = db.Column(db.Double, nullable=True)
    conversion_rate = db.Column(db.Integer, nullable=True)
    variant_type = db.Column(db.String(20), nullable=True)
    stock_group_code = db.Column(db.String(36), index=True, nullable=True)
    unit_amount = db.Column(db.Integer, nullable=True)
    base_name = db.Column(db.String(128), nullable=True)
    storage_location = db.Column(db.String(50), nullable=True)
    expiry_date = db.Column(db.Date, nullable=True)  # 有效期

    def __repr__(self):
        return f'<Drug/Item {self.name}>'

class DrugStockGroup(db.Model):
    manufacturer = db.Column(db.String(128))
    dosage_form = db.Column(db.String(50))
    id = db.Column(db.Integer, primary_key=True)
    group_code = db.Column(db.String(36), unique=True, index=True, nullable=False)
    batch_no = db.Column(db.String(50), index=True, nullable=False)
    base_name = db.Column(db.String(128), index=True, nullable=False)
    unit_name = db.Column(db.String(20), nullable=False)
    total_units = db.Column(db.Integer, nullable=False)
    pack_amount = db.Column(db.Integer, nullable=False)
    retail_amount = db.Column(db.Integer, nullable=True)
    pack_drug_id = db.Column(db.Integer, db.ForeignKey('drug.id'), nullable=False)
    retail_drug_id = db.Column(db.Integer, db.ForeignKey('drug.id'), nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow)

    pack_drug = db.relationship('Drug', foreign_keys=[pack_drug_id])
    retail_drug = db.relationship('Drug', foreign_keys=[retail_drug_id])
    creator = db.relationship('User', foreign_keys=[created_by])

class Visit(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    patient_id = db.Column(db.Integer, db.ForeignKey('patient.id'))
    doctor_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    timestamp = db.Column(db.DateTime, index=True, default=utcnow)

    chief_complaint = db.Column(db.Text)
    present_illness = db.Column(db.Text)
    past_history = db.Column(db.Text)
    physical_exam = db.Column(db.Text)
    diagnosis = db.Column(db.Text)
    doctor_advice = db.Column(db.Text)
    special_note = db.Column(db.Text)

    consultation_fee = db.Column(db.Double, default=0.0)
    total_amount = db.Column(db.Double, default=0.0)
    status = db.Column(db.String(20), default='pending')
    verified_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    hold_until = db.Column(db.DateTime)
    delivery_state = db.Column(db.String(16))
    delivered_at = db.Column(db.DateTime)
    delivered_by = db.Column(db.Integer, db.ForeignKey('user.id'))
    verified_at = db.Column(db.DateTime, nullable=True)
    rejected_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    rejected_at = db.Column(db.DateTime, nullable=True)
    reject_reason = db.Column(db.Text, nullable=True)
    revoked_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    revoke_reason = db.Column(db.Text, nullable=True)

    items = db.relationship('PrescriptionItem', backref='visit', lazy='dynamic')
    payment = db.relationship('Payment', backref='visit', uselist=False)
    verifier = db.relationship('User', foreign_keys=[verified_by])
    rejector = db.relationship('User', foreign_keys=[rejected_by])
    revoker = db.relationship('User', foreign_keys=[revoked_by])

    def __repr__(self):
        return f'<Visit {self.id}>'

class PrescriptionItem(db.Model):
    split_line = db.Column(db.Integer)
    id = db.Column(db.Integer, primary_key=True)
    visit_id = db.Column(db.Integer, db.ForeignKey('visit.id'))
    drug_id = db.Column(db.Integer, db.ForeignKey('drug.id'))

    usage = db.Column(db.String(100))
    dosage = db.Column(db.String(50))
    frequency = db.Column(db.String(50))
    timing = db.Column(db.String(50))
    days = db.Column(db.Integer, default=1)

    quantity = db.Column(db.Integer)
    price_at_visit = db.Column(db.Double)
    amount = db.Column(db.Double)
    original_price = db.Column(db.Double, nullable=True)
    original_amount = db.Column(db.Double, nullable=True)
    new_price = db.Column(db.Double, nullable=True)
    new_amount = db.Column(db.Double, nullable=True)
    modified_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    modified_at = db.Column(db.DateTime, nullable=True)
    modify_reason = db.Column(db.Text, nullable=True)
    
    # 新增字段以支持整散装和成本计算
    is_scattered = db.Column(db.Boolean, default=False)
    purchase_cost = db.Column(db.Double, default=0.0)

    # 静脉给药配伍支持
    is_intravenous = db.Column(db.Boolean, default=False)
    infusion_group = db.Column(db.Integer, nullable=True)
    infusion_dosage_value = db.Column(db.Double, nullable=True)
    infusion_dosage_unit = db.Column(db.String(10), nullable=True)
    infusion_method = db.Column(db.String(50), nullable=True)

    drug = db.relationship('Drug')
    modifier = db.relationship('User', foreign_keys=[modified_by])

class DiagnosisDict(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), index=True)
    name = db.Column(db.String(200), index=True)
    pinyin = db.Column(db.String(255), index=True)

    def __repr__(self):
        return f'<DiagnosisDict {self.code} - {self.name}>'

class TextTemplate(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    doctor_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True, nullable=False)
    category = db.Column(db.String(50), index=True, nullable=False)
    title = db.Column(db.String(200), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)

    def __repr__(self):
        return f'<TextTemplate {self.id}>'

class PatientReturn(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    visit_id = db.Column(db.Integer, db.ForeignKey("visit.id"), nullable=False)
    registered_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    registered_at = db.Column(db.DateTime, nullable=False)
    reason = db.Column(db.String(200), nullable=False)
    items = db.Column(db.Text, nullable=False)
    amount_cents = db.Column(db.BigInteger, nullable=False)
    state = db.Column(db.String(16), nullable=False)
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    reviewed_at = db.Column(db.DateTime)
    review_note = db.Column(db.String(200))
    refunded_by = db.Column(db.Integer, db.ForeignKey("user.id"))
    refunded_at = db.Column(db.DateTime)
    reference = db.Column(db.String(96), unique=True)
    visit = db.relationship("Visit")


class Payment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    visit_id = db.Column(db.Integer, db.ForeignKey('visit.id'), unique=True)
    nurse_id = db.Column(db.Integer, db.ForeignKey('user.id'))

    amount = db.Column(db.Double)
    payment_date = db.Column(db.DateTime, default=utcnow)
    payment_method = db.Column(db.String(50))
    status = db.Column(db.String(20), nullable=True, default="completed", server_default=db.text("'completed'"))
    receipt_printed = db.Column(db.Boolean, default=False)
    is_employee_discount = db.Column(db.Boolean, default=False)  # 是否职工优惠
    original_amount = db.Column(db.Double, nullable=True)  # 原始应收金额（优惠前）
    receipt_snapshot = db.Column(db.Text, nullable=True)  # 小票数据快照（JSON）
    actual_consultation_fee = db.Column(db.Double, nullable=True)  # 实收诊查费（职工优惠拆分）
    actual_drug_amount = db.Column(db.Double, nullable=True)  # 实收物资及诊疗项目金额（兼容旧字段名）

    def __repr__(self):
        return f'<Payment {self.id}>'

class InternalIssue(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    drug_id = db.Column(db.Integer, db.ForeignKey("drug.id"), nullable=False)
    nurse_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)
    department = db.Column(db.String(80), nullable=False)
    recipient = db.Column(db.String(80), nullable=False)
    kind = db.Column(db.String(12), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    returned = db.Column(db.Integer, nullable=False)
    consumed = db.Column(db.Integer, nullable=False)
    unit_cost = db.Column(db.Double, nullable=False)
    drug = db.relationship("Drug")

    @property
    def remaining(self):
        return self.quantity - self.returned - self.consumed


class InventoryRecord(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    drug_id = db.Column(db.Integer, db.ForeignKey('drug.id'))
    nurse_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    visit_id = db.Column(db.Integer, db.ForeignKey('visit.id'), index=True, nullable=True)
    
    request_id = db.Column(db.String(64), index=True, unique=True)
    request_hash = db.Column(db.String(64))
    base_delta = db.Column(db.Integer)
    sealed_delta = db.Column(db.Integer)
    old_stock = db.Column(db.Integer)
    new_stock = db.Column(db.Integer)
    operation_type = db.Column(db.String(20), index=True, nullable=True)
    remark = db.Column(db.String(200))
    timestamp = db.Column(db.DateTime, default=utcnow)

    drug = db.relationship('Drug')
    nurse = db.relationship('User')
    visit = db.relationship('Visit')

    def __repr__(self):
        return f'<InventoryRecord {self.id}>'

class DailyStockSnapshot(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    drug_id = db.Column(db.Integer, db.ForeignKey('drug.id'), index=True)
    date = db.Column(db.Date, index=True)
    base_units = db.Column(db.Integer)
    stock = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=utcnow)

    drug = db.relationship('Drug')
    __table_args__ = (db.UniqueConstraint('drug_id', 'date'),)

class ParkedVisit(db.Model):
    """医生挂单草稿表：保存未提交的就诊与处方草稿，支持高峰期暂停与恢复。"""
    __tablename__ = 'parked_visit'
    __table_args__ = (
        db.UniqueConstraint('patient_id', 'doctor_id', name='uq_parked_visit_patient_doctor'),
    )

    id = db.Column(db.Integer, primary_key=True)
    patient_id = db.Column(db.Integer, db.ForeignKey('patient.id'), nullable=False, index=True)
    doctor_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)

    chief_complaint = db.Column(db.Text)
    present_illness = db.Column(db.Text)
    past_history = db.Column(db.Text)
    physical_exam = db.Column(db.Text)
    diagnosis = db.Column(db.Text)
    doctor_advice = db.Column(db.Text)
    special_note = db.Column(db.Text)
    consultation_fee = db.Column(db.Double, default=0.0)

    # 处方明细草稿，前端 prescriptionItems 数组的 JSON 序列化
    items_json = db.Column(db.Text)
    quick_mode = db.Column(db.Boolean, default=False)

    created_at = db.Column(db.DateTime, default=utcnow)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)

    patient = db.relationship('Patient')
    doctor = db.relationship('User')

    def __repr__(self):
        return f'<ParkedVisit {self.id} patient={self.patient_id} doctor={self.doctor_id}>'


class AuditProof(db.Model):
    # No FK: retain the proof if a privileged client removes a log.
    id = db.Column(db.Integer, primary_key=True)
    log_id = db.Column(db.Integer, nullable=False, unique=True)
    recorded_at = db.Column(db.DateTime, nullable=False, index=True)
    digest = db.Column(db.String(64), nullable=False)


class StockDailyReport(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.Date, nullable=False, unique=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    payload = db.Column(db.Text().with_variant(LONGTEXT(), "mysql"), nullable=False)
    digest = db.Column(db.String(64), nullable=False)


class OperationLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), index=True)
    action_type = db.Column(db.String(50), index=True)
    target_type = db.Column(db.String(50))
    target_id = db.Column(db.Integer)
    summary = db.Column(db.String(200))
    details = db.Column(db.Text)
    timestamp = db.Column(db.DateTime, default=utcnow)

    user = db.relationship('User')

    def __repr__(self):
        return f'<OperationLog {self.id} {self.action_type}>'
