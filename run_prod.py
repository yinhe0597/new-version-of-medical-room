"""
医务室管理系统 - 生产部署入口
PyInstaller 打包时以此文件为入口点

稳定性增强 (open0.0.7):
  1. 使用 waitress 替代 Flask 开发服务器（生产级 WSGI）
  2. 禁用 Windows Console QuickEdit 模式防止进程冻结
  3. 全局异常兜底 + 崩溃自动重启
  4. 结构化日志增强（带日志轮转）
"""
import os
import sys
import socket
import logging
import logging.handlers
import threading
import traceback
import time as time_module
import ctypes
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv
from werkzeug.exceptions import HTTPException

# ---------------------------------------------------------------------------
# 1. 计算可写 APP_ROOT，并加载外部配置
# ---------------------------------------------------------------------------


def _stable_user_root():
    if sys.platform == 'win32':
        local_app_data = os.environ.get('LOCALAPPDATA', '').strip()
        if local_app_data:
            return Path(local_app_data).expanduser().resolve() / 'MedicalRoom'
        return Path.home().resolve() / 'AppData' / 'Local' / 'MedicalRoom'

    xdg_base = (
        os.environ.get('XDG_DATA_HOME', '').strip()
        or os.environ.get('XDG_STATE_HOME', '').strip()
    )
    if xdg_base:
        return Path(xdg_base).expanduser().resolve() / 'medical-room'
    return Path.home().resolve() / '.local' / 'share' / 'medical-room'


def _resolve_app_root():
    configured_root = os.environ.get('APP_ROOT', '').strip()
    if configured_root:
        return Path(configured_root).expanduser().resolve()

    appimage = os.environ.get('APPIMAGE', '').strip()
    if appimage:
        image_dir = Path(appimage).expanduser().resolve().parent
        if image_dir.is_dir() and os.access(image_dir, os.W_OK):
            return image_dir
        return _stable_user_root()

    if getattr(sys, 'frozen', False):
        executable_dir = Path(sys.executable).resolve().parent
        if executable_dir.is_dir() and os.access(executable_dir, os.W_OK):
            return executable_dir
        return _stable_user_root()
    return Path(__file__).resolve().parent


def _load_external_environment(app_root):
    candidates = []
    configured_env = os.environ.get('MEDICAL_ROOM_ENV_FILE', '').strip()
    if configured_env:
        candidates.append(Path(configured_env).expanduser())

    appimage = os.environ.get('APPIMAGE', '').strip()
    if appimage:
        candidates.append(Path(appimage).expanduser().resolve().parent / '.env')

    candidates.append(Path(app_root) / '.env')
    if getattr(sys, 'frozen', False):
        candidates.append(Path(sys.executable).resolve().parent / '.env')
    candidates.append(Path(__file__).resolve().parent / '.env')

    seen = set()
    for candidate in candidates:
        normalized = str(candidate.resolve())
        if normalized in seen:
            continue
        seen.add(normalized)
        if candidate.is_file():
            load_dotenv(candidate, override=False)
            return normalized
    return None


APP_ROOT = str(_resolve_app_root())

os.environ['APP_ROOT'] = APP_ROOT
ENV_FILE = _load_external_environment(APP_ROOT)

if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

# ---------------------------------------------------------------------------
# 2. 运行时目录（仅在真正启动服务时创建）
# ---------------------------------------------------------------------------
DATA_DIR = os.path.join(APP_ROOT, 'data')
LOGS_DIR = os.path.join(APP_ROOT, 'logs')
BACKUPS_DIR = os.path.join(DATA_DIR, 'backups')
_RUNTIME_INITIALIZED = False


def initialize_runtime():
    global _RUNTIME_INITIALIZED
    if _RUNTIME_INITIALIZED:
        return

    try:
        for directory in (DATA_DIR, LOGS_DIR, BACKUPS_DIR):
            os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f'APP_ROOT is not writable ({APP_ROOT}): {exc}'
        ) from exc

    from backend.runtime_secrets import ensure_runtime_secrets

    ensure_runtime_secrets(DATA_DIR)
    log_file = os.path.join(LOGS_DIR, 'app.log')
    file_handler = logging.handlers.RotatingFileHandler(
        log_file, encoding='utf-8', maxBytes=5 * 1024 * 1024, backupCount=5
    )
    file_handler.setFormatter(
        logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    )
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(
        logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    )
    logging.basicConfig(
        level=logging.INFO,
        handlers=[file_handler, stream_handler],
        force=True,
    )
    _RUNTIME_INITIALIZED = True


def handle_all_exceptions(error):
    """Keep HTTP status semantics while hiding unexpected server details."""
    if isinstance(error, HTTPException):
        return error
    logging.error(
        'Unhandled exception: %s: %s',
        type(error).__name__,
        error,
        exc_info=True,
    )
    return {'msg': '服务器内部错误，请稍后重试'}, 500

