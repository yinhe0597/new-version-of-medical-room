"""Deterministic independent checks of physical packaging and midnight balances."""
from datetime import date, datetime, time, timedelta
from random import Random

from backend.app.services.stock_plan import BatchStock, BatchUnavailable, plan_issue


def check_model(seed=20261217):
    rng = Random(seed)
    first = date(2025, 12, 15)
    for step in range(150000):
        day = first + timedelta(days=step % 365)
        if step <= 100000:
            size = rng.choice((6, 10, 12, 16, 20, 24))
            portion = rng.choice([i for i in range(1, size + 1) if size % i == 0])
            sealed, loose = rng.randrange(9), rng.randrange(2 * size)
            expiry = day + timedelta(days=rng.choice((-1, 0, 1, 30))) if step < 100000 else day + timedelta(days=365)
            stock = BatchStock("A", "B", size, portion, sealed * size + loose, sealed, expiry)
        if step >= 100000 and (not sealed or rng.randrange(4) == 0):
            delivery = rng.randint(1, 5)
            stock = stock.receive(delivery)
            sealed += delivery
        else:
            boxes, doses = rng.randrange(4), rng.randint(1, 14)
            # Physically remove whole packs first, then open one at a time.
            left, pieces = sealed - boxes, loose
            while left > 0 and pieces < doses * portion:
                left -= 1
                pieces += size
            pieces -= doses * portion
            allowed = day <= expiry and min(left, pieces) >= 0
            try:
                plan = plan_issue(stock, whole_packs=boxes, portions=doses, today=day)
            except BatchUnavailable:
                if allowed:
                    raise AssertionError((seed, step, stock, boxes, doses, day))
            else:
                if not allowed or plan.opened_packs != sealed - boxes - left:
                    raise AssertionError((seed, step, stock, boxes, doses, day, plan))
                stock, sealed, loose = plan.after, left, pieces
        if (stock.total_units, stock.sealed_packs) != (sealed * size + loose, sealed):
            raise AssertionError((seed, step, stock, sealed, loose))
    print("PASS: 100000 combinations and 50000 sequential operations, seed", seed)


def check_calendar(app):
    """Use an empty disposable database only. Exercise 365 consecutive reporting days."""
    from backend.app import db
    from backend.app.api.nurse import _compute_monthly_report
    from backend.app.models import Drug, InventoryRecord, INVENTORY_OPERATION_DISPENSE, INVENTORY_OPERATION_INBOUND
    from backend.app.services.time_utils import local_naive_to_utc, local_now
    from run_prod import take_daily_snapshot

    with app.app_context():
        if Drug.query.first() or InventoryRecord.query.first():
            raise AssertionError("Expected an empty test database")
        drug = Drug(name="模拟耗材", type=3, price=1, stock=0, status=1)
        db.session.add(drug)
        db.session.flush()
        key = drug.id
        start = local_now().date() - timedelta(days=365)
        expected = {}
        for i in range(365):
            day = start + timedelta(days=i)
            opening = drug.stock
            midnight = local_naive_to_utc(datetime.combine(day, time.min))
            for seconds, qty, operation in [(0, 10, INVENTORY_OPERATION_INBOUND),
                                            (86399, -(i % 9 + 1), INVENTORY_OPERATION_DISPENSE)]:
                db.session.add(InventoryRecord(drug_id=key, old_stock=drug.stock, new_stock=drug.stock + qty,
                                               operation_type=operation, timestamp=midnight + timedelta(seconds=seconds)))
                drug.stock += qty
            db.session.commit()
            expected[day] = (opening, 10, i % 9 + 1, 0, drug.stock)
            if i % 3:
                take_daily_snapshot(app, day)
        db.session.remove()
        for day, balances in expected.items():
            rows, error = _compute_monthly_report(str(day), str(day))
            if error or len(rows) != 1:
                raise AssertionError((day, rows, error))
            actual = tuple(rows[0][k] for k in ("opening_stock", "inbound", "outbound", "adjustment", "closing_stock"))
            if actual != balances:
                raise AssertionError((day, balances, actual))
        print("PASS: 365 daily reconciliations", start, day)


if __name__ == "__main__":
    check_model()
