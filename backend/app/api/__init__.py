from flask import Blueprint

bp = Blueprint('api', __name__)

from backend.app.api import routes, auth, doctor, nurse, admin, finance, returns, stock_audit
