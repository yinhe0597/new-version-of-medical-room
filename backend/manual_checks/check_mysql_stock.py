"""Linux-only MySQL concurrency regression. Start a private, socket-only server."""
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
import secrets
import subprocess
import time

import pymysql
from flask_jwt_extended import create_access_token
from sqlalchemy.engine import URL

from backend.app import create_app, db
from backend.app.models import DrugStockGroup, InventoryRecord, Patient, Payment, User, Visit
from backend.app.services.time_utils import local_now
from scripts.validate_mysql_alembic import migration_config, run_upgrade


class Sandbox:
    def __init__(self, socket):
        self.socket = socket
        self.key = secrets.token_hex(32)

    def url(self, database):
        return URL.create("mysql+pymysql", username="root", database=database)

    def config(self, url):
        cfg = migration_config(url)
        cfg.SQLALCHEMY_ENGINE_OPTIONS["connect_args"]["unix_socket"] = self.socket
        cfg.MYSQL_UNIX_SOCKET = self.socket
        cfg.JWT_SECRET_KEY = self.key
        cfg.REQUIRE_ALEMBIC_HEAD = True
        cfg.RUNTIME_SCHEMA_SYNC_ENABLED = False
        cfg.PRODUCTION_DATABASE_PREFLIGHT_ENABLED = True
        return cfg


def worker(sandbox, barrier, headers, patient_id, ids):
    app = create_app(sandbox.config(sandbox.url("race")))
    client = app.test_client()
    statuses = []
    for drug_id in ids:
        barrier.wait(timeout=30)
        if patient_id is None:
            response = client.post(f"/api/nurse/visits/{drug_id}/execute", headers=headers, json={})
            statuses.append(response.status_code)
            continue
        response = client.post("/api/doctor/visits", headers=headers, json={
            "patient_id": patient_id, "diagnosis": "模拟",
            "items": [dict(drug_id=drug_id, quantity=15, usage="模拟")],
        })
        statuses.append(response.status_code)
    return statuses


def interrupted_checkout(sandbox, headers, visit_id, crash):
    """Run only in a spawned child backed by the disposable MySQL instance."""
    import os
    from unittest.mock import patch

    app = create_app(sandbox.config(sandbox.url("race")))

    def interrupt(*args):
        db.session.flush()
        if crash:
            os._exit(42)
        db.session.connection().invalidate()
        db.session.execute(db.text("SELECT 1"))

    with patch("backend.app.api.nurse.describe_plans", side_effect=interrupt) as fault:
        response = app.test_client().post(f"/api/nurse/visits/{visit_id}/execute", headers=headers, json={})
        fault.assert_called_once()
        if response.status_code != 500:
            raise AssertionError(response.status_code)


