"""Append-only application writes and keyed verification of committed audit events."""
from collections import Counter
from datetime import datetime, time, timedelta
import hashlib
import hmac
import json

from flask import current_app
from sqlalchemy import event
from sqlalchemy.orm import Session

from backend.app import db
from backend.app.models import AuditProof, OperationLog, StockDailyReport
from backend.app.services.time_utils import local_naive_to_utc


def sign(domain, fields):
    secret = current_app.config.get("AUDIT_SIGNING_KEY") or current_app.secret_key
    if isinstance(secret, str):
        secret = secret.encode()
    if not secret:
        raise RuntimeError("Missing audit signing key")
    message = json.dumps([domain, fields], ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def log_digest(row, stamp):
    return sign("operation-v1", [row.id, int(row.user_id) if row.user_id is not None else None,
                                 row.action_type, row.target_type,
                                 int(row.target_id) if row.target_id is not None else None, row.summary, row.details, stamp.isoformat() if stamp else None])


@event.listens_for(OperationLog, "after_insert")
def seal_log(mapper, connection, row):
    stamp = row.timestamp
    if connection.dialect.name in ("mysql", "mariadb"):
        stamp = stamp.replace(microsecond=0)
    connection.execute(AuditProof.__table__.insert().values(
        log_id=row.id, recorded_at=stamp, digest=log_digest(row, stamp)))


PROTECTED = (OperationLog, AuditProof, StockDailyReport)


@event.listens_for(Session, "before_flush")
def prevent_edits(session, context, instances):
    if any(isinstance(row, PROTECTED) for row in session.deleted):
        raise ValueError("审计记录禁止删除")
    if any(isinstance(row, PROTECTED) and session.is_modified(row) for row in session.dirty):
        raise ValueError("审计记录禁止修改")


@event.listens_for(Session, "do_orm_execute")
def prevent_bulk_edits(state):
    if (state.is_update or state.is_delete) and state.statement.table.name in {m.__tablename__ for m in PROTECTED}:
        raise ValueError("审计记录仅允许追加")


def inspect_logs(day):
    start = local_naive_to_utc(datetime.combine(day, time.min))
    end = start + timedelta(days=1)
    events = (db.session.query(OperationLog, AuditProof)
              .outerjoin(AuditProof, AuditProof.log_id == OperationLog.id)
              .filter(OperationLog.timestamp >= start, OperationLog.timestamp < end)
              .order_by(OperationLog.id))
    alerts, cancelled = [], Counter()
    verified = unsigned = 0
    fingerprint = hashlib.sha256()
    for log, proof in events:
        digest = log_digest(log, log.timestamp)
        fingerprint.update(digest.encode())
        if not proof:
            unsigned += 1
            continue
        if proof.recorded_at != log.timestamp or not hmac.compare_digest(digest.encode(), proof.digest.encode()):
            alerts.append(dict(code="modified", message=f"日志 #{log.id} 签名不匹配，请核查记录和密钥"))
            continue
        verified += 1
        if log.action_type == "nurse_revoke":
            cancelled[log.user_id] += 1
        if log.action_type == "nurse_inventory_adjust":
            info = json.loads(log.details)
            loss = info["old_stock"] - info["new_stock"]
            if loss > 0:
                alerts.append(dict(code="count_loss", message=f"日志 #{log.id} {info['drug_name']} 盘亏 {loss}"))
        if log.action_type == "stock_count":
            info = json.loads(log.details)
            loss = info["before_units"] - info["after_units"]
            if loss > 0:
                alerts.append(dict(code="count_loss", message=f"日志 #{log.id} 批号 {info['batch_no']} 盘亏 {loss} {info['unit']}"))
    missing = (db.session.query(AuditProof.log_id).outerjoin(OperationLog, AuditProof.log_id == OperationLog.id)
               .filter(AuditProof.recorded_at >= start, AuditProof.recorded_at < end,
                       db.or_(OperationLog.id.is_(None), OperationLog.timestamp.is_(None),
                              OperationLog.timestamp < start, OperationLog.timestamp >= end)))
    for key, in missing:
        alerts.append(dict(code="deleted", message=f"日志 #{key} 缺失或日期被更改"))
    for user, count in cancelled.items():
        if count >= 3:
            alerts.append(dict(code="repeat_cancel", message=f"操作人 #{user} 当日已撤销 {count} 笔收费"))
    if unsigned:
        alerts.append(dict(code="unsigned", message=f"{unsigned} 条日志缺少签名，可能为历史记录，无法验证"))
    return dict(day=day.isoformat(), verified=verified, unsigned=unsigned, alerts=alerts,
                fingerprint=fingerprint.hexdigest())


def daily_content(day):
    from backend.app.api.nurse import _compute_monthly_report

    rows, error = _compute_monthly_report(day.isoformat(), day.isoformat(), include_evidence=True)
    if error:
        raise ValueError(error)
    report = inspect_logs(day)
    items = []
    for row in rows:
        expected = row["opening_stock"] + row["inbound"] + row["adjustment"] - row["outbound"]
        difference = row["closing_stock"] - expected if row["snapshots_complete"] else None
        item = {k: row[k] for k in ("drug_id", "drug_name", "batch_no", "unit", "opening_stock", "inbound",
                                    "outbound", "adjustment", "closing_stock")}
        items.append(dict(item, expected=expected, difference=difference))
    items.sort(key=lambda r: r["drug_id"])
    report.update(rows=items, differences=sum(bool(r["difference"]) for r in items),
                  unverified=sum(r["difference"] is None for r in items))
    return report


def report_digest(row):
    return sign("daily-v1", [row.day.isoformat(), row.created_at.isoformat(), row.payload])


def generate_daily_reports(app):
    """Start with yesterday on first installation, then catch up missed days."""
    from backend.app.models import utcnow
    from backend.app.services.time_utils import local_now
    from sqlalchemy.exc import IntegrityError

    with app.app_context():
        yesterday = local_now().date() - timedelta(days=1)
        latest = db.session.query(db.func.max(StockDailyReport.day)).scalar()
        day = latest + timedelta(days=1) if latest else yesterday
        while day <= yesterday:
            content = daily_content(day)
            row = StockDailyReport(day=day, created_at=utcnow().replace(microsecond=0),
                                   payload=json.dumps(content, ensure_ascii=False, separators=(",", ":")))
            row.digest = report_digest(row)
            db.session.add(row)
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                if not StockDailyReport.query.filter_by(day=day).first():
                    raise
            app.logger.info("Daily stock report %s: differences=%d unverified=%d alerts=%d",
                            day, content["differences"], content["unverified"], len(content["alerts"]))
            day += timedelta(days=1)
