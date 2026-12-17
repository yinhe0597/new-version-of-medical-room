"""Linux-only MySQL concurrency regression. Start a private, socket-only server."""
from concurrent.futures import ProcessPoolExecutor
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
from backend.app.models import Patient, User, Visit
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
        response = client.post("/api/doctor/visits", headers=headers, json={
            "patient_id": patient_id, "diagnosis": "模拟",
            "items": [dict(drug_id=drug_id, quantity=15, usage="模拟")],
        })
        statuses.append(response.status_code)
    return statuses


def verify(sandbox):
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
        for role in ("nurse", "doctor"):
            user = User(username=role, role=role, real_name=role)
            db.session.add(user)
            db.session.flush()
            token = create_access_token(identity=str(user.id), additional_claims={"ver": user.token_version})
            headers[role] = {"Authorization": "Bearer " + token}
        db.session.commit()
        patient_id = patient.id
        client = app.test_client()
        ids = []
        for index in range(30):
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
        jobs = [pool.submit(worker, sandbox, barrier, headers["doctor"], patient_id, ids) for _ in range(2)]
        pairs = list(zip(*(job.result(timeout=180) for job in jobs), strict=True))
    with app.app_context():
        if Visit.query.count() != len(ids) or any(sorted(pair) != [201, 400] for pair in pairs):
            raise AssertionError((Visit.query.count(), pairs))
    print("PASS: 30 concurrent pairs, one reservation per batch")


def main():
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
            verify(Sandbox(socket))
        finally:
            if server.poll() is None:
                server.terminate()
            server.wait(timeout=60)


if __name__ == "__main__":
    main()
