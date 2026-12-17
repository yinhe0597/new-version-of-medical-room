from flask import request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity
from backend.app import db
from backend.app.services.stock_lock import serialized_stock_mutation
from backend.app.services.dispensing import available, batch_plan, check_stock, sale_candidates
from backend.app.api import bp
from backend.app.models import User, Patient, Visit, Drug, DrugStockGroup, PrescriptionItem, DiagnosisDict, TextTemplate, OperationLog, Payment, ParkedVisit, VISIT_STATUS_PENDING, utcnow
import json
from backend.app.utils.decorators import role_required
from backend.app.utils.money import parse_nonnegative_money
from backend.app.utils.pagination import parse_pagination
from backend.app.services.time_utils import format_local_datetime, local_now, parse_local_datetime
from datetime import datetime, timedelta
import math
import time
import re
from flask import current_app
from sqlalchemy import or_, case
from sqlalchemy.exc import IntegrityError
from pypinyin import pinyin, Style


def _name_pinyin_parts(text):
    if not isinstance(text, str) or not text:
        return "", ""
    initials_list = pinyin(text, style=Style.FIRST_LETTER, strict=False)
    initials = "".join([x[0] for x in initials_list if x]).lower()
    full_list = pinyin(text, style=Style.NORMAL, strict=False)
    full = "".join([x[0] for x in full_list if x]).lower()
    return full, initials

def _diagnosis_pinyin(text):
    full, initials = _name_pinyin_parts(text)
    if not full and not initials:
        return ""
    return f"{initials}|{full}"

_DIAG_LINE_CODE_RE = re.compile(r"^(?P<name>.*?)[（(](?P<code>[^）)]+)[）)]\s*$")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_GARBLED_Q_RE = re.compile(r"\?{2,}")

_ID_CARD_RE = re.compile(r"^\d{17}[\dXx]$")

PATIENT_TYPES = {
    'student': '学生',
    'staff': '教职工',
    'shop': '商铺员工',
    'temporary': '临时人员',
}


_parse_nonnegative_money = parse_nonnegative_money

def _age_from_id_card(id_card: str):
    """从 18 位中国身份证号提取出生日期并计算周岁"""
    if not id_card or len(id_card) != 18:
        return None
    try:
        birth = datetime.strptime(id_card[6:14], "%Y%m%d")
        today = local_now()
        age = today.year - birth.year
        if (today.month, today.day) < (birth.month, birth.day):
            age -= 1
        return age
    except Exception:
        return None

def _format_local_dt(dt, fmt="%Y-%m-%d %H:%M"):
    return format_local_datetime(dt, fmt)

def _record_sensitive_visit_operation(action_type, target_type, target_id, summary, details=None):
    db.session.add(OperationLog(
        user_id=int(get_jwt_identity()),
        action_type=action_type,
        target_type=target_type,
        target_id=target_id,
        summary=summary,
        details=json.dumps(details or {}, ensure_ascii=False),
    ))
    db.session.commit()

def _is_valid_cn_id_card(id_card: str) -> bool:
    if not isinstance(id_card, str):
        return False
    s = id_card.strip()
    if not s:
        return False
    if not _ID_CARD_RE.match(s):
        return False

    birth = s[6:14]
    try:
        datetime.strptime(birth, "%Y%m%d")
    except Exception:
        return False

    weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
    mapping = ["1", "0", "X", "9", "8", "7", "6", "5", "4", "3", "2"]
    total = 0
    for i in range(17):
        total += int(s[i]) * weights[i]
    check = mapping[total % 11]
    return s[-1].upper() == check

def _extract_diagnosis_entries(diagnosis_text):
    if not isinstance(diagnosis_text, str):
        return []
    raw_lines = re.split(r"[\r\n]+", diagnosis_text)
    entries = []
    for line in raw_lines:
        for part in re.split(r"[;；]+", line):
            token = (part or "").strip()
            if not token:
                continue
            m = _DIAG_LINE_CODE_RE.match(token)
            if m:
                name = (m.group("name") or "").strip()
                code = (m.group("code") or "").strip()
                if name:
                    entries.append((name, code))
                continue
            entries.append((token, ""))
    return entries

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

def _upsert_diagnosis_dict_from_text(diagnosis_text):
    entries = _extract_diagnosis_entries(diagnosis_text)
    if not entries:
        return

    codes = sorted({code for _, code in entries if code})
    names = sorted({name for name, _ in entries if name})

    existing_by_code = {}
    if codes:
        for d in DiagnosisDict.query.filter(DiagnosisDict.code.in_(codes)).all():
            if d.code:
                existing_by_code[d.code] = d

    existing_by_name = {}
    if names:
        for d in DiagnosisDict.query.filter(DiagnosisDict.name.in_(names)).all():
            if d.name:
                existing_by_name[d.name] = d

    for name, code in entries:
        name = (name or "").strip()
        code = (code or "").strip()
        if not name:
            continue

        target = None
        if code:
            target = existing_by_code.get(code)
        if target is None:
            target = existing_by_name.get(name)

        py = _diagnosis_pinyin(name)

        if target is None:
            target = DiagnosisDict(code=code or "", name=name, pinyin=py)
            db.session.add(target)
            if code:
                existing_by_code[code] = target
            existing_by_name[name] = target
            continue

        if code and (target.code or "") == "":
            target.code = code
            existing_by_code[code] = target
        if (target.name or "").strip() != name:
            target.name = name
            existing_by_name[name] = target
        if py and (target.pinyin or "").strip() != py:
            target.pinyin = py

