import os
import sys
import json
import logging
import asyncio
import glob
import time
import threading
import secrets
import hashlib
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional, List, Dict
import ipaddress
import uvicorn
from fastapi import (
    FastAPI,
    Depends,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)           
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, HTMLResponse, FileResponse
from starlette.middleware.sessions import SessionMiddleware
from pydantic import BaseModel

# 路径策略：
# - 开发态：配置在 app 目录，输出在项目根目录
# - onefile 冻结态：配置与输出都在 exe 同目录，静态资源走 _MEIPASS
def resolve_outputs_root(root: Path) -> Path:
    """避免用户把 exe 放在 outputs 目录里时生成 outputs/outputs。"""
    return root if root.name.lower() == "outputs" else root / "outputs"


if getattr(sys, "frozen", False):
    bundle_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    app_dir = bundle_root / "app" if (bundle_root / "app").exists() else bundle_root
    runtime_root = Path(sys.executable).resolve().parent
    config_root = runtime_root
    outputs_root = resolve_outputs_root(runtime_root)
else:
    app_dir = Path(__file__).resolve().parent
    runtime_root = app_dir.parent
    config_root = app_dir
    outputs_root = resolve_outputs_root(runtime_root)

current_dir = str(app_dir)
BASE_DIR = str(runtime_root)
CONFIG_ROOT = str(config_root)
OUTPUTS_DIR = str(outputs_root)

if str(app_dir) not in sys.path:
    sys.path.append(str(app_dir))
if str(runtime_root) not in sys.path:
    sys.path.append(str(runtime_root))

import main
from task_manager import TaskManager, QueueFullError
from https_support import ensure_https_certificate, resolve_https_settings

# 配置日志
logging.basicConfig(level=logging.INFO)
logging.getLogger("uvicorn").setLevel(logging.WARNING)
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
SECURITY_LOG = logging.getLogger("security")

# 简单安全配置文件
SECURITY_CONFIG_FILE = os.path.join(CONFIG_ROOT, "security_config.json")

# 初始化 TaskManager
MAX_CONCURRENT_TASKS = 3
MAX_QUEUE_SIZE = 5
task_manager = TaskManager(
    outputs_root=OUTPUTS_DIR,
    max_concurrent=MAX_CONCURRENT_TASKS,
    max_queue=MAX_QUEUE_SIZE,
)

# 用户数据文件
USERS_DB_FILE = os.path.join(CONFIG_ROOT, "users.json")
LOCAL_ADMIN_NAME = "local_admin"  # 虚拟内网管理员账号
DEFAULT_ADMIN_USERNAME = os.environ.get("CERT_DEFAULT_ADMIN_USERNAME", "Administrator")
DEFAULT_ADMIN_PASSWORD = os.environ.get("CERT_DEFAULT_ADMIN_PASSWORD", "123")


def is_internal_ip(ip_str: str) -> bool:
    """检查 IP 是否为内网 IP"""
    try:
        ip = ipaddress.ip_address(ip_str)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


# 密码哈希参数（便于未来切到 MySQL 也能共用）
HASH_ALGO = "sha256"
HASH_ITERATIONS = 48000
SALT_BYTES = 16

# 登录防爆破
LOGIN_LIMIT_WINDOW = 600  # 秒
LOGIN_LIMIT_ATTEMPTS = 5
_login_attempts: Dict[str, List[float]] = {}
_user_lock = threading.Lock()