def verify(sandbox, rounds):
    from unittest.mock import patch

    with patch("scripts.validate_mysql_alembic.migration_config", sandbox.config):
        run_upgrade(sandbox, "race")
    app = create_app(sandbox.config(sandbox.url("race")))
    with app.app_context():
        stamp = db.session.execute(db.text("SELECT CAST('2026-12-31 23:59:59.999999' AS DATETIME)")).scalar()
        if str(stamp) != "2026-12-31 23:59:59":
            raise AssertionError(stamp)
        patient = Patient(name="模拟", student_id="T")
        db.session.add(patient)
        headers = {}
        for name in ("nurse", "doctor", "nurse2", "doctor2"):
            role = name.rstrip("2")
            user = User(username=name, role=role, real_name=role)
            db.session.add(user)
            db.session.flush()
            token = create_access_token(identity=str(user.id), additional_claims={"ver": user.token_version})
            headers[name] = {"Authorization": "Bearer " + token}
        db.session.commit()
        patient_id = patient.id
        client = app.test_client()
        ids = []
        for index in range(rounds):
            response = client.post("/api/nurse/inbound", headers=headers["nurse"], json=dict(
                type=1, name="模拟A", batch_no=f"race{index}", pack_specification="10片/盒",
                pack_price=10, purchase_price=5, inbound_quantity=2, retail_enabled=True,
                min_sale_unit="1片", min_sale_price=1.2,
                expiry_date=str(local_now().date() + timedelta(days=50))))
            if response.status_code != 201:
                raise AssertionError(response.json)
            ids.append(response.json["data"]["retail_drug_id"])
    ctx = get_context("spawn")
    with ctx.Manager() as manager, ProcessPoolExecutor(2, mp_context=ctx) as pool:
        barrier = manager.Barrier(2)
        def compete(role, patient, targets, expected):
            jobs = [pool.submit(worker, sandbox, barrier, headers[name], patient, targets)
                    for name in (role, role + "2")]
            for key, *pair in zip(targets, *(job.result(timeout=600) for job in jobs), strict=True):
                if sorted(pair) != expected:
                    raise AssertionError((role, key, pair))

        compete("doctor", patient_id, ids, [201, 400])
        with app.app_context():
            visits = [v.id for v in Visit.query.order_by(Visit.id)]
            if len(visits) != rounds:
                raise AssertionError(len(visits))
        for vid in visits:
            path = f"/api/nurse/visits/{vid}/"
            if client.post(path + "verify", headers=headers["nurse"], json={}).status_code != 200:
                raise AssertionError(("verify", vid))
            with patch("backend.app.api.nurse.describe_plans", side_effect=ValueError("snapshot failed")) as fault:
                result = client.post(path + "execute", headers=headers["nurse"], json={})
                fault.assert_called_once()
                if result.status_code != 400:
                    raise AssertionError(("rollback", vid, result.json))
        for crash in (False, True):
            child = ctx.Process(target=interrupted_checkout, args=(sandbox, headers["nurse"], visits[0], crash))
            child.start()
            child.join(60)
            if child.exitcode != (42 if crash else 0):
                raise AssertionError(("interruption", crash, child.exitcode))
        with app.app_context():
            if (Payment.query.count() or InventoryRecord.query.filter(InventoryRecord.visit_id.isnot(None)).count()
                    or DrugStockGroup.query.filter_by(total_units=20).count() != rounds):
                raise AssertionError("Failed checkout leaked stock or payment")
        compete("nurse", None, visits, [200, 400])
    with app.app_context():
        if (Payment.query.count() != rounds or DrugStockGroup.query.filter_by(total_units=5).count() != rounds
                or InventoryRecord.query.filter_by(base_delta=-15).count() != rounds):
            raise AssertionError("Duplicate issue or payment")
    print(f"PASS: {rounds} doctor pairs, {rounds} rollback checks, {rounds} nurse pairs")


@contextmanager
def private_mysql(calendar=False):
    with TemporaryDirectory(prefix="stock-mysql-", dir="/tmp") as tmp:
        socket = tmp + "/mysql.sock"
        options = ["/usr/sbin/mysqld", "--no-defaults", "--datadir=" + tmp + "/data",
                   "--socket=" + socket, "--pid-file=" + tmp + "/pid", "--tmpdir=" + tmp,
                   "--log-error=" + tmp + "/log", "--skip-networking", "--mysqlx=OFF",
                   "--skip-log-bin", "--secure-file-priv=NULL", "--innodb-buffer-pool-size=128M"]
        subprocess.run(options + ["--initialize-insecure"], check=True)
        server = subprocess.Popen(options)
        try:
            for _ in range(300):
                if server.poll() is not None:
                    raise RuntimeError("Temporary MySQL exited during startup")
                try:
                    connection = pymysql.connect(unix_socket=socket, user="root", autocommit=True)
                    break
                except pymysql.OperationalError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("Temporary MySQL not ready")
            with connection, connection.cursor() as cursor:
                cursor.execute("SELECT @@datadir, @@skip_networking, VERSION(), @@transaction_isolation")
                directory, private, version, isolation = cursor.fetchone()
                if Path(directory).resolve() != Path(tmp) / "data" or not private:
                    raise RuntimeError("Unexpected MySQL target")
                print(version, isolation)
                cursor.execute("CREATE DATABASE race CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
                if calendar:
                    cursor.execute("CREATE DATABASE calendar CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            yield Sandbox(socket)
        finally:
            if server.poll() is None:
                server.terminate()
            server.wait(timeout=60)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--calendar", action="store_true")
    args = parser.parse_args()
    rounds = args.rounds
    if rounds < 1:
        parser.error("--rounds must be positive")
    with private_mysql(args.calendar) as sandbox:
        verify(sandbox, rounds)
        if args.calendar:
            from unittest.mock import patch
            from backend.manual_checks.check_stock_model import check_calendar
            with patch("scripts.validate_mysql_alembic.migration_config", sandbox.config):
                run_upgrade(sandbox, "calendar")
            check_calendar(create_app(sandbox.config(sandbox.url("calendar"))))


if __name__ == "__main__":
    main()
