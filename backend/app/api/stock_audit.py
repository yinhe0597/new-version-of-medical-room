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
    changed = content != daily_content(day)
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
    output = BytesIO()
    book.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name=f"stock-{day}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