# ---------------------------------------------------------------------------
# 2.1 禁用 Windows Console QuickEdit 模式
#     QuickEdit 模式下用户点击控制台窗口会冻结进程，是生产环境
#     "系统自动退出" 最常见的原因
# ---------------------------------------------------------------------------
def disable_quickedit():
    """禁用 Windows 控制台的 QuickEdit 模式，防止点击冻结进程"""
    if sys.platform != 'win32':
        return
    try:
        kernel32 = ctypes.windll.kernel32
        # STD_INPUT_HANDLE = -10
        handle = kernel32.GetStdHandle(ctypes.c_ulong(-10 & 0xFFFFFFFF))
        if handle == -1:
            return
        # 获取当前控制台模式
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return
        # ENABLE_QUICK_EDIT_MODE = 0x0040, ENABLE_INSERT_MODE = 0x0020
        # 关闭 QuickEdit 和 Insert 模式
        new_mode = mode.value & ~0x0040 & ~0x0020
        # ENABLE_EXTENDED_FLAGS = 0x0080 (必须设置才能修改 QuickEdit)
        new_mode |= 0x0080
        kernel32.SetConsoleMode(handle, ctypes.c_ulong(new_mode))
    except Exception:
        pass  # 非 Windows 或权限不足时静默跳过

disable_quickedit()

# ---------------------------------------------------------------------------
# 3. 设置数据库路径（相对于 exe 所在目录）
# ---------------------------------------------------------------------------
DB_PATH = os.path.join(DATA_DIR, 'app.db')
if not os.environ.get('DATABASE_URL'):
    os.environ.setdefault('SQLALCHEMY_DATABASE_URI', 'sqlite:///' + os.path.abspath(DB_PATH))

_configured_database_uri = (
    os.environ.get('DATABASE_URL')
    or os.environ.get('SQLALCHEMY_DATABASE_URI', '')
)
USING_EXTERNAL_DATABASE = not _configured_database_uri.lower().startswith('sqlite')


def _safe_database_log_target(uri):
    """Render a useful database target without exposing credentials."""
    try:
        from sqlalchemy.engine import make_url

        return make_url(uri).render_as_string(hide_password=True)
    except Exception:
        return '<invalid database URL>'


if USING_EXTERNAL_DATABASE:
    # Production must never mutate an external schema implicitly. The database
    # is checked before startup and must be upgraded by the dedicated migrator.
    os.environ.setdefault('REQUIRE_ALEMBIC_HEAD', '1')
    os.environ.setdefault('RUNTIME_SCHEMA_SYNC_ENABLED', '0')
    os.environ.setdefault('PRODUCTION_DATABASE_PREFLIGHT_ENABLED', '1')

# ---------------------------------------------------------------------------
# 5. 获取本机局域网 IP
# ---------------------------------------------------------------------------
def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'

def take_daily_snapshot(flask_app, snapshot_date=None):
    """Save the opening stock at local midnight for the current date."""
    from collections import Counter
    from datetime import datetime, time
    from backend.app import db
    from backend.app.models import (
        DailyStockSnapshot, Drug, DrugStockGroup, InventoryRecord, INVENTORY_OPERATION_DISPENSE,
    )
    from backend.app.services.time_utils import local_naive_to_utc, local_now

    with flask_app.app_context():
        today = snapshot_date or local_now().date()
        boundary = local_naive_to_utc(datetime.combine(today, time.min))
        existing = db.select(DailyStockSnapshot.drug_id).where(
            DailyStockSnapshot.date == today, DailyStockSnapshot.drug_id.isnot(None)
        )
        drugs = Drug.query.filter(Drug.status == 1, ~Drug.id.in_(existing)).all()
        if not drugs:
            return

        # 调度器持有库存写锁。只回滚当前可见的流水，避免同秒稍后提交的流水被重复回算。
        groups = DrugStockGroup.query.all()
        totals = {g.retail_drug_id or g.pack_drug_id: g.total_units for g in groups}
        packs = {g.retail_drug_id: g.pack_drug_id for g in groups if g.retail_drug_id}
        factors = {g.retail_drug_id or g.pack_drug_id:
                   g.retail_amount if g.retail_drug_id else g.pack_amount for g in groups}
        changes, units = Counter(), Counter()
        for record in InventoryRecord.query.filter(InventoryRecord.timestamp >= boundary):
            key = record.drug_id
            delta = (record.new_stock or 0) - (record.old_stock or 0)
            changes[key] += delta
            if key in totals:
                units[key] += (record.base_delta if record.base_delta is not None
                               else delta * factors[key])
            # 发药只写主规格流水，盘库、借还、退供另有整装流水。
            if key in packs and record.operation_type == INVENTORY_OPERATION_DISPENSE:
                changes[packs[key]] += record.sealed_delta or 0
        for drug in drugs:
            db.session.add(DailyStockSnapshot(
                base_units=totals[drug.id] - units[drug.id] if drug.id in totals else None,
                drug_id=drug.id,
                date=today,
                stock=(drug.stock or 0) - changes[drug.id],
                created_at=boundary,
            ))
        count = len(drugs)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        logging.info(f'Daily snapshot saved: {count} drugs for {today}')