@bp.route('/doctor/patient/search', methods=['GET'])
@role_required('doctor')
def search_patient():
    start = time.perf_counter()
    keyword = request.args.get('keyword', '').strip()
    if not keyword:
        return jsonify({"msg": "Missing keyword parameter"}), 400

    kw_lower = keyword.lower()

    user_id = get_jwt_identity()
    now_ts = time.time()
    if not hasattr(search_patient, "_rate"):
        search_patient._rate = {}
    bucket = search_patient._rate.setdefault(str(user_id), [])
    bucket[:] = [t for t in bucket if now_ts - t < 10]
    if len(bucket) >= 30:
        return jsonify({"msg": "Too many requests"}), 429
    bucket.append(now_ts)

    like_kw = f"%{keyword}%"
    like_lower = f"%{kw_lower}%"

    patients = Patient.query.filter(
        or_(
            Patient.name.ilike(like_kw),
            Patient.student_id.ilike(like_kw),
            Patient.phone.ilike(like_kw),
            Patient.name_pinyin.ilike(like_lower),
            Patient.name_initials.ilike(like_lower),
        )
    ).limit(50).all()

    data = []
    for p in patients:
        data.append({
            "id": p.id,
            "student_id": p.student_id,
            "name": p.name,
            "gender": p.gender,
            "grade": p.grade,
            "college": p.college,
            "major": p.major,
            "class_name": p.class_name,
            "phone": p.phone,
            "counselor_name": p.counselor_name,
            "is_temporary": bool(p.is_temporary) if p.is_temporary is not None else False,
            "age": p.age,
            "patient_type": p.patient_type or 'student',
            "department": p.department,
            "shop_name": p.shop_name,
        })

    resp = jsonify({"data": data})
    resp.headers["X-Response-Time-ms"] = f"{(time.perf_counter() - start) * 1000:.2f}"
    return resp, 200

@bp.route('/doctor/patient', methods=['POST'])
@role_required('doctor')
def create_patient():
    data = request.get_json() or {}
    required_fields = ['name', 'gender']

    for field in required_fields:
        if field not in data:
            return jsonify({"msg": f"Missing required field: {field}"}), 400

    # 确定 patient_type，兼容旧接口
    patient_type = (data.get('patient_type') or '').strip()
    is_temporary = bool(data.get("is_temporary", False))
    if not patient_type:
        patient_type = 'temporary' if is_temporary else 'student'
    is_temporary = (patient_type == 'temporary')

    name = (data.get("name") or "").strip()
    gender = (data.get("gender") or "").strip()
    phone = (data.get("phone") or "").strip() or None
    age_val = data.get("age")
    id_card = (data.get("id_card") or "").strip() or None

    # 类型专属字段初始化
    student_id = None
    grade = None
    college = None
    major = None
    class_name = None
    counselor_name = None
    department = None
    shop_name = None
    age = None

    if patient_type == 'student':
        student_id = (data.get("student_id") or "").strip() or None
        if student_id:
            existing = Patient.query.filter_by(student_id=student_id).first()
            if existing:
                return jsonify({"data": {"id": existing.id}}), 200
        grade = (data.get("grade") or "").strip() or None
        college = (data.get("college") or "").strip() or None
        major = (data.get("major") or "").strip() or None
        class_name = (data.get("class_name") or "").strip() or None
        counselor_name = (data.get("counselor_name") or "").strip() or None
        if age_val not in (None, ""):
            try:
                age = int(age_val)
            except Exception:
                return jsonify({"msg": "Invalid age", "field": "age"}), 400
            if age <= 0 or age > 150:
                return jsonify({"msg": "Invalid age", "field": "age"}), 400
        if id_card and not _is_valid_cn_id_card(id_card):
            return jsonify({"msg": "Invalid id_card", "field": "id_card"}), 400

    elif patient_type in ('staff', 'shop'):
        if not id_card:
            return jsonify({"msg": "必须填写身份证号", "field": "id_card"}), 400
        if not _is_valid_cn_id_card(id_card):
            return jsonify({"msg": "Invalid id_card", "field": "id_card"}), 400
        # 身份证号去重
        existing = Patient.query.filter_by(id_card=id_card).first()
        if existing:
            return jsonify({"data": {"id": existing.id}}), 200
        age = _age_from_id_card(id_card)
        if patient_type == 'staff':
            department = (data.get("department") or "").strip() or None
        else:
            shop_name = (data.get("shop_name") or "").strip() or None

    elif patient_type == 'temporary':
        if not phone:
            return jsonify({"msg": "Missing required field: phone", "field": "phone"}), 400
        try:
            age = int(age_val)
        except Exception:
            return jsonify({"msg": "Invalid age", "field": "age"}), 400
        if age <= 0 or age > 150:
            return jsonify({"msg": "Invalid age", "field": "age"}), 400
        if id_card and not _is_valid_cn_id_card(id_card):
            return jsonify({"msg": "Invalid id_card", "field": "id_card"}), 400

    full_py, initials_py = _name_pinyin_parts(name)
    patient = Patient(
        student_id=student_id, name=name, name_pinyin=full_py, name_initials=initials_py,
        gender=gender, grade=grade, college=college, major=major, class_name=class_name,
        phone=phone, counselor_name=counselor_name, is_temporary=is_temporary,
        age=age, id_card=id_card, patient_type=patient_type,
        department=department, shop_name=shop_name,
    )
    db.session.add(patient)
    db.session.commit()

    return jsonify({"data": {"id": patient.id}}), 201

@bp.route('/doctor/patient/<int:id>', methods=['PUT'])
@role_required('doctor')
def update_patient(id):
    patient = db.get_or_404(Patient, id)
    data = request.get_json() or {}
    
    if 'phone' in data:
        phone = (data.get('phone') or '').strip() or None
        is_temporary = patient.patient_type == 'temporary' or bool(patient.is_temporary)
        if is_temporary and not phone:
            return jsonify({"msg": "临时人员必须填写手机号码", "field": "phone"}), 400
        if phone and not re.fullmatch(r'1\d{10}', phone):
            return jsonify({"msg": "手机号码格式不正确", "field": "phone"}), 400
        patient.phone = phone

    if 'age' in data:
        try:
            age = int(data.get("age"))
        except Exception:
            return jsonify({"msg": "Invalid age", "field": "age"}), 400
        if age <= 0 or age > 150:
            return jsonify({"msg": "Invalid age", "field": "age"}), 400
        patient.age = age

    if 'id_card' in data:
        id_card = (data.get("id_card") or "").strip() or None
        if id_card and not _is_valid_cn_id_card(id_card):
            return jsonify({"msg": "Invalid id_card", "field": "id_card"}), 400
        patient.id_card = id_card

    db.session.add(OperationLog(
        user_id=int(get_jwt_identity()),
        action_type='update_patient',
        target_type='patient',
        target_id=patient.id,
        summary=f"编辑人员: {patient.name}",
    ))
    db.session.commit()
    return jsonify({"msg": "Patient updated successfully"}), 200

