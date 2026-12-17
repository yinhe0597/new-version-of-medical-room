from flask import jsonify

from backend.app.api import bp
from backend.app.services.stock_audit import inspect_logs
from backend.app.services.time_utils import local_now
from backend.app.utils.decorators import role_required


@bp.get("/admin/stock-audit")
@role_required(["admin"])
def stock_audit():
    return jsonify(data=inspect_logs(local_now().date()))