def snapshot_scheduler(flask_app):
    """后台线程：每天0点执行快照"""
    from backend.app.services.time_utils import local_now
    from backend.app.services.stock_lock import StockMutationBusy, stock_mutation_guard

    while True:
        now = local_now()
        tomorrow = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        seconds_until_midnight = (tomorrow - now).total_seconds()

        logging.info(f'Snapshot scheduler: next snapshot in {seconds_until_midnight:.0f} seconds')
        time_module.sleep(max(seconds_until_midnight - 1, 0))

        while True:
            try:
                with flask_app.app_context():
                    with stock_mutation_guard():
                        remaining = (tomorrow - local_now()).total_seconds()
                        if remaining > 0:
                            time_module.sleep(remaining)
                        take_daily_snapshot(flask_app, snapshot_date=tomorrow.date())
                break
            except StockMutationBusy:
                logging.warning(
                    'Snapshot delayed because the stock mutation lock stayed busy; retrying'
                )
            except Exception:
                logging.exception('Snapshot failed; retrying')
            time_module.sleep(30)


def _start_daily_snapshot_scheduler(app):
    if not app.config.get("SCHEDULER_ENABLED", True):
        logging.info("Daily snapshot scheduler disabled.")
        return None
    snapshot_thread = threading.Thread(
        target=snapshot_scheduler,
        args=(app,),
        daemon=True,
    )
    snapshot_thread.start()
    logging.info("Daily snapshot scheduler started.")
    return snapshot_thread


def _resolve_server_port():
    """解析监听端口，支持 SERVER_PORT 环境变量覆盖默认值 5000。"""
    raw_port = os.environ.get('SERVER_PORT', '').strip()
    if not raw_port:
        return 5000
    try:
        port = int(raw_port)
    except ValueError:
        raise RuntimeError(
            f'SERVER_PORT must be an integer between 1 and 65535, got: {raw_port!r}'
        )
    if not (1 <= port <= 65535):
        raise RuntimeError(
            f'SERVER_PORT must be between 1 and 65535, got: {port}'
        )
    return port


def start_server():
    """启动服务器（可被外层重启循环调用）"""
    from backend.app import create_app, db

    PORT = _resolve_server_port()
    bind_host = os.environ.get('SERVER_HOST', '127.0.0.1')
    trust_proxy = os.environ.get('TRUST_PROXY_HEADERS') == '1'
    if trust_proxy and bind_host not in ('127.0.0.1', '::1', 'localhost'):
        logging.warning(
            'TRUST_PROXY_HEADERS=1 while SERVER_HOST=%s: clients can spoof '
            'X-Forwarded-For; keep the app bound to loopback behind the proxy',
            bind_host,
        )

    logging.info(f'APP_ROOT: {APP_ROOT}')
    using_external_database = USING_EXTERNAL_DATABASE
    logging.info('Database: %s', _safe_database_log_target(_configured_database_uri))

    if using_external_database:
        from backend.config import Config
        from backend.production_cli import ensure_configured_database_ready

        if Config.PRODUCTION_DATABASE_PREFLIGHT_ENABLED:
            logging.info('Running read-only production database preflight...')
            ensure_configured_database_ready(log_report=True)

    # 创建 Flask 应用（此时会初始化数据库表、检查并兼容旧表结构）
    logging.info('Creating Flask application...')
    app = create_app()
    logging.info('Flask application created successfully.')

    # 注册全局异常处理器，防止未捕获异常导致 500 空响应
    app.register_error_handler(Exception, handle_all_exceptions)

    if app.config.get("BOOTSTRAP_USERS_ENABLED", True):
        from backend.app.services.bootstrap import add_missing_bootstrap_users

        with app.app_context():
            logging.info('Ensuring default users exist...')
            created_users, bootstrap_password = add_missing_bootstrap_users()
            db.session.commit()
            if created_users:
                logging.warning('Created bootstrap users: %s. Change their passwords immediately.', ', '.join(created_users))
                print(f'  首次启动临时密码: {bootstrap_password}')
            logging.info('Default user initialization completed.')
    else:
        logging.info('Bootstrap user initialization disabled.')

    # Only the midnight scheduler may create a daily opening snapshot. Creating
    # one during a daytime restart would record a partial day as its opening.
    _start_daily_snapshot_scheduler(app)

    local_ip = get_local_ip()

    print('')
    print('=' * 60)
    print('    医务室诊疗管理系统 open0.1.1')
    print('=' * 60)
    print(f'  本机访问:   http://127.0.0.1:{PORT}')
    if bind_host in ('0.0.0.0', '::'):
        print(f'  局域网访问: http://{local_ip}:{PORT}（生产环境请通过 HTTPS 反向代理）')
    database_label = '外部数据库（环境变量配置）' if using_external_database else os.path.abspath(DB_PATH)
    print(f'  数据库位置: {database_label}')
    print('=' * 60)
    if sys.platform == 'win32':
        print('  [!] 请勿点击本窗口内部（会导致系统暂停）')
        print('  [!] 关闭本窗口将停止系统运行')
    else:
        print('  提示: Ctrl+C 停止系统运行')
        print('  提示: 后台运行请使用 run.sh start')
    print('=' * 60)
    print('')

    # 使用 waitress 生产级 WSGI 服务器替代 Flask 开发服务器
    # waitress 特性：多线程、稳定、不会因单个请求异常而崩溃
    try:
        from waitress import serve
    except ImportError as error:
        raise RuntimeError(
            'waitress is required for production startup; reinstall backend dependencies'
        ) from error
    logging.info(f'Starting waitress server on {bind_host}:{PORT}')
    serve(app, host=bind_host, port=PORT, threads=4,
          channel_timeout=120, recv_bytes=65536,
          url_scheme='http',
          # waitress 3 strips X-Forwarded-* by default; the loopback-only
          # listener is reached solely through the local reverse proxy
          clear_untrusted_proxy_headers=not trust_proxy)