@bp.route('/doctor/patient/<int:patient_id>/visits', methods=['GET'])
@role_required('doctor')
def get_patient_history(patient_id):
    patient = db.get_or_404(Patient, patient_id)
    visits = patient.visits.options(
        db.joinedload(Visit.doctor)
    ).order_by(Visit.timestamp.desc()).all()

    data = []
    for visit in visits:
        data.append({
            "visit_id": visit.id,
            "date": _format_local_dt(visit.timestamp, "%Y-%m-%d %H:%M"),
            "diagnosis": visit.diagnosis,
            "chief_complaint": visit.chief_complaint,
            "total_amount": visit.total_amount,
            "status": visit.status,
            "doctor_name": visit.doctor.real_name if visit.doctor else '-',
        })

    _record_sensitive_visit_operation(
        'visit_history_view',
        'patient',
        patient_id,
        '查看患者就诊历史',
        {'visit_count': len(data)},
    )
    return jsonify({"data": data}), 200

@bp.route('/doctor/drugs/search', methods=['GET'])
@role_required('doctor')
def search_drugs():
    drugs = sale_candidates(request.args.get('keyword', '').strip())
    data = []
    free = available(drugs)
    for drug in drugs:
        stock_error = None
        if drug.type != 2:
            if drug.expiry_date and drug.expiry_date < local_now().date():
                stock_error = "已过期"
            elif drug.stock_group_code and not drug.expiry_date:
                stock_error = "有效期待核实"
        is_oos = (drug.type in (1, 3) or drug.type is None) and free[drug.id] <= 0
        data.append({
            "id": drug.id,
            "name": drug.name,
            "base_name": drug.base_name,
            "type": drug.type,
            "specification": drug.specification,
            "unit": drug.unit,
            "price": drug.price,
            "variant_type": drug.variant_type,
            "stock_group_code": drug.stock_group_code,
            "unit_amount": drug.unit_amount,
            "has_scattered": drug.has_scattered,
            "scattered_price": drug.scattered_price,
            "conversion_rate": drug.conversion_rate,
            "stock": free[drug.id],
            "batch_no": drug.batch_no,
            "expiry_date": drug.expiry_date.isoformat() if drug.expiry_date else None,
            "stock_error": stock_error,
            "out_of_stock": is_oos
        })

    return jsonify({"data": data}), 200

@bp.route('/doctor/diagnoses/search', methods=['GET'])
@role_required('doctor')
def search_diagnoses():
    keyword = request.args.get('keyword', '').lower()
    query = DiagnosisDict.query
    if keyword:
        # Check if it contains Chinese characters
        if any('\u4e00' <= char <= '\u9fff' for char in keyword):
            # Keyword has Chinese, match name
            query = query.filter(DiagnosisDict.name.contains(keyword))
        else:
            # Keyword is english/pinyin/code
            query = query.filter(
                (DiagnosisDict.code.contains(keyword)) |
                (DiagnosisDict.pinyin.contains(f"{keyword}|")) |
                (DiagnosisDict.pinyin.contains(f"|{keyword}")) |
                (DiagnosisDict.pinyin.like(f"{keyword}%")) |
                (DiagnosisDict.pinyin.like(f"%|{keyword}%")) |
                (DiagnosisDict.pinyin.contains(keyword)) |
                (DiagnosisDict.name.contains(keyword))
            )

    # First fetch some, since memory sort is needed
    diagnoses = query.limit(200).all()
    
    # Sort handling for better matching
    if not any('\u4e00' <= char <= '\u9fff' for char in keyword):
        # 1. Exact match code or starts with code
        # 2. Pinyin contains |keyword (exact match of full pinyin)
        # 3. Pinyin starts with keyword (exact match of initials)
        # 4. Pinyin contains keyword exactly like gm (in gmpy)
        # 5. Other contains
        def sort_key(x):
            code = (x.code or "").lower()
            if code == keyword: return 0
            if code.startswith(keyword): return 1
            
            pinyin_parts = (x.pinyin or "").split('|')
            initials = pinyin_parts[0] if len(pinyin_parts) > 0 else ""
            full_pinyin = pinyin_parts[1] if len(pinyin_parts) > 1 else ""
            
            # Exact match for full pinyin
            if full_pinyin == keyword: return 2
            # Exact match for initials
            if initials == keyword: return 3
            
            if full_pinyin.startswith(keyword): return 4
            if initials.startswith(keyword): return 5 + len(initials) / 100.0
            
            if keyword in initials: return 6
            if keyword in full_pinyin: return 7
            
            if keyword in x.name.lower(): return 8
            
            return 9
            
        diagnoses = query.limit(500).all()
        diagnoses.sort(key=sort_key)
        
    # Before truncating, maybe specifically find common diseases like "感冒" if matched
    if not any('\u4e00' <= char <= '\u9fff' for char in keyword):
        # We also sort by the length of the name so shorter ones (like "感冒") appear before "急性鼻咽炎［感冒］" if both match equally
        def final_sort_key(x):
            # Check if name is exactly "感冒" and keyword is "gm"
            is_exact_common = 0
            if keyword == 'gm' and x.name == '感冒': is_exact_common = -1
            if keyword == 'ganmao' and x.name == '感冒': is_exact_common = -1
            return (is_exact_common, sort_key(x), len(x.name))
        diagnoses.sort(key=final_sort_key)
        
    diagnoses = diagnoses[:50]
    data = []
    for diag in diagnoses:
        data.append({
            "id": diag.id,
            "code": diag.code,
            "name": diag.name,
            "pinyin": diag.pinyin
        })

    return jsonify({"data": data}), 200

@bp.route('/doctor/batch-plan', methods=['POST'])
@role_required('doctor')
def preview_batch_plan():
    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify({"msg": "请提供药品和数量"}), 400
    try:
        return jsonify({"data": batch_plan(data.get("drug_id"), data.get("quantity"))})
    except ValueError as exc:
        return jsonify({"msg": str(exc)}), 400


