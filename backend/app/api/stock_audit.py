import hmac
import json
from datetime import date, timedelta
from io import BytesIO

from flask import jsonify, request, send_file

from backend.app.api import bp
from backend.app.models import StockDailyReport
from backend.app.services.stock_audit import daily_content, inspect_logs, report_digest
from backend.app.services.time_utils import format_local_datetime, local_now
from backend.app.utils.decorators import role_required


def compare_archive(archive, current):
    fields = {"drug_name": "名称", "batch_no": "批号", "unit": "单位", "opening_stock": "期初",
              "inbound": "入库", "outbound": "出库", "adjustment": "调整", "expected": "应存",
              "closing_stock": "期末", "difference": "差异"}

    def display(key, value):
        if value is None:
            return "缺快照" if key == "difference" else "未填"
        return str(value)

    old = {r["drug_id"]: r for r in archive["rows"]}
    new = {r["drug_id"]: r for r in current["rows"]}
    changes = []
    for key in sorted(old.keys() | new.keys()):
        before, after = old.get(key), new.get(key)
        if before == after:
            continue
        item = before or after
        if before and after:
            parts = [f"{label} {display(k, before[k])} → {display(k, after[k])}"
                     for k, label in fields.items() if before[k] != after[k]]
            message = "，".join(parts)
        else:
            message = "当前报表新增此项" if after else "当前报表未列出此项"
        changes.append(dict(drug_id=key, batch_no=item["batch_no"], drug_name=item["drug_name"], message=message))

    logs_changed = any(archive[k] != current[k] for k in ("fingerprint", "verified", "unsigned", "alerts"))
    integrity = [a for a in current["alerts"] if a["code"] in ("modified", "deleted", "unsigned")]
    return dict(logs_changed=logs_changed, integrity_alerts=integrity, stock_changes=changes)


@bp.get("/admin/stock-audit")
@role_required(["admin"])
def stock_audit():
    return jsonify(data=inspect_logs(local_now().date()))


@bp.get("/admin/stock-audit/daily")
@bp.get("/admin/stock-audit/daily/export")
@role_required(["admin"])
def daily_stock_audit():
    today = local_now().date()
    try:
        day = date.fromisoformat(request.args.get("day", str(today - timedelta(days=1))))
        if day >= today or day == date.min:
            raise ValueError
    except ValueError:
        return jsonify(msg="请选择已结束的业务日期"), 400
    row = StockDailyReport.query.filter_by(day=day).first()
    export = request.path.endswith("/export")
    if not row:
        if export:
            return jsonify(msg="该日日报尚未生成"), 404
        return jsonify(data=dict(day=str(day), available=False))
    if not hmac.compare_digest(report_digest(row).encode(), row.digest.encode()):
        return jsonify(msg="日报签名核验失败，请检查数据和密钥"), 409
    content = json.loads(row.payload)
    current = daily_content(day)
    changed = content != current
    review = compare_archive(content, current)
    content["review"] = review
    content.update(available=True, changed=changed, created_at=format_local_datetime(row.created_at))
    if not export:
        return jsonify(data=content)

    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.title = str(day)
    sheet.append(["药品编号", "名称", "批号", "单位", "期初", "入库", "出库", "调整", "应存", "期末", "差异"])
    for item in content["rows"]:
        sheet.append([item[k] for k in ("drug_id", "drug_name", "batch_no", "unit", "opening_stock",
                                        "inbound", "outbound", "adjustment", "expected", "closing_stock")]
                     + ["缺快照" if item["difference"] is None else item["difference"]])
        for col in (2, 3, 4):
            sheet.cell(sheet.max_row, col).data_type = "s"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    notes = book.create_sheet("核验")
    notes.append(["归档时间", content["created_at"]])
    notes.append(["原始数据复核", "归档后有变化，请复核" if changed else "与归档一致"])
    notes.append(["差异项", content["differences"]])
    notes.append(["快照不足", content["unverified"]])
    notes.append(["日志签名通过", content["verified"]])
    for alert in content["alerts"]:
        notes.append([alert["code"], alert["message"]])
        notes.cell(notes.max_row, 2).data_type = "s"
    if changed:
        changes = book.create_sheet("归档后变化")
        changes.append(["类别", "关联对象", "归档值 → 当前值"])
        for item in review["stock_changes"]:
            changes.append(["库存", f"#{item['drug_id']} {item['drug_name']} 批号 {item['batch_no'] or '未填'}",
                            item["message"]])
        if review["logs_changed"]:
            changes.append(["运营日志", str(day), "日志内容或核验结果有变化"])
            for alert in review["integrity_alerts"]:
                changes.append(["当前核验", alert["code"], alert["message"]])
        changes.column_dimensions["B"].width = 36
        changes.column_dimensions["C"].width = 78
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=f"stock-{day}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