def load_security_config():
    """
    从本地文件读取安全配置；若不存在则创建并写入随机 secret。
    配置格式示例：
    {
      "session_secret": "...",
      "allowed_origins": ["*"],
      "https_only": false
    }
    """
    cfg_path = Path(SECURITY_CONFIG_FILE)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    default_cfg = {
        "session_secret": secrets.token_hex(32),
        "allowed_origins": ["*"],
        "https_only": False,
    }

    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(cfg, dict):
                raise ValueError("config is not dict")
            # Fill missing fields and persist once to keep session_secret stable.
            changed = False
            if "session_secret" not in cfg or not cfg.get("session_secret"):
                cfg["session_secret"] = secrets.token_hex(32)
                changed = True
            if "allowed_origins" not in cfg:
                cfg["allowed_origins"] = ["*"]
                changed = True
            if "https_only" not in cfg:
                cfg["https_only"] = False
                changed = True
            if changed:
                cfg_path.write_text(
                    json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            return cfg
        except Exception as e:
            logging.error(f"读取安全配置失败，使用默认并覆盖: {e}")

    # 创建默认配置
    cfg_path.write_text(
        json.dumps(default_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logging.warning(
        f"已生成 {SECURITY_CONFIG_FILE}，可按需修改 session_secret/allowed_origins/https_only。"
    )
    return default_cfg


SECURITY_CFG = load_security_config()
STATIC_DIR = app_dir / "static"


class ConnectionManager:
    def __init__(self):
        # 存储格式: {username: [websocket1, websocket2, ...]}
        self.user_connections: Dict[str, List[WebSocket]] = {}

    async def connect(self, websocket: WebSocket, username: str):
        await websocket.accept()
        if username not in self.user_connections:
            self.user_connections[username] = []
        self.user_connections[username].append(websocket)

    def disconnect(self, websocket: WebSocket, username: str):
        if username in self.user_connections:
            if websocket in self.user_connections[username]:
                self.user_connections[username].remove(websocket)
            if not self.user_connections[username]:
                del self.user_connections[username]

    async def send_personal_json(self, data: dict, username: str):
        """发送 JSON 给特定用户"""
        if username in self.user_connections:
            for connection in self.user_connections[username]:
                try:
                    await connection.send_json(data)
                except Exception:
                    pass

    async def broadcast_json(self, data: dict):
        """广播 JSON 给所有人 (谨慎使用)"""
        for user_conns in self.user_connections.values():
            for connection in user_conns:
                try:
                    await connection.send_json(data)
                except Exception:
                    pass


# --- ConnectionManager Done ---


def _hash_password(password: str, salt: Optional[str] = None):
    if not salt:
        salt = secrets.token_hex(SALT_BYTES)
    pwd_hash = hashlib.pbkdf2_hmac(
        HASH_ALGO, password.encode("utf-8"), salt.encode("utf-8"), HASH_ITERATIONS
    ).hex()
    return salt, pwd_hash


def _verify_password(password: str, salt: str, pwd_hash: str) -> bool:
    try:
        test_hash = hashlib.pbkdf2_hmac(
            HASH_ALGO, password.encode("utf-8"), salt.encode("utf-8"), HASH_ITERATIONS
        ).hex()
        return secrets.compare_digest(test_hash, pwd_hash)
    except Exception:
        return False


def _read_users_raw():
    if not os.path.exists(USERS_DB_FILE):
        return {"users": []}
    try:
        with open(USERS_DB_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {"users": []}
    except Exception as e:
        logging.error(f"读取用户文件失败: {e}")
        return {"users": []}


def _write_users_raw(data: Dict):
    os.makedirs(os.path.dirname(USERS_DB_FILE), exist_ok=True)
    with open(USERS_DB_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_users() -> Dict[str, Dict]:
    """
    返回 {username: user_obj}
    user_obj: {username, password_hash, salt, role, created_at, updated_at}
    兼容旧版 {username: password} 结构，自动迁移为哈希存储。
    """
    raw = _read_users_raw()
    users = {}
    changed = False

    # 旧格式：{ "张三": "password" }
    if isinstance(raw, dict) and "users" not in raw:
        for name, pwd in raw.items():
            salt, pwd_hash = _hash_password(str(pwd))
            users[name] = {
                "username": name,
                "password_hash": pwd_hash,
                "salt": salt,
                "role": "user",
                "created_at": datetime.utcnow().isoformat(),
                "updated_at": datetime.utcnow().isoformat(),
            }
            changed = True
    else:
        for item in raw.get("users", []):
            if not item:
                continue
            username = item.get("username")
            pwd_hash = item.get("password_hash")
            salt = item.get("salt")
            if not username or not pwd_hash or not salt:
                continue
            users[username] = {
                "username": username,
                "password_hash": pwd_hash,
                "salt": salt,
                "role": item.get("role", "user"),
                "created_at": item.get("created_at") or datetime.utcnow().isoformat(),
                "updated_at": item.get("updated_at") or datetime.utcnow().isoformat(),
            }

    if changed:
        save_users(users)
    return users


def save_users(users: Dict[str, Dict]):
    data = {"users": list(users.values())}
    _write_users_raw(data)


def ensure_admin_user(users: Dict[str, Dict]) -> Dict[str, Dict]:
    default_admin = users.get(DEFAULT_ADMIN_USERNAME)
    if default_admin:
        if default_admin.get("role") != "admin":
            default_admin["role"] = "admin"
            default_admin["updated_at"] = datetime.utcnow().isoformat()
            save_users(users)
        return users

    # 创建默认 Administrator/123；仅在账号缺失时补齐，避免重启覆盖用户后续修改的密码。
    now = datetime.utcnow().isoformat()
    salt, pwd_hash = _hash_password(DEFAULT_ADMIN_PASSWORD)
    users[DEFAULT_ADMIN_USERNAME] = {
        "username": DEFAULT_ADMIN_USERNAME,
        "password_hash": pwd_hash,
        "salt": salt,
        "role": "admin",
        "created_at": now,
        "updated_at": now,
    }
    save_users(users)
    SECURITY_LOG.warning(
        "默认管理员 %s/%s 已创建，请尽快修改密码！",
        DEFAULT_ADMIN_USERNAME,
        DEFAULT_ADMIN_PASSWORD,
    )
    return users


USERS_DB = ensure_admin_user(load_users())

# --- 登录防爆破 ---


def _clean_attempts(now: float, ip: str):
    window_start = now - LOGIN_LIMIT_WINDOW
    attempts = _login_attempts.get(ip, [])
    _login_attempts[ip] = [t for t in attempts if t >= window_start]


def check_login_rate_limit(ip: str):
    now = time.time()
    with _user_lock:
        _clean_attempts(now, ip)
        if len(_login_attempts.get(ip, [])) >= LOGIN_LIMIT_ATTEMPTS:
            raise HTTPException(status_code=429, detail="尝试过于频繁，请稍后再试")


def record_login_attempt(ip: str, success: bool):
    now = time.time()
    with _user_lock:
        _clean_attempts(now, ip)
        _login_attempts.setdefault(ip, []).append(now)
        # 成功可选择清零
        if success:
            _login_attempts[ip] = []


app = FastAPI(title="证书查询服务 (多用户版)")

manager = ConnectionManager()
# 注意：task_manager 是同步调用，而 broadcast 是异步。
# 我们需要在 task_manager 中正确处理异步调用，或者在这里做一个桥接。
# 下面会修改 task_manager 以支持回调。

# 临时 helper


def import_asyncio_run(coro):
    try:
        loop = asyncio.get_running_loop()
        if loop.is_running():
            asyncio.create_task(coro)
        else:
            asyncio.run(coro)
    except RuntimeError:
        # 这是一个 hack，实际因为 task_manager 是在 threadpool 中运行，
        # 所以它没有 event loop。我们需要一个线程安全的 queue 或者 run_coroutine_threadsafe
        pass


# 更好的做法是：task_manager.py 中不直接 await，而是 callback。
# server.py 中定义 callback，使用 asyncio.run_coroutine_threadsafe 投递到主循环

loop = None  # Will be set on startup


@app.on_event("startup")
async def startup_event():
    global loop
    loop = asyncio.get_running_loop()

    def log_bridge(msg, username):
        # 这是一个在线程池中运行的回调
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(
                manager.send_personal_json({"type": "log", "data": msg}, username), loop
            )

    def event_bridge(evt_type, data, username):
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(
                manager.send_personal_json({"type": evt_type, "data": data}, username),
                loop,
            )

    task_manager.set_global_logger_callback(log_bridge)
    task_manager.set_global_event_callback(event_bridge)

    # 首次运行时补齐用户配置文件
    try:
        load_user_configs()
    except Exception:
        pass

    start_background_scheduler()


# 从配置文件获取固定密钥（不存在时自动生成并写入）
SECRET_KEY = SECURITY_CFG.get("session_secret") or secrets.token_hex(32)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    max_age=86400,  # 24小时有效（下方滑动刷新）
    same_site="lax",
    https_only=bool(SECURITY_CFG.get("https_only", False)),  # 可在配置中改为 True
)


@app.middleware("http")
async def refresh_session_expiry(request: Request, call_next):
    """
    滑动过期策略：只要用户在活动，就在每次请求时轻微修改 session，
    让 SessionMiddleware 重新下发 Set-Cookie，避免活跃任务因 cookie 过期而掉线。
    """
    if "session" in request.scope and request.session.get("user"):
        # 写入一个轻量字段触发“已修改”标记
        request.session["_last_seen"] = int(time.time())
    response = await call_next(request)
    return response


allowed_origins_cfg = SECURITY_CFG.get("allowed_origins", ["*"])
if isinstance(allowed_origins_cfg, str):
    allowed_origins = [o.strip() for o in allowed_origins_cfg.split(",") if o.strip()]
elif isinstance(allowed_origins_cfg, list):
    allowed_origins = allowed_origins_cfg
else:
    allowed_origins = ["*"]

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- Pydantic Models ---


class LoginRequest(BaseModel):
    username: str
    password: str


class QueryRequest(BaseModel):
    app_id: Optional[str] = None
    app_secret: Optional[str] = None
    app_token: Optional[str] = None
    table_id: Optional[str] = None
    query_mode: str = "all"  # "all" or "count"
    query_count: Optional[int] = 5
    auto_update: bool = True
    concurrent_workers: Optional[int] = 3


class BatchQueryRequest(BaseModel):
    people: List[Dict[str, str]]


class UserCreateRequest(BaseModel):
    username: str
    password: str
    role: str = "user"


class UserUpdateRequest(BaseModel):
    password: Optional[str] = None
    role: Optional[str] = None
    new_username: Optional[str] = None


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


# --- Dependencies ---


def get_current_user(request: Request):
    """获取当前登录用户，如果未登录则抛出 401"""
    user = request.session.get("user")

    # 检查内网免登录
    if not user:
        client_ip = request.client.host if request.client else "unknown"
        if is_internal_ip(client_ip):
            return LOCAL_ADMIN_NAME

    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if user not in USERS_DB:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def get_user_record(username: str) -> Optional[Dict]:
    """获取用户记录，支持虚拟管理员"""
    if username == LOCAL_ADMIN_NAME:
        return {
            "username": LOCAL_ADMIN_NAME,
            "role": "admin",
            "created_at": "system",
            "salt": "",
            "password_hash": "",
        }
    return USERS_DB.get(username)


def require_admin(current_user: str = Depends(get_current_user)):
    user = get_user_record(current_user)
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return current_user


def audit_log(action: str, username: str, detail: str = ""):
    SECURITY_LOG.info(f"[{action}] user={username} detail={detail}")


def create_user(username: str, password: str, role: str = "user"):
    global USERS_DB
    with _user_lock:
        if username in USERS_DB:
            raise HTTPException(status_code=400, detail="用户已存在")
        salt, pwd_hash = _hash_password(password)
        now = datetime.utcnow().isoformat()
        USERS_DB[username] = {
            "username": username,
            "password_hash": pwd_hash,
            "salt": salt,
            "role": role or "user",
            "created_at": now,
            "updated_at": now,
        }
        save_users(USERS_DB)
    audit_log("user_create", username, f"role={role}")
    return USERS_DB[username]


def update_user(username: str, payload: UserUpdateRequest):
    global USERS_DB
    with _user_lock:
        user = USERS_DB.get(username)
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")

        target_username = payload.new_username or username
        if target_username != username and target_username in USERS_DB:
            raise HTTPException(status_code=400, detail="新用户名已存在")

        if payload.password:
            salt, pwd_hash = _hash_password(payload.password)
            user["salt"] = salt
            user["password_hash"] = pwd_hash
        if payload.role:
            user["role"] = payload.role

        if target_username != username:
            USERS_DB[target_username] = user
            del USERS_DB[username]

        user["updated_at"] = datetime.utcnow().isoformat()
        save_users(USERS_DB)
    audit_log("user_update", target_username, "profile updated")
    return USERS_DB[target_username]


def delete_user(username: str, acting_user: str):
    global USERS_DB
    if username == acting_user:
        raise HTTPException(status_code=400, detail="不能删除自己")
    with _user_lock:
        user = USERS_DB.get(username)
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")
        if user.get("role") == "admin":
            admin_count = sum(1 for u in USERS_DB.values() if u.get("role") == "admin")
            if admin_count <= 1:
                raise HTTPException(status_code=400, detail="至少保留一名管理员")
        del USERS_DB[username]
        save_users(USERS_DB)
    audit_log("user_delete", username)


def change_password(username: str, old_password: str, new_password: str):
    global USERS_DB
    with _user_lock:
        user = USERS_DB.get(username)
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")
        if not _verify_password(old_password, user["salt"], user["password_hash"]):
            raise HTTPException(status_code=400, detail="原密码不正确")
        salt, pwd_hash = _hash_password(new_password)
        user["salt"] = salt
        user["password_hash"] = pwd_hash
        user["updated_at"] = datetime.utcnow().isoformat()
        save_users(USERS_DB)
    audit_log("password_change", username)
    return True


# --- Routes: Auth ---


@app.post("/api/login")
async def login(request: Request, login_data: LoginRequest):
    """登录接口"""
    username = login_data.username
    password = login_data.password
    client_ip = request.client.host if request.client else "unknown"

    check_login_rate_limit(client_ip)

    user = get_user_record(username)
    if user and _verify_password(password, user["salt"], user["password_hash"]):
        request.session["user"] = username
        audit_log("login_success", username, f"ip={client_ip}")
        record_login_attempt(client_ip, True)
        return {
            "status": "ok",
            "message": "Login successful",
            "user": username,
            "role": user.get("role", "user"),
        }
    record_login_attempt(client_ip, False)
    audit_log("login_fail", username, f"ip={client_ip}")
    raise HTTPException(status_code=401, detail="姓名或工号错误，请核实后重试")


@app.post("/api/logout")
async def logout(request: Request):
    """退出登录"""
    user = request.session.get("user")
    request.session.clear()
    if user:
        audit_log("logout", user)
    return {"status": "ok", "message": "Logged out"}


@app.get("/api/me")
async def get_me(request: Request):
    """获取当前用户信息，未登录时返回 authenticated=false。"""
    user = request.session.get("user")

    if not user:
        client_ip = request.client.host if request.client else "unknown"
        if is_internal_ip(client_ip):
            user = LOCAL_ADMIN_NAME

    if user and get_user_record(user):
        return {"authenticated": True, "user": user, "name": user}

    return {"authenticated": False, "user": None, "name": None}


@app.get("/api/users")
async def list_users(admin: str = Depends(require_admin)):
    """管理员获取用户列表（不返回密码哈希）"""
    return [
        {
            "username": u["username"],
            "role": u.get("role", "user"),
            "created_at": u.get("created_at"),
            "updated_at": u.get("updated_at"),
        }
        for u in USERS_DB.values()
    ]


@app.post("/api/users")
async def create_user_api(body: UserCreateRequest, admin: str = Depends(require_admin)):
    user = create_user(body.username, body.password, body.role)
    return {
        "username": user["username"],
        "role": user["role"],
        "created_at": user["created_at"],
    }


@app.put("/api/users/{username}")
async def update_user_api(
    username: str, body: UserUpdateRequest, admin: str = Depends(require_admin)
):
    user = update_user(username, body)
    return {
        "username": user["username"],
        "role": user["role"],
        "updated_at": user["updated_at"],
    }


@app.delete("/api/users/{username}")
async def delete_user_api(username: str, admin: str = Depends(require_admin)):
    delete_user(username, admin)
    return {"status": "ok"}


@app.post("/api/change-password")
async def change_password_api(
    body: ChangePasswordRequest, current: str = Depends(get_current_user)
):
    change_password(current, body.old_password, body.new_password)
    # 让当前会话延续，前端可自行决定是否强制重新登录
    return {"status": "ok", "message": "密码已更新"}


@app.websocket("/ws/status")
async def websocket_endpoint(websocket: WebSocket):
    # 从 Session 获取用户信息
    username = websocket.session.get("user")
    if not username:
        client_ip = websocket.client.host if websocket.client else "unknown"
        if is_internal_ip(client_ip):
            username = LOCAL_ADMIN_NAME

    if not username:
        await websocket.close(code=1008)  # Policy Violation
        return

    await manager.connect(websocket, username)
    try:
        while True:
            # 保持连接，接收心跳或其他指令
            data = await websocket.receive_text()
            # 可以处理 ping/pong
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        manager.disconnect(websocket, username)
    except Exception:
        manager.disconnect(websocket, username)


# --- Routes: Tasks ---


def execute_query_task(
    user_data_dir, screenshots_dir, result_dir, logger, progress_callback=None, **params
):
    """任务执行包装函数"""
    # 参数映射：前端使用 query_mode (all/count)，后端使用 query_all (bool)
    query_mode = str(params.pop("query_mode", "all") or "all").lower()
    if query_mode not in {"all", "count"}:
        query_mode = "all"
    query_all = query_mode == "all"

    # 提取其他参数
    query_count = params.pop("query_count", None)
    if query_all:
        query_count = None  # 确保查询全部模式下忽略前端传来的默认数值
    else:
        try:
            query_count = int(query_count)
        except (TypeError, ValueError):
            query_count = 5

    logger(
        "查询模式: 全部人员"
        if query_all
        else f"查询模式: 指定数量 {query_count} 人"
    )
    auto_update = params.pop("auto_update", True)
    concurrent_workers = params.pop("concurrent_workers", 3)

    return main.run_certificate_query(
        app_id=params.get("app_id"),
        app_secret=params.get("app_secret"),
        app_token=params.get("app_token"),
        table_id=params.get("table_id"),
        query_all=query_all,
        query_count=query_count,
        auto_update_feishu=auto_update,
        concurrent_workers=concurrent_workers,
        user_data_dir=user_data_dir,
        screenshots_dir=screenshots_dir,
        result_dir=result_dir,
        logger=logger,
        progress_callback=progress_callback,
    )


def execute_batch_task(
    user_data_dir,
    screenshots_dir,
    result_dir,
    logger,
    progress_callback=None,
    people_list=None,
):
    """批量任务执行包装函数"""
    # 初始化 CertificateQuery 并运行
    # 注意：run_batch_memory 目前不需要 result_dir，因为它是内存操作。
    # 但为了接口一致性我们还是传给构造函数。
    from main import CertificateQuery

    cq = CertificateQuery(
        user_data_dir=user_data_dir, screenshots_dir=screenshots_dir, logger=logger
    )
    return cq.run_batch_memory(people_list)


SCHEDULER_OWNER = os.environ.get("CERT_SCHEDULER_OWNER", LOCAL_ADMIN_NAME)
SCHEDULER_ENABLED = os.environ.get("CERT_SCHEDULER_ENABLED", "1").lower() not in (
    "0",
    "false",
    "no",
)
WEEKLY_FULL_WEEKDAY = int(os.environ.get("CERT_WEEKLY_FULL_WEEKDAY", "3"))  # 周四
WEEKLY_FULL_HOUR = int(os.environ.get("CERT_WEEKLY_FULL_HOUR", "3"))
DAILY_INCREMENTAL_HOUR = int(os.environ.get("CERT_DAILY_INCREMENTAL_HOUR", "2"))
SCHEDULED_TASKS: List[asyncio.Task] = []
SCHEDULER_STATUS: Dict[str, dict] = {}


def get_scheduler_snapshot_file(owner: str = SCHEDULER_OWNER) -> str:
    safe_owner = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in owner)
    return os.path.join(OUTPUTS_DIR, "scheduler", f"{safe_owner}_feishu_snapshot.json")


def get_scheduler_config(owner: str = SCHEDULER_OWNER) -> dict:
    configs = load_user_configs()
    cfg = dict(configs.get(owner) or {})
    if not cfg and owner != LOCAL_ADMIN_NAME:
        cfg = dict(configs.get(LOCAL_ADMIN_NAME) or {})

    missing = [
        key
        for key in ("app_id", "app_secret", "app_token", "table_id")
        if not cfg.get(key)
    ]
    if missing:
        raise RuntimeError(f"定时任务缺少飞书配置: {', '.join(missing)}")

    return {
        "app_id": cfg.get("app_id"),
        "app_secret": cfg.get("app_secret"),
        "app_token": cfg.get("app_token"),
        "table_id": cfg.get("table_id"),
        "auto_update": True,
        "concurrent_workers": int(cfg.get("concurrent_workers") or 3),
    }


def has_running_scheduled_task(kind: str, owner: str = SCHEDULER_OWNER) -> bool:
    return any(
        task.owner == owner
        and task.status in ("queued", "running")
        and task.params.get("scheduler_kind") == kind
        for task in task_manager.tasks.values()
    )


def execute_scheduled_full_task(
    user_data_dir,
    screenshots_dir,
    result_dir,
    logger,
    progress_callback=None,
    snapshot_file=None,
    **params,
):
    logger("定时任务触发: 周四 03:00 全量查询并回填飞书")
    query_params = dict(params)
    query_params["query_mode"] = "all"
    query_params["query_count"] = None
    query_params["auto_update"] = True
    result = execute_query_task(
        user_data_dir=user_data_dir,
        screenshots_dir=screenshots_dir,
        result_dir=result_dir,
        logger=logger,
        progress_callback=progress_callback,
        **query_params,
    )
    try:
        result["snapshot"] = main.refresh_feishu_snapshot(
            app_id=params.get("app_id"),
            app_secret=params.get("app_secret"),
            app_token=params.get("app_token"),
            table_id=params.get("table_id"),
            snapshot_file=snapshot_file,
            logger=logger,
        )
    except Exception as e:
        logger(f"全量任务完成后刷新快照失败: {e}")
    return result


def execute_incremental_task(
    user_data_dir,
    screenshots_dir,
    result_dir,
    logger,
    progress_callback=None,
    snapshot_file=None,
    **params,
):
    logger("定时任务触发: 每日 02:00 检查飞书新增/更新人员")
    return main.run_incremental_certificate_query(
        app_id=params.get("app_id"),
        app_secret=params.get("app_secret"),
        app_token=params.get("app_token"),
        table_id=params.get("table_id"),
        snapshot_file=snapshot_file,
        auto_update_feishu=True,
        concurrent_workers=params.get("concurrent_workers", 3),
        user_data_dir=user_data_dir,
        screenshots_dir=screenshots_dir,
        result_dir=result_dir,
        logger=logger,
        progress_callback=progress_callback,
    )


def submit_scheduled_task(kind: str):
    owner = SCHEDULER_OWNER
    if has_running_scheduled_task(kind, owner):
        logging.info(f"定时任务 {kind} 已在运行，跳过本次触发")
        return None

    cfg = get_scheduler_config(owner)
    snapshot_file = get_scheduler_snapshot_file(owner)
    params = {
        **cfg,
        "scheduler_kind": kind,
        "snapshot_file": snapshot_file,
    }

    task_ctx = task_manager.create_task(owner=owner, params=params)
    if kind == "weekly_full":
        task_manager.submit_task(
            task_ctx.task_id,
            execute_scheduled_full_task,
            **params,
        )
    elif kind == "daily_incremental":
        task_manager.submit_task(
            task_ctx.task_id,
            execute_incremental_task,
            **params,
        )
    else:
        raise ValueError(f"Unknown scheduled task kind: {kind}")

    logging.info(f"定时任务已提交: kind={kind}, task_id={task_ctx.task_id}")
    return task_ctx


def seconds_until_next_daily(hour: int, minute: int = 0):
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max((target - now).total_seconds(), 1), target


def seconds_until_next_weekly(weekday: int, hour: int, minute: int = 0):
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    days_ahead = (weekday - now.weekday()) % 7
    target += timedelta(days=days_ahead)
    if target <= now:
        target += timedelta(days=7)
    return max((target - now).total_seconds(), 1), target


async def scheduler_loop(kind: str):
    while True:
        if kind == "weekly_full":
            delay, next_run = seconds_until_next_weekly(
                WEEKLY_FULL_WEEKDAY, WEEKLY_FULL_HOUR
            )
        else:
            delay, next_run = seconds_until_next_daily(DAILY_INCREMENTAL_HOUR)

        SCHEDULER_STATUS[kind] = {
            "kind": kind,
            "next_run_at": next_run.isoformat(timespec="seconds"),
            "owner": SCHEDULER_OWNER,
            "enabled": True,
        }
        logging.info(f"定时任务 {kind} 下次运行时间: {next_run}")
        await asyncio.sleep(delay)

        try:
            task_ctx = submit_scheduled_task(kind)
            SCHEDULER_STATUS[kind]["last_submitted_at"] = datetime.now().isoformat(
                timespec="seconds"
            )
            if task_ctx:
                SCHEDULER_STATUS[kind]["last_task_id"] = task_ctx.task_id
        except Exception as e:
            logging.exception(f"定时任务 {kind} 触发失败: {e}")
            SCHEDULER_STATUS[kind]["last_error"] = str(e)
            await asyncio.sleep(60)


async def ensure_scheduler_snapshot_baseline():
    snapshot_file = get_scheduler_snapshot_file(SCHEDULER_OWNER)
    if os.path.exists(snapshot_file):
        return

    try:
        cfg = get_scheduler_config(SCHEDULER_OWNER)
        logging.info("定时任务快照不存在，正在初始化飞书人员基线...")

        def _refresh():
            return main.refresh_feishu_snapshot(
                app_id=cfg.get("app_id"),
                app_secret=cfg.get("app_secret"),
                app_token=cfg.get("app_token"),
                table_id=cfg.get("table_id"),
                snapshot_file=snapshot_file,
                logger=logging.info,
            )

        result = await asyncio.to_thread(_refresh)
        SCHEDULER_STATUS["baseline"] = {
            "initialized_at": datetime.now().isoformat(timespec="seconds"),
            "snapshot_file": snapshot_file,
            "result": result,
        }
    except Exception as e:
        logging.exception(f"初始化飞书人员基线失败: {e}")
        SCHEDULER_STATUS["baseline"] = {
            "last_error": str(e),
            "snapshot_file": snapshot_file,
        }


def start_background_scheduler():
    if not SCHEDULER_ENABLED:
        logging.info("项目内定时任务已禁用 (CERT_SCHEDULER_ENABLED=0)")
        return
    if SCHEDULED_TASKS:
        return
    SCHEDULED_TASKS.append(asyncio.create_task(ensure_scheduler_snapshot_baseline()))
    SCHEDULED_TASKS.append(asyncio.create_task(scheduler_loop("daily_incremental")))
    SCHEDULED_TASKS.append(asyncio.create_task(scheduler_loop("weekly_full")))
    logging.info("项目内定时任务已启动: 每日02:00增量检查，周四03:00全量查询")


@app.on_event("shutdown")
async def shutdown_event():
    for task in SCHEDULED_TASKS:
        task.cancel()
    SCHEDULED_TASKS.clear()


@app.post("/api/run")
async def run_query(qr: QueryRequest, current_user: str = Depends(get_current_user)):
    """提交查询任务"""
    # 提取参数
    params = qr.dict()

    try:
        task_ctx = task_manager.create_task(owner=current_user, params=params)

        # 提交到后台
        task_manager.submit_task(task_ctx.task_id, execute_query_task, **params)

        # Broadcast start event for this specific user
        await manager.send_personal_json(
            {
                "type": "status",
                "data": {
                    "status": "busy",
                    "task_id": task_ctx.task_id,
                    "text": "任务启动中...",
                },
            },
            current_user,
        )

        return {
            "status": "started",
            "task_id": task_ctx.task_id,
            "message": f"Task started for user {current_user}",
        }
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=f"System busy: {str(e)}")


@app.post("/api/batch-run")
async def run_batch_query(
    bqr: BatchQueryRequest, current_user: str = Depends(get_current_user)
):
    """提交批量查询任务"""
    try:
        task_ctx = task_manager.create_task(
            owner=current_user, params={"mode": "batch", "count": len(bqr.people)}
        )

        task_manager.submit_task(
            task_ctx.task_id, execute_batch_task, people_list=bqr.people
        )

        # Broadcast start event for this specific user
        await manager.send_personal_json(
            {
                "type": "status",
                "data": {
                    "status": "busy",
                    "task_id": task_ctx.task_id,
                    "text": "批量任务启动中...",
                },
            },
            current_user,
        )

        return {
            "status": "started",
            "task_id": task_ctx.task_id,
            "message": f"Batch task started for user {current_user}",
        }
    except QueueFullError as e:
        raise HTTPException(status_code=429, detail=f"System busy: {str(e)}")


@app.get("/api/status")
async def get_task_status(
    task_id: Optional[str] = None, current_user: str = Depends(get_current_user)
):
    """获取任务状态"""
    if not task_id:
        # 如果没有指定 task_id，返回该用户最近的一个任务
        user_tasks = task_manager.get_user_tasks(current_user)
        if not user_tasks:
            return {"task_id": None, "status": "none", "message": "No tasks found"}
        # 按创建时间倒序
        latest_task = sorted(user_tasks, key=lambda x: x.created_at, reverse=True)[0]
        return latest_task.to_dict()

    # 获取指定任务
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # 权限检查：只能查看自己的任务
    if task.owner != current_user:
        raise HTTPException(status_code=403, detail="Permission denied")

    return task.to_dict()


@app.get("/api/history")
async def get_history(current_user: str = Depends(get_current_user)):
    """获取当前用户的任务历史记录"""
    user_tasks = task_manager.get_user_tasks(current_user)
    # 按创建时间倒序排列
    sorted_tasks = sorted(user_tasks, key=lambda x: x.created_at, reverse=True)
    return [task.to_dict() for task in sorted_tasks]


@app.get("/api/files")
async def get_files(current_user: str = Depends(get_current_user)):
    """获取输出目录的Excel文件列表"""
    files = []
    user_outputs_dir = os.path.join(OUTPUTS_DIR, "users", current_user)
    if not os.path.exists(user_outputs_dir):
        return []

    # 查找该用户下的Excel文件
    for pattern in ["*.xlsx", "*.xls"]:
        for filepath in glob.glob(os.path.join(user_outputs_dir, pattern)):
            stats = os.stat(filepath)
            files.append(
                {
                    "name": os.path.basename(filepath),
                    "size": stats.st_size,
                    "created_at": stats.st_mtime,
                    "id": os.path.basename(filepath),
                }
            )

    # 按时间倒序
    files.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return files


@app.get("/api/download/{filename}")
async def download_file(filename: str, current_user: str = Depends(get_current_user)):
    """下载该用户的指定 Excel 文件"""
    user_outputs_dir = os.path.join(OUTPUTS_DIR, "users", current_user)
    filepath = os.path.join(user_outputs_dir, filename)

    # 安全检查：防止目录穿越且确保文件存在
    if not os.path.abspath(filepath).startswith(os.path.abspath(user_outputs_dir)):
        raise HTTPException(status_code=403, detail="Illegal file path")

    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(
        filepath, filename=filename, media_type="application/vnd.ms-excel"
    )


@app.get("/api/image/{filename}")
async def get_image(filename: str, current_user: str = Depends(get_current_user)):
    """获取用户截图 (安全访问)"""
    # 路径结构: outputs/users/{user}/workspace/screenshots/{filename}
    user_outputs_dir = os.path.join(OUTPUTS_DIR, "users", current_user)
    screenshots_dir = os.path.join(user_outputs_dir, "workspace", "screenshots")
    filepath = os.path.join(screenshots_dir, filename)

    # 安全检查
    if not os.path.abspath(filepath).startswith(os.path.abspath(user_outputs_dir)):
        raise HTTPException(status_code=403, detail="Illegal file path")

    if not os.path.exists(filepath):
        # 尝试在根目录找（兼容旧数据）或者默认图
        raise HTTPException(status_code=404, detail="Image not found")

    return FileResponse(filepath, media_type="image/png")


# --- Config Management ---
CONFIG_FILE = os.path.join(CONFIG_ROOT, "user_configs.json")


def load_user_configs():
    if not os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump({}, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logging.error(f"Error reading config: {e}")
        return {}
    return {}


def save_user_configs(configs):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(configs, f, ensure_ascii=False, indent=2)


@app.get("/api/config")
async def get_user_config(current_user: str = Depends(get_current_user)):
    """获取当前用户的配置"""
    configs = load_user_configs()
    return configs.get(current_user, {})


class UserConfig(BaseModel):
    app_id: str = ""
    app_secret: str = ""
    app_token: str = ""
    table_id: str = ""
    auto_update: bool = False
    query_mode: str = "all"
    query_count: int = 5
    concurrent_workers: int = 3


@app.post("/api/config")
async def save_user_config(
    config: UserConfig, current_user: str = Depends(get_current_user)
):
    """保存当前用户的配置"""
    configs = load_user_configs()
    configs[current_user] = config.dict()
    save_user_configs(configs)
    return {"status": "ok", "message": "Config saved"}


@app.get("/api/scheduler/status")
async def get_scheduler_status(admin: str = Depends(require_admin)):
    """查看项目内定时任务状态。"""
    return {
        "enabled": SCHEDULER_ENABLED,
        "owner": SCHEDULER_OWNER,
        "daily_incremental_hour": DAILY_INCREMENTAL_HOUR,
        "weekly_full_weekday": WEEKLY_FULL_WEEKDAY,
        "weekly_full_hour": WEEKLY_FULL_HOUR,
        "tasks": SCHEDULER_STATUS,
        "snapshot_file": get_scheduler_snapshot_file(SCHEDULER_OWNER),
    }


# --- Routes: Static & Pages ---


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, current_user: str = Depends(require_admin)):
    """管理后台"""
    admin_html_path = STATIC_DIR / "admin.html"
    if admin_html_path.exists():
        with open(admin_html_path, "r", encoding="utf-8") as f:
            return f.read()
    return "Admin page not found"


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """返回登录页面"""
    # 如果已经是内网环境，且认为是管理员，直接跳回主页或管理页
    client_ip = request.client.host if request.client else "unknown"
    if is_internal_ip(client_ip):
        # 如果是本地管理员，且不是通过 /login 显式进入的，直接根据角色分流
        # 这里为了防止死循环，我们检查 referer 或者直接重定向到根路径让根路径逻辑处理
        return RedirectResponse(url="/")

    login_html_path = STATIC_DIR / "login.html"
    if login_html_path.exists():
        with open(login_html_path, "r", encoding="utf-8") as f:
            return f.read()
    return "Login page not found (please create static/login.html)"


@app.get("/", response_class=HTMLResponse)
async def index_page(request: Request):
    """主页"""
    user_name = request.session.get("user")

    # 内网免登录检查
    if not user_name:
        client_ip = request.client.host if request.client else "unknown"
        if is_internal_ip(client_ip):
            user_name = LOCAL_ADMIN_NAME

    # 如果仍未登录（且非内网），重定向到登录页
    if not user_name:
        return RedirectResponse(url="/login")

    # 分流：如果是管理员，且不是内网虚拟管理员，自动去管理页
    user = get_user_record(user_name)
    if user and user.get("role") == "admin" and user_name != LOCAL_ADMIN_NAME:
        return RedirectResponse(url="/admin")

    index_html_path = STATIC_DIR / "index.html"
    if index_html_path.exists():
        with open(index_html_path, "r", encoding="utf-8") as f:
            return f.read()
    return "Index page not found"


# 挂载静态资源
# 注意：需要把 /screenshots 挂载改为支持多任务目录，或者前端直接请求 api 获取图片内容
# 由于我们在 task_manager 中将 screenshots_dir 设为了 outputs/tasks/{id}/screenshots/
# 这里的简单静态挂载可能无法满足所有需求，或者我们需要暴露整个 outputs 目录
# 这里的简单静态挂载可能无法满足所有需求，或者我们需要暴露整个 outputs 目录
# 为了安全和方便，我们可以挂载 outputs 目录
# [SECURITY] 移除 /outputs 公开挂载，强制走 /api/download 下载
# app.mount("/outputs", StaticFiles(directory=OUTPUTS_DIR), name="outputs")

# 同时挂载 app/static
if not STATIC_DIR.exists() and not getattr(sys, "frozen", False):
    os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 58000))
    host = os.environ.get("HOST", "0.0.0.0")
    https_settings = resolve_https_settings(BASE_DIR)
    ensure_https_certificate(https_settings)
    scheme = https_settings.scheme
    # 减少启动时的干扰信息，仅输出核心日志
    print("\n" + "=" * 50)
    print("  证书自动化查询系统 - 后端服务已就绪")
    print(f"  本地访问地址: {scheme}://127.0.0.1:{port}")
    print(f"  管理后台地址: {scheme}://127.0.0.1:{port}/admin")
    if https_settings.enabled:
        print(f"  HTTPS 证书: {https_settings.cert_file}")
    print("  (按 Ctrl+C 停止服务)")
    print("=" * 50 + "\n")
    uvicorn_kwargs = {
        "host": host,
        "port": port,
        "log_level": "warning",
        "access_log": False,
    }
    if https_settings.enabled:
        uvicorn_kwargs["ssl_certfile"] = str(https_settings.cert_file)
        uvicorn_kwargs["ssl_keyfile"] = str(https_settings.key_file)
    uvicorn.run(app, **uvicorn_kwargs)