@bp.route('/doctor/visits', methods=['POST'])
@role_required('doctor')
@serialized_stock_mutation
def create_visit():
    data = request.get_json() or {}
    patient_id = data.get('patient_id')
    items = data.get('items', [])

    if not patient_id:
        return jsonify({"msg": "Missing patient_id"}), 400
    if db.session.get(Patient, patient_id) is None:
        return jsonify({"msg": "Patient not found", "field": "patient_id"}), 404

    diagnosis = (data.get("diagnosis") or "").strip()
    if not diagnosis:
        return jsonify({"msg": "Missing diagnosis", "field": "diagnosis"}), 400

    if not isinstance(items, list) or len(items) == 0:
        return jsonify({"msg": "Missing items", "field": "items"}), 400

    try:
        consultation_fee = _parse_nonnegative_money(
            data.get('consultation_fee', 0), 'consultation_fee'
        )
    except ValueError:
        return jsonify({"msg": "Invalid consultation_fee", "field": "consultation_fee"}), 400

    expanded = []
    for number, row in enumerate(items, 1):
        if isinstance(row, dict):
            row.pop("split_line", None)
        if not isinstance(row, dict) or "confirmed_batches" not in row:
            expanded.append(row)
            continue
        if row.get("is_intravenous") or row.get("is_scattered"):
            return jsonify({"msg": "配伍或旧拆零行不支持分批"}), 400
        try:
            plan = batch_plan(row.get("drug_id"), row.get("quantity"))
        except ValueError as exc:
            return jsonify({"msg": str(exc)}), 409
        if plan != row["confirmed_batches"]:
            return jsonify({"msg": "批次、价格或库存已变，请重新确认"}), 409
        for part in plan:
            expanded.append(dict(row, split_line=number, drug_id=part["drug_id"], quantity=part["quantity"]))
    items = expanded

    # Verify stock availability
    total_amount = consultation_fee
    drug_items = []

    for idx, item in enumerate(items):
        drug_id = item.get("drug_id") if isinstance(item, dict) else None
        if drug_id is None:
            return jsonify({"msg": "Missing drug_id", "field": "drug_id", "item_index": idx}), 400

        drug = db.session.get(Drug, drug_id)
        if not drug:
            return jsonify({"msg": f"Drug/Item {drug_id} not found", "item_index": idx}), 404
        if drug.status != 1:
            return jsonify({"msg": f"Drug/Item {drug_id} is inactive", "item_index": idx}), 400

        try:
            raw_quantity = item.get("quantity")
            if isinstance(raw_quantity, bool) or (isinstance(raw_quantity, float) and not raw_quantity.is_integer()):
                raise ValueError("Invalid quantity")
            quantity = int(raw_quantity)
        except Exception:
            return jsonify({"msg": "Invalid quantity", "field": "quantity", "item_index": idx}), 400
        if quantity <= 0:
            return jsonify({"msg": "Invalid quantity", "field": "quantity", "item_index": idx}), 400

        try:
            raw_days = item.get("days", 1)
            if isinstance(raw_days, bool) or (isinstance(raw_days, float) and not raw_days.is_integer()):
                raise ValueError("Invalid days")
            days = int(raw_days)
        except (TypeError, ValueError, OverflowError):
            return jsonify({"msg": "Invalid days", "field": "days", "item_index": idx}), 400
        if days <= 0:
            return jsonify({"msg": "Invalid days", "field": "days", "item_index": idx}), 400

        is_intravenous = bool(item.get('is_intravenous', False))
        if (drug.type == 1 or drug.type is None) and not is_intravenous:
            vals = {f: (item.get(f) or "").strip() for f in ["usage", "dosage", "frequency", "timing"]}
            if not any(vals.values()):
                return jsonify({"msg": "请至少填写用法、用量、频次、时间中的一项", "field": "prescription", "item_index": idx}), 400
        infusion_value = item.get("infusion_dosage_value")
        if is_intravenous:
            try:
                if isinstance(infusion_value, bool):
                    raise ValueError
                infusion_value = float(infusion_value)
                if not math.isfinite(infusion_value) or infusion_value <= 0:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                return jsonify({"msg": "静脉给药用量必须为有限正数", "field": "infusion_dosage", "item_index": idx}), 400
            if not item.get('infusion_dosage_unit'):
                return jsonify({"msg": "静脉给药需填写用量单位", "field": "infusion_dosage", "item_index": idx}), 400
            if not (item.get('infusion_method') or "").strip():
                return jsonify({"msg": "静脉给药需选择给药方式", "field": "infusion_method", "item_index": idx}), 400

        if item.get("is_scattered", False) is not False:
            return jsonify({"msg": "请直接选择关联的零售规格，不能手工切换整散单位"}), 400
        if drug.stock_group_code:
            group = DrugStockGroup.query.filter_by(group_code=drug.stock_group_code).first()
            if not group or not group.pack_amount or not drug.unit_amount:
                return jsonify({"msg": "库存组配置不完整"}), 400
            unit_amount = drug.unit_amount
            unit_price = round(drug.price or 0.0, 2)
            if drug.variant_type == "retail" and group.pack_drug and group.pack_drug.purchase_price and group.pack_amount:
                purchase_cost = round(float(group.pack_drug.purchase_price or 0.0) / float(group.pack_amount) * float(unit_amount) * quantity, 2)
            else:
                purchase_cost = round(float(drug.purchase_price or 0.0) * quantity, 2)

            item_amount = round(quantity * unit_price, 2)
            total_amount += item_amount
            is_intravenous = bool(item.get('is_intravenous', False))
            drug_items.append({
                "drug": drug,
                "quantity": quantity,
                "split_line": item.get("split_line"),
                "usage": item.get("usage"),
                "dosage": item.get("dosage"),
                "frequency": item.get("frequency"),
                "timing": item.get("timing"),
                "days": days,
                "price_at_visit": unit_price,
                "amount": item_amount,
                "is_scattered": False,
                "purchase_cost": purchase_cost,
                "is_intravenous": is_intravenous,
                "infusion_group": item.get("infusion_group"),
                "infusion_dosage_value": infusion_value,
                "infusion_dosage_unit": item.get("infusion_dosage_unit"),
                "infusion_method": item.get("infusion_method"),
            })
            continue

        is_scattered = False
        unit_price = round(drug.price or 0.0, 2)
        purchase_cost = round((drug.purchase_price or 0.0) * quantity, 2)

        item_amount = round(quantity * unit_price, 2)
        total_amount += item_amount

        is_intravenous2 = bool(item.get('is_intravenous', False))
        drug_items.append({
            "drug": drug,
            "quantity": quantity,
            "usage": item.get('usage'),
            "dosage": item.get('dosage'),
            "frequency": item.get('frequency'),
            "timing": item.get('timing'),
            "days": days,
            "price_at_visit": unit_price,
            "amount": item_amount,
            "is_scattered": is_scattered,
            "purchase_cost": purchase_cost,
            "is_intravenous": is_intravenous2,
            "infusion_group": item.get("infusion_group"),
            "infusion_dosage_value": infusion_value,
            "infusion_dosage_unit": item.get("infusion_dosage_unit"),
            "infusion_method": item.get("infusion_method"),
        })

    try:
        total_amount = _parse_nonnegative_money(total_amount, "items")
    except ValueError:
        return jsonify({"msg": "Invalid total amount", "field": "items"}), 400

    # Create Visit
    user_id = get_jwt_identity()
    try:
        check_stock((row["drug"], row["quantity"], row["is_scattered"]) for row in drug_items)
    except ValueError as exc:
        return jsonify({"msg": str(exc)}), 400

    visit = Visit(
        patient_id=patient_id,
        doctor_id=int(user_id),
        chief_complaint=data.get('chief_complaint'),
        present_illness=data.get('present_illness'),
        past_history=data.get('past_history'),
        physical_exam=data.get('physical_exam'),
        diagnosis=diagnosis,
        doctor_advice=data.get('doctor_advice'),
        special_note=data.get('special_note'),
        consultation_fee=consultation_fee,
        total_amount=total_amount,
        status=VISIT_STATUS_PENDING, hold_until=utcnow() + timedelta(minutes=30)
    )
    db.session.add(visit)
    db.session.flush() # get visit.id

    _upsert_diagnosis_dict_from_text(diagnosis)

    # Create Prescription Items
    for item in drug_items:
        p_item = PrescriptionItem(
            visit_id=visit.id,
            drug_id=item['drug'].id,
            split_line=item.get('split_line'),
            usage=item['usage'],
            dosage=item['dosage'],
            frequency=item['frequency'],
            timing=item['timing'],
            days=item['days'],
            quantity=item['quantity'],
            price_at_visit=item['price_at_visit'],
            amount=item['amount'],
            original_price=item['price_at_visit'],
            original_amount=item['amount'],
            new_price=item['price_at_visit'],
            new_amount=item['amount'],
            is_scattered=item['is_scattered'],
            purchase_cost=item['purchase_cost'],
            is_intravenous=item.get('is_intravenous', False),
            infusion_group=item.get('infusion_group'),
            infusion_dosage_value=item.get('infusion_dosage_value'),
            infusion_dosage_unit=item.get('infusion_dosage_unit'),
            infusion_method=item.get('infusion_method'),
        )
        db.session.add(p_item)

    if drug_items:
        db.session.add(OperationLog(
            user_id=int(get_jwt_identity()), action_type="doctor_prescribe", target_type="visit", target_id=visit.id,
            summary=f"提交处方 #{visit.id}，共 {len(drug_items)} 项",
            details=json.dumps([dict(drug_id=item["drug"].id, quantity=item["quantity"]) for item in drug_items]),
        ))

    # 如代码提交源于挂单草稿，同步删除对应 ParkedVisit
    parked_id = data.get('parked_id')
    if parked_id:
        pv = ParkedVisit.query.filter_by(
            id=parked_id,
            doctor_id=int(get_jwt_identity()),
        ).first()
        if pv:
            db.session.delete(pv)

    # 检查是否为非学生类型人员就诊，记录日志
    patient = db.session.get(Patient, patient_id)
    if patient and patient.patient_type and patient.patient_type != 'student':
        type_label = PATIENT_TYPES.get(patient.patient_type, '未知')
        log = OperationLog(
            user_id=int(get_jwt_identity()),
            action_type='non_student_patient_visit',
            target_type='visit',
            target_id=visit.id,
            summary=f"{type_label}就诊: {patient.name}",
            details=json.dumps({
                "patient_name": patient.name,
                "patient_id": patient.id,
                "patient_type": patient.patient_type,
                "diagnosis": visit.diagnosis or ""
            }, ensure_ascii=False)
        )
        db.session.add(log)

    db.session.commit()

    return jsonify({"data": {"visit_id": visit.id}}), 201