def main(argv=None):
    from backend.production_cli import (
        ProductionDatabaseBlocked,
        ProductionDatabaseUnavailable,
        execute_cli,
    )

    requested_args = list(sys.argv[1:] if argv is None else argv)
    if '-h' in requested_args or '--help' in requested_args:
        return execute_cli(requested_args)

    try:
        initialize_runtime()
        command_status = execute_cli(requested_args)
    except RuntimeError as error:
        logging.error("Production command failed: %s", error)
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if command_status is not None:
        return command_status

    MAX_RESTART_ATTEMPTS = 5
    RESTART_COOLDOWN = 3  # 重启间隔（秒）
    restart_count = 0

    while restart_count < MAX_RESTART_ATTEMPTS:
        try:
            start_server()
            # 正常退出（如 Ctrl+C）
            logging.info('Server stopped normally.')
            break
        except KeyboardInterrupt:
            logging.info('Server stopped by user (Ctrl+C).')
            break
        except SystemExit as error:
            exit_code = error.code
            if exit_code is None or exit_code == 0:
                logging.info('Server received a successful SystemExit.')
                break
            logging.error('Server received a failing SystemExit: %r', exit_code)
            return exit_code if isinstance(exit_code, int) else 1
        except ProductionDatabaseUnavailable as error:
            restart_count += 1
            logging.warning(
                "Production database is temporarily unavailable "
                "(attempt %s/%s): %s",
                restart_count,
                MAX_RESTART_ATTEMPTS,
                error,
            )
            if restart_count < MAX_RESTART_ATTEMPTS:
                logging.info(
                    "Retrying database preflight in %s seconds...",
                    RESTART_COOLDOWN,
                )
                time_module.sleep(RESTART_COOLDOWN)
            else:
                logging.error(
                    "Production database remained unavailable after %s attempts.",
                    MAX_RESTART_ATTEMPTS,
                )
                print(f"ERROR: {error}", file=sys.stderr)
                return 2
        except ProductionDatabaseBlocked as error:
            logging.error('Production database preflight blocked startup: %s', error)
            print(f"ERROR: {error}", file=sys.stderr)
            return 2
        except Exception as e:
            restart_count += 1
            logging.error(f'Server crashed (attempt {restart_count}/{MAX_RESTART_ATTEMPTS}): {e}')
            logging.error(traceback.format_exc())
            if restart_count < MAX_RESTART_ATTEMPTS:
                logging.info(f'Auto-restarting in {RESTART_COOLDOWN} seconds...')
                time_module.sleep(RESTART_COOLDOWN)
            else:
                logging.error('Max restart attempts reached. Server will not restart.')
                print(f"\n服务器多次崩溃，已停止自动重启。请检查 logs/app.log 获取详情。", file=sys.stderr)
                if sys.stdin.isatty():
                    try:
                        input("按 Enter 键退出...")
                    except EOFError:
                        pass
                return 2

    logging.info('Application exited.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
