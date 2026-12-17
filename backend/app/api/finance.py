from flask import request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity
from backend.app import db
from backend.app.api import bp
from backend.app.utils.decorators import role_required
from datetime import datetime, timedelta
from backend.app.services.revenue import revenue_events
from backend.app.services.time_utils import (
    local_naive_to_utc,
    local_now,
    parse_local_datetime,
    utc_naive_to_local,
)

def parse_dt(value, is_end=False):
    return parse_local_datetime(value, is_end=is_end)


@bp.route('/finance/dashboard/summary', methods=['GET'])
@role_required(['admin', 'finance'])
def finance_dashboard_summary():
    """财务看板：聚合指标数据"""
    from datetime import time

    now = local_now()
    today_start = local_naive_to_utc(datetime.combine(now.date(), time.min))
    today_end = today_start + timedelta(days=1)

    month_start = local_naive_to_utc(datetime(now.year, now.month, 1))
    if now.month == 12:
        month_end = local_naive_to_utc(datetime(now.year + 1, 1, 1))
    else:
        month_end = local_naive_to_utc(datetime(now.year, now.month + 1, 1))

    # 上月同期
    prev_month = now.month - 1
    prev_year = now.year
    if prev_month == 0:
        prev_month = 12
        prev_year -= 1
    prev_month_start = local_naive_to_utc(datetime(prev_year, prev_month, 1))

    today_revenue = month_revenue = prev_month_revenue = month_cost = 0.0
    month_visits = set()
    for when, payment, kind, _, amounts in revenue_events(prev_month_start, month_end):
        if when < month_start:
            prev_month_revenue += amounts["total"]
            continue
        if today_start <= when < today_end:
            today_revenue += amounts["total"]
        month_revenue += amounts["total"]
        month_cost += amounts["cost"]
        if kind == "payment":
            month_visits.add(payment.visit_id)
    month_visit_count = len(month_visits)
    month_profit = month_revenue - month_cost

    # 增长率
    if prev_month_revenue > 0:
        growth_rate = round((month_revenue - prev_month_revenue) / prev_month_revenue * 100, 2)
    else:
        growth_rate = 0.0

    return jsonify({
        "data": {
            "today_revenue": round(today_revenue, 2),
            "month_revenue": round(month_revenue, 2),
            "month_cost": round(month_cost, 2),
            "month_profit": round(month_profit, 2),
            "prev_month_revenue": round(prev_month_revenue, 2),
            "growth_rate": growth_rate,
            "month_visit_count": month_visit_count,
        }
    }), 200


@bp.route('/finance/profit-trend', methods=['GET'])
@role_required(['admin', 'finance'])
def finance_profit_trend():
    """近N天营收/成本/利润趋势"""
    days = request.args.get('days', 30, type=int)
    if days < 1:
        days = 1
    if days > 365:
        days = 365

    now = local_now()
    start_date = datetime.combine((now - timedelta(days=days - 1)).date(), datetime.min.time())
    start_utc = local_naive_to_utc(start_date)
    end_utc = local_naive_to_utc(now)

    revenue_by_day = {}
    cost_by_day = {}
    visits_by_day = {}
    for when, payment, kind, _, amounts in revenue_events(start_utc, end_utc):
        day = utc_naive_to_local(when).strftime('%Y-%m-%d')
        revenue_by_day[day] = revenue_by_day.get(day, 0.0) + amounts["total"]
        cost_by_day[day] = cost_by_day.get(day, 0.0) + amounts["cost"]
        if kind == "payment":
            visits_by_day.setdefault(day, set()).add(payment.visit_id)

    trend = []
    for i in range(days):
        d = (start_date + timedelta(days=i)).date()
        day_str = d.strftime('%Y-%m-%d')
        rev = revenue_by_day.get(day_str, 0.0)
        cost = cost_by_day.get(day_str, 0.0)
        trend.append({
            "date": day_str,
            "revenue": round(rev, 2),
            "cost": round(cost, 2),
            "profit": round(rev - cost, 2),
            "visit_count": len(visits_by_day.get(day_str, set())),
        })

    return jsonify({"data": trend}), 200


@bp.route('/finance/revenue/by-type', methods=['GET'])
@role_required(['admin', 'finance'])
def finance_revenue_by_type():
    """按收入类型统计（药品/诊疗/耗材/诊察费）"""
    start_time_str = request.args.get('start_time')
    end_time_str = request.args.get('end_time')
    now = local_now()
    now_utc = local_naive_to_utc(now)

    if start_time_str or end_time_str:
        try:
            start = parse_dt(start_time_str, is_end=False) if start_time_str else None
            end = parse_dt(end_time_str, is_end=True) if end_time_str else None
        except ValueError:
            return jsonify({"msg": "Invalid start_time or end_time"}), 400
        if start is None:
            start = local_naive_to_utc(datetime.combine((now - timedelta(days=30)).date(), datetime.min.time()))
        if end is None:
            end = now_utc
    else:
        start = local_naive_to_utc(datetime.combine((now - timedelta(days=30)).date(), datetime.min.time()))
        end = now_utc

    if start >= end:
        return jsonify({"msg": "Invalid date range"}), 400

    drug_revenue = 0.0
    service_revenue = 0.0
    consumable_revenue = 0.0
    consultation_revenue = 0.0

    for _, _, _, _, breakdown in revenue_events(start, end):
        consultation_revenue += breakdown["consultation"]
        drug_revenue += breakdown["drug"]
        service_revenue += breakdown["service"]
        consumable_revenue += breakdown["consumable"]

    return jsonify({
        "data": {
            "drug_revenue": round(drug_revenue, 2),
            "service_revenue": round(service_revenue, 2),
            "consumable_revenue": round(consumable_revenue, 2),
            "consultation_revenue": round(consultation_revenue, 2),
            "total": round(drug_revenue + service_revenue + consumable_revenue + consultation_revenue, 2),
            "range": {
                "start": utc_naive_to_local(start).strftime("%Y-%m-%d %H:%M:%S"),
                "end": utc_naive_to_local(end - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"),
            }
        }
    }), 200