@bp.route('/doctor/visits/history', methods=['GET'])
@role_required('doctor')
def get_visit_history():
    user_id = get_jwt_identity()
    page, per_page = parse_pagination()

    query = Visit.query.order_by(Visit.timestamp.desc())

    # Optional filters
    start_date = request.args.get('start_date')
    if start_date:
        try:
            query = query.filter(Visit.timestamp >= parse_local_datetime(start_date))
        except ValueError:
            return jsonify({"msg": "Invalid date format"}), 400

    # Preload patient information to avoid N+1 queries
    query = query.options(db.joinedload(Visit.patient))

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    data = []
    for visit in pagination.items:
        data.append({
            "id": visit.id,
            "patient_id": visit.patient_id,
            "patient_name": visit.patient.name,
            "student_id": visit.patient.student_id,
            "date": _format_local_dt(visit.timestamp, "%Y-%m-%d %H:%M"),
            "diagnosis": _normalize_diagnosis_text_for_output(visit.diagnosis),
            "status": visit.status,
            "total_amount": visit.total_amount,
            "medical_record_incomplete": (
                not (visit.chief_complaint or '').strip()
                and not (visit.present_illness or '').strip()
                and not (visit.physical_exam or '').strip()
            )
        })

    _record_sensitive_visit_operation(
        'visit_history_view',
        'visit',
        0,
        '查看就诊历史列表',
        {'page': page, 'per_page': per_page, 'total': pagination.total, 'start_date': start_date},
    )
    return jsonify({
        "data": data,
        "meta": {
            "page": page,
            "per_page": per_page,
            "total": pagination.total,
            "pages": pagination.pages
        }
    }), 200

@bp.route('/doctor/visits/<int:visit_id>', methods=['GET'])
@role_required('doctor')
def get_doctor_visit_detail(visit_id):
    # Preload patient, items, doctor, payment and audit info to avoid N+1 queries
    visit = Visit.query.options(
        db.joinedload(Visit.patient),
        db.joinedload(Visit.doctor),
        db.joinedload(Visit.verifier),
        db.joinedload(Visit.rejector),
        db.joinedload(Visit.revoker),
        db.joinedload(Visit.payment).joinedload(Payment.nurse),
    ).filter_by(id=visit_id).first_or_404()

    items_query = visit.items
    if hasattr(items_query, "options"):
        items_query = items_query.options(db.joinedload(PrescriptionItem.drug))
    items_list = items_query.all() if hasattr(items_query, "all") else list(items_query or [])

    items = []
    for item in items_list:
        items.append({
            "drug_id": item.drug_id,
            "drug_name": item.drug.name,
            "drug_type": item.drug.type,
            "specification": item.drug.specification,
            "usage": item.usage,
            "dosage": item.dosage,
            "frequency": item.frequency,
            "timing": item.timing,
            "days": item.days,
            "quantity": item.quantity,
            "price_at_visit": item.price_at_visit,
            "amount": item.amount,
            "is_scattered": item.is_scattered,
            "is_intravenous": item.is_intravenous,
            "infusion_group": item.infusion_group,
            "infusion_dosage_value": item.infusion_dosage_value,
            "infusion_dosage_unit": item.infusion_dosage_unit,
            "infusion_method": item.infusion_method,
        })

    # 构建状态流转时间线
    status_timeline = []

    if visit.timestamp:
        status_timeline.append({
            "status": "pending",
            "label": "开方",
            "timestamp": _format_local_dt(visit.timestamp, "%Y-%m-%d %H:%M:%S") or "",
            "actor": visit.doctor.real_name if visit.doctor else "医生",
        })
    if visit.verified_at:
        status_timeline.append({
            "status": "nurse_verified",
            "label": "审核通过",
            "timestamp": _format_local_dt(visit.verified_at, "%Y-%m-%d %H:%M:%S") or "",
            "actor": visit.verifier.real_name if visit.verifier else "护士",
        })
    if visit.rejected_at:
        entry = {
            "status": "rejected",
            "label": "驳回",
            "timestamp": _format_local_dt(visit.rejected_at, "%Y-%m-%d %H:%M:%S") or "",
            "actor": visit.rejector.real_name if visit.rejector else "护士",
        }
        if visit.reject_reason:
            entry["reason"] = visit.reject_reason
        status_timeline.append(entry)
    if visit.status == 'completed' and visit.payment:
        status_timeline.append({
            "status": "completed",
            "label": "执行收费",
            "timestamp": _format_local_dt(visit.payment.payment_date, "%Y-%m-%d %H:%M:%S") or "",
            "actor": visit.payment.nurse.real_name if visit.payment.nurse else "护士",
            "amount": visit.payment.amount,
        })
    if visit.revoked_at:
        entry = {
            "status": "revoked",
            "label": "撤销",
            "timestamp": _format_local_dt(visit.revoked_at, "%Y-%m-%d %H:%M:%S") or "",
            "actor": visit.revoker.real_name if visit.revoker else "护士",
        }
        if visit.revoke_reason:
            entry["reason"] = visit.revoke_reason
        status_timeline.append(entry)

    _record_sensitive_visit_operation(
        'visit_detail_view',
        'visit',
        visit.id,
        '查看就诊记录详情',
        {'owner_doctor_id': visit.doctor_id},
    )
    return jsonify({
        "data": {
            "visit_id": visit.id,
            "patient": {
                "name": visit.patient.name,
                "student_id": visit.patient.student_id,
                "gender": visit.patient.gender,
                "grade": visit.patient.grade,
                "college": visit.patient.college,
                "major": visit.patient.major,
                "class_name": visit.patient.class_name,
                "phone": visit.patient.phone
            },
            "created_at": _format_local_dt(visit.timestamp, "%Y-%m-%d %H:%M"),
            "chief_complaint": visit.chief_complaint,
            "present_illness": visit.present_illness,
            "past_history": visit.past_history,
            "physical_exam": visit.physical_exam,
            "diagnosis": _normalize_diagnosis_text_for_output(visit.diagnosis),
            "doctor_advice": visit.doctor_advice,
            "special_note": visit.special_note,
            "consultation_fee": visit.consultation_fee,
            "total_amount": visit.total_amount,
            "status": visit.status,
            "reject_reason": visit.reject_reason,
            "verified_by": visit.verified_by,
            "verified_by_name": visit.verifier.real_name if visit.verifier else None,
            "verified_at": _format_local_dt(visit.verified_at, "%Y-%m-%d %H:%M:%S") if visit.verified_at else None,
            "rejected_by": visit.rejected_by,
            "rejected_by_name": visit.rejector.real_name if visit.rejector else None,
            "rejected_at": _format_local_dt(visit.rejected_at, "%Y-%m-%d %H:%M:%S") if visit.rejected_at else None,
            "doctor_name": visit.doctor.real_name if visit.doctor else '-',
            "items": items,
            "status_timeline": status_timeline,
        }
    }), 200

@bp.route('/doctor/visits/<int:visit_id>/medical-record', methods=['PUT'])
@jwt_required()
@role_required('doctor')
def update_visit_medical_record(visit_id):
    user_id = get_jwt_identity()
    visit = db.get_or_404(Visit, visit_id)

    if visit.doctor_id != int(user_id):
        _record_sensitive_visit_operation(
            'visit_edit_denied',
            'visit',
            visit.id,
            '尝试修改他人就诊记录',
            {'owner_doctor_id': visit.doctor_id},
        )
        return jsonify({"msg": "Unauthorized to update this visit"}), 403

    if visit.status == 'rejected':
        _record_sensitive_visit_operation(
            'visit_edit_denied',
            'visit',
            visit.id,
            '尝试修改已驳回就诊记录',
            {'status': visit.status},
        )
        return jsonify({"msg": "Visit status does not allow modification"}), 400

    data = request.get_json(silent=True) or {}
    allowed_fields = ['chief_complaint', 'present_illness', 'past_history', 'physical_exam', 'doctor_advice', 'special_note']

    # 记录旧值用于日志
    changes = {}
    for field in allowed_fields:
        new_value = data.get(field)
        if new_value is not None:
            new_value = new_value.strip() if isinstance(new_value, str) else new_value
            old_value = getattr(visit, field) or ''
            if new_value and new_value != old_value:
                changes[field] = {"old": old_value, "new": new_value}

    # 执行字段更新
    updated = False
    for field in allowed_fields:
        value = (data.get(field) or '').strip()
        if value:
            setattr(visit, field, value)
            updated = True

    if not updated:
        _record_sensitive_visit_operation(
            'visit_edit_denied',
            'visit',
            visit.id,
            '提交无有效字段的就诊记录修改',
        )
        return jsonify({"msg": "No valid fields to update"}), 400

    # 记录操作日志
    if changes:
        field_names_map = {
            'chief_complaint': '主诉',
            'present_illness': '现病史',
            'past_history': '既往史',
            'physical_exam': '体格检查',
            'doctor_advice': '医生留言',
            'special_note': '特殊备注'
        }
        changed_fields = [field_names_map.get(f, f) for f in changes.keys()]
        summary = f"修改了{'、'.join(changed_fields)}"

        log = OperationLog(
            user_id=int(get_jwt_identity()),
            action_type='visit_edit',
            target_type='visit',
            target_id=visit.id,
            summary=summary,
            details=json.dumps({"changes": changes}, ensure_ascii=False)
        )
        db.session.add(log)
    else:
        db.session.add(OperationLog(
            user_id=int(get_jwt_identity()),
            action_type='visit_edit',
            target_type='visit',
            target_id=visit.id,
            summary='提交就诊记录修改（字段未变化）',
            details=json.dumps({"changes": {}}, ensure_ascii=False),
        ))

    db.session.commit()
    return jsonify({"msg": "Medical record updated successfully"}), 200


@bp.route('/doctor/visits/<int:visit_id>/revisions', methods=['GET'])
@jwt_required()
@role_required(['doctor', 'admin'])
def get_visit_revisions(visit_id):
    """获取就诊记录的修改历史"""
    visit = db.get_or_404(Visit, visit_id)
    logs = OperationLog.query.filter_by(
        target_type='visit',
        target_id=visit_id,
        action_type='visit_edit'
    ).order_by(OperationLog.timestamp.desc()).all()

    data = []
    for log in logs:
        data.append({
            "id": log.id,
            "user_name": log.user.real_name if log.user else "未知",
            "summary": log.summary,
            "details": json.loads(log.details) if log.details else {},
            "timestamp": _format_local_dt(log.timestamp, "%Y-%m-%d %H:%M:%S") or ""
        })

    _record_sensitive_visit_operation(
        'visit_revisions_view',
        'visit',
        visit.id,
        '查看就诊记录修改历史',
        {'revision_count': len(data)},
    )
    return jsonify({"data": data}), 200

_TEXT_TEMPLATE_CATEGORIES = {"present_illness", "physical_exam", "doctor_advice"}

@bp.route('/doctor/templates', methods=['GET'])
@jwt_required()
@role_required('doctor')
def list_text_templates():
    user_id = get_jwt_identity()
    try:
        doctor_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    category = (request.args.get('category') or '').strip()
    if category not in _TEXT_TEMPLATE_CATEGORIES:
        return jsonify({"msg": "Invalid category"}), 400

    q = (request.args.get('q') or '').strip()
    query = TextTemplate.query.filter_by(doctor_id=doctor_id, category=category)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(TextTemplate.title.ilike(like), TextTemplate.content.ilike(like)))

    rows = query.order_by(TextTemplate.updated_at.desc(), TextTemplate.id.desc()).all()
    data = []
    for row in rows:
        data.append({
            "id": row.id,
            "category": row.category,
            "title": row.title,
            "content": row.content,
            "updated_at": _format_local_dt(row.updated_at, "%Y-%m-%d %H:%M:%S"),
            "created_at": _format_local_dt(row.created_at, "%Y-%m-%d %H:%M:%S"),
        })
    return jsonify({"data": data}), 200

@bp.route('/doctor/templates', methods=['POST'])
@jwt_required()
@role_required('doctor')
def create_text_template():
    user_id = get_jwt_identity()
    try:
        doctor_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    data = request.get_json(silent=True) or {}
    category = (data.get('category') or '').strip()
    if category not in _TEXT_TEMPLATE_CATEGORIES:
        return jsonify({"msg": "Invalid category"}), 400

    title = (data.get('title') or '').strip()
    content = (data.get('content') or '').strip()
    if not title:
        return jsonify({"msg": "Missing required field: title", "field": "title"}), 400
    if not content:
        return jsonify({"msg": "Missing required field: content", "field": "content"}), 400

    tpl = TextTemplate(
        doctor_id=doctor_id,
        category=category,
        title=title,
        content=content,
    )
    db.session.add(tpl)
    db.session.commit()
    return jsonify({"data": {"id": tpl.id}}), 201

@bp.route('/doctor/templates/<int:template_id>', methods=['PUT'])
@jwt_required()
@role_required('doctor')
def update_text_template(template_id):
    user_id = get_jwt_identity()
    try:
        doctor_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    tpl = TextTemplate.query.filter_by(id=template_id, doctor_id=doctor_id).first()
    if not tpl:
        return jsonify({"msg": "Template not found"}), 404

    data = request.get_json(silent=True) or {}
    title = (data.get('title') or '').strip()
    content = (data.get('content') or '').strip()
    if not title:
        return jsonify({"msg": "Missing required field: title", "field": "title"}), 400
    if not content:
        return jsonify({"msg": "Missing required field: content", "field": "content"}), 400

    tpl.title = title
    tpl.content = content
    db.session.commit()
    return jsonify({"msg": "Template updated successfully"}), 200

@bp.route('/doctor/templates/<int:template_id>', methods=['DELETE'])
@jwt_required()
@role_required('doctor')
def delete_text_template(template_id):
    user_id = get_jwt_identity()
    try:
        doctor_id = int(user_id)
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    tpl = TextTemplate.query.filter_by(id=template_id, doctor_id=doctor_id).first()
    if not tpl:
        return jsonify({"msg": "Template not found"}), 404

    db.session.delete(tpl)
    db.session.commit()
    return jsonify({"msg": "Template deleted successfully"}), 200


# ===================== 挂单（草稿就诊）接口 =====================

def _parked_ttl_hours():
    try:
        return int(current_app.config.get('PARKED_VISIT_TTL_HOURS', 12))
    except (TypeError, ValueError):
        return 12


def _serialize_parked(pv):
    try:
        items = json.loads(pv.items_json) if pv.items_json else []
    except Exception:
        items = []
    patient = pv.patient
    return {
        "id": pv.id,
        "patient_id": pv.patient_id,
        "patient_name": getattr(patient, 'name', None),
        "student_id": getattr(patient, 'student_id', None),
        "chief_complaint": pv.chief_complaint or "",
        "present_illness": pv.present_illness or "",
        "past_history": pv.past_history or "",
        "physical_exam": pv.physical_exam or "",
        "diagnosis": pv.diagnosis or "",
        "doctor_advice": pv.doctor_advice or "",
        "special_note": pv.special_note or "",
        "consultation_fee": pv.consultation_fee or 0,
        "items": items,
        "item_count": len(items) if isinstance(items, list) else 0,
        "quick_mode": bool(pv.quick_mode),
        "created_at": _format_local_dt(pv.created_at),
        "updated_at": _format_local_dt(pv.updated_at),
        "expires_at": _format_local_dt(pv.expires_at),
        "status": "paused",
    }


@bp.route('/doctor/parked-visits', methods=['POST'])
@jwt_required()
@role_required('doctor')
def create_or_update_parked_visit():
    """创建或覆盖挂单草稿。同一医生+同一患者唯一。"""
    data = request.get_json() or {}
    patient_id = data.get('patient_id')
    if not patient_id:
        return jsonify({"msg": "Missing patient_id", "field": "patient_id"}), 400

    try:
        doctor_id = int(get_jwt_identity())
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    if not db.session.get(Patient, patient_id):
        return jsonify({"msg": "Patient not found"}), 404

    items = data.get('items') or []
    if not isinstance(items, list):
        return jsonify({"msg": "items must be a list"}), 400

    ttl_hours = _parked_ttl_hours()
    now = utcnow()
    expires_at = now + timedelta(hours=ttl_hours)

    # 行锁：防止同一医生+患者并发写入
    try:
        pv = (
            db.session.query(ParkedVisit)
            .filter_by(patient_id=patient_id, doctor_id=doctor_id)
            .with_for_update()
            .first()
        )
    except Exception:
        # SQLite 不支持 SELECT FOR UPDATE，退化为普通查询
        db.session.rollback()
        pv = ParkedVisit.query.filter_by(patient_id=patient_id, doctor_id=doctor_id).first()

    try:
        consultation_fee = _parse_nonnegative_money(
            data.get('consultation_fee') or 0, 'consultation_fee'
        )
    except ValueError:
        return jsonify({"msg": "Invalid consultation_fee", "field": "consultation_fee"}), 400

    payload = dict(
        chief_complaint=data.get('chief_complaint') or '',
        present_illness=data.get('present_illness') or '',
        past_history=data.get('past_history') or '',
        physical_exam=data.get('physical_exam') or '',
        diagnosis=data.get('diagnosis') or '',
        doctor_advice=data.get('doctor_advice') or '',
        special_note=data.get('special_note') or '',
        consultation_fee=consultation_fee,
        items_json=json.dumps(items, ensure_ascii=False),
        quick_mode=bool(data.get('quick_mode')),
        expires_at=expires_at,
    )

    if pv:
        for k, v in payload.items():
            setattr(pv, k, v)
    else:
        pv = ParkedVisit(patient_id=patient_id, doctor_id=doctor_id, **payload)
        db.session.add(pv)

    try:
        db.session.commit()
    except IntegrityError:
        # 并发写入遇到唯一约束冲突，重读后以更新逻辑入库
        db.session.rollback()
        pv = ParkedVisit.query.filter_by(patient_id=patient_id, doctor_id=doctor_id).first()
        if not pv:
            return jsonify({"msg": "Failed to save parked visit"}), 500
        for k, v in payload.items():
            setattr(pv, k, v)
        db.session.commit()

    return jsonify({"data": {"parked_id": pv.id, "expires_at": _format_local_dt(pv.expires_at)}}), 201


@bp.route('/doctor/parked-visits', methods=['GET'])
@jwt_required()
@role_required('doctor')
def list_parked_visits():
    """当前医生的全部有效挂单。"""
    try:
        doctor_id = int(get_jwt_identity())
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    now = utcnow()
    rows = (
        ParkedVisit.query
        .filter(ParkedVisit.doctor_id == doctor_id, ParkedVisit.expires_at > now)
        .order_by(ParkedVisit.updated_at.desc())
        .all()
    )
    return jsonify({"data": [_serialize_parked(pv) for pv in rows]})


@bp.route('/doctor/parked-visits/<int:parked_id>', methods=['GET'])
@jwt_required()
@role_required('doctor')
def get_parked_visit(parked_id):
    try:
        doctor_id = int(get_jwt_identity())
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    pv = ParkedVisit.query.filter_by(id=parked_id, doctor_id=doctor_id).first()
    if not pv:
        return jsonify({"msg": "Parked visit not found"}), 404
    if pv.expires_at and pv.expires_at <= utcnow():
        # 已过期：顺手清理并返回 410
        try:
            db.session.delete(pv)
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({"msg": "Parked visit expired"}), 410
    return jsonify({"data": _serialize_parked(pv)})


@bp.route('/doctor/parked-visits/<int:parked_id>', methods=['DELETE'])
@jwt_required()
@role_required('doctor')
def delete_parked_visit(parked_id):
    try:
        doctor_id = int(get_jwt_identity())
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    pv = ParkedVisit.query.filter_by(id=parked_id, doctor_id=doctor_id).first()
    if not pv:
        return jsonify({"msg": "Parked visit not found"}), 404
    db.session.delete(pv)
    db.session.commit()
    return jsonify({"msg": "Parked visit deleted"})


@bp.route('/doctor/patient/<int:patient_id>/parked-visit', methods=['GET'])
@jwt_required()
@role_required('doctor')
def get_patient_parked_visit(patient_id):
    """查询当前医生在该患者上是否有有效挂单。"""
    try:
        doctor_id = int(get_jwt_identity())
    except (ValueError, TypeError):
        return jsonify({"msg": "Invalid user identity"}), 401

    pv = ParkedVisit.query.filter_by(patient_id=patient_id, doctor_id=doctor_id).first()
    if not pv:
        return jsonify({"data": None})
    if pv.expires_at and pv.expires_at <= utcnow():
        try:
            db.session.delete(pv)
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({"data": None})
    return jsonify({"data": _serialize_parked(pv)})
