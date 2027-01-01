#!/usr/bin/env python3
"""Local-only TITAN Cloud Core prototype; it does not launch games or rent GPUs."""

from __future__ import annotations

import json
import hashlib
from http.cookies import SimpleCookie
import ipaddress
import math
import os
import re
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse


ROOT = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("TITAN_DB", ROOT / "titan-core.sqlite3"))
ACCESS_SECONDS = max(1, int(os.environ.get("TITAN_ACCESS_SECONDS", 9 * 60 * 60)))
REST_SECONDS = max(1, int(os.environ.get("TITAN_REST_SECONDS", 3 * 60 * 60)))
AUTH_TOKEN_TTL = 12 * 60 * 60
NODE_ONLINE_WINDOW = 90
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
DB_LOCK = threading.RLock()

GAMES = [
    {
        "id": "cyber-rider",
        "title": "Cyber Rider",
        "category": "action",
        "availability": "demo_metadata",
        "launchable": False,
        "note": "Сторонній демонстраційний запис; ігровий процес не підключено.",
    },
    {
        "id": "neon-velocity",
        "title": "Neon Velocity",
        "category": "racing",
        "availability": "demo_metadata",
        "launchable": False,
        "note": "Сторонній демонстраційний запис; ігровий процес не підключено.",
    },
    {
        "id": "fortnite",
        "title": "Fortnite",
        "category": "action",
        "availability": "requires_authorized_provider",
        "launchable": False,
        "note": "Потрібні обліковий запис і авторизований сервіс трансляції.",
    },
    {
        "id": "cyberpunk-2077",
        "title": "Cyberpunk 2077",
        "category": "action",
        "availability": "requires_license_and_provider",
        "launchable": False,
        "note": "Потрібна ліцензія на гру та авторизований сервіс трансляції.",
    },
    {
        "id": "elden-ring",
        "title": "Elden Ring",
        "category": "action",
        "availability": "requires_license_and_provider",
        "launchable": False,
        "note": "Потрібна ліцензія на гру та авторизований сервіс трансляції.",
    },
    {
        "id": "forza-horizon-5",
        "title": "Forza Horizon 5",
        "category": "racing",
        "availability": "requires_license_and_provider",
        "launchable": False,
        "note": "Потрібна ліцензія на гру та авторизований сервіс трансляції.",
    },
    {
        "id": "pubg-mobile",
        "title": "PUBG MOBILE",
        "category": "mobile",
        "availability": "requires_authorized_mobile_provider",
        "launchable": False,
        "note": "Не розповсюджуємо APK; потрібне офіційне джерело та дозвіл.",
    },
]


def utc_iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def connect_db() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE, timeout=10, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def initialize_db() -> None:
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    with DB_LOCK, connect_db() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                user_id TEXT PRIMARY KEY,
                plan TEXT NOT NULL DEFAULT 'FREE' CHECK(plan IN ('FREE', 'PREMIUM')),
                used_seconds REAL NOT NULL DEFAULT 0,
                cooldown_until REAL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES accounts(user_id),
                game_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('active', 'stopped', 'quota_exhausted')),
                mode TEXT NOT NULL DEFAULT 'demo',
                started_at REAL NOT NULL,
                ended_at REAL,
                join_code_hash TEXT
            );
            CREATE INDEX IF NOT EXISTS sessions_user_status
                ON sessions(user_id, status);
            CREATE TABLE IF NOT EXISTS auth_tokens (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES accounts(user_id),
                expires_at REAL NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS auth_tokens_expiry ON auth_tokens(expires_at);
            CREATE TABLE IF NOT EXISTS stream_participants (
                participant_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL REFERENCES sessions(session_id),
                user_id TEXT NOT NULL REFERENCES accounts(user_id),
                token_hash TEXT NOT NULL UNIQUE,
                role TEXT NOT NULL CHECK(role IN ('owner', 'viewer')),
                created_at REAL NOT NULL,
                UNIQUE(session_id, user_id, role)
            );
            CREATE INDEX IF NOT EXISTS stream_participants_session
                ON stream_participants(session_id);
            CREATE TABLE IF NOT EXISTS stream_signals (
                signal_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(session_id),
                participant_id TEXT NOT NULL REFERENCES stream_participants(participant_id),
                signal_type TEXT NOT NULL CHECK(signal_type IN ('offer', 'answer', 'candidate')),
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS stream_signals_session_cursor
                ON stream_signals(session_id, signal_id);
            CREATE TABLE IF NOT EXISTS gpu_nodes (
                node_id TEXT PRIMARY KEY,
                hostname TEXT NOT NULL,
                cpu_cores INTEGER NOT NULL,
                cpu_load_1m REAL,
                ram_total_mb INTEGER NOT NULL,
                ram_available_mb INTEGER NOT NULL,
                gpus_json TEXT NOT NULL,
                last_seen REAL NOT NULL
            );
            """
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
        if "join_code_hash" not in columns:
            db.execute("ALTER TABLE sessions ADD COLUMN join_code_hash TEXT")


def detect_pci_gpus() -> list[dict[str, str | int | None]]:
    devices_path = Path("/sys/bus/pci/devices")
    if not devices_path.is_dir():
        return []
    vendor_names = {
        "0x10de": "NVIDIA",
        "0x1002": "AMD",
        "0x1022": "AMD",
        "0x8086": "Intel",
    }
    detected = []
    try:
        devices = sorted(devices_path.iterdir())
    except OSError:
        return []
    for device in devices:
        try:
            class_code = (device / "class").read_text(encoding="ascii").strip()
            vendor_id = (device / "vendor").read_text(encoding="ascii").strip()
            device_id = (device / "device").read_text(encoding="ascii").strip()
        except OSError:
            continue
        if (
            not re.fullmatch(r"0x03[0-9a-fA-F]{4}", class_code)
            or not re.fullmatch(r"0x[0-9a-fA-F]{4}", vendor_id)
            or not re.fullmatch(r"0x[0-9a-fA-F]{4}", device_id)
        ):
            continue
        vendor_name = vendor_names.get(vendor_id.lower(), "Unknown vendor")
        detected.append(
            {
                "name": f"{vendor_name} PCI display device ({vendor_id[2:]}:{device_id[2:]})",
                "memory_total_mb": None,
                "memory_free_mb": None,
                "utilization_percent": None,
                "source": "linux_pci_sysfs",
            }
        )
    return detected


def detect_gpus() -> list[dict[str, str | int | None]]:
    executable = shutil.which("nvidia-smi")
    if executable:
        try:
            result = subprocess.run(
                [
                    executable,
                    "--query-gpu=name,memory.total,memory.free,utilization.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                check=False,
                text=True,
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0:
            detected = []
            for line in result.stdout.splitlines():
                parts = [part.strip() for part in line.split(",")]
                if len(parts) != 4 or not parts[0]:
                    continue
                try:
                    total, free, utilization = (int(value) for value in parts[1:])
                except ValueError:
                    continue
                detected.append(
                    {
                        "name": parts[0],
                        "memory_total_mb": total,
                        "memory_free_mb": free,
                        "utilization_percent": utilization,
                        "source": "nvidia-smi",
                    }
                )
            if detected:
                return detected
    return detect_pci_gpus()


def account_view(db: sqlite3.Connection, user_id: str, now: float) -> dict:
    db.execute(
        "INSERT OR IGNORE INTO accounts(user_id, updated_at) VALUES (?, ?)",
        (user_id, now),
    )
    account = db.execute("SELECT * FROM accounts WHERE user_id = ?", (user_id,)).fetchone()
    if account["cooldown_until"] is not None and now >= account["cooldown_until"]:
        db.execute(
            "UPDATE accounts SET used_seconds = 0, cooldown_until = NULL, updated_at = ? "
            "WHERE user_id = ?",
            (now, user_id),
        )
        account = db.execute("SELECT * FROM accounts WHERE user_id = ?", (user_id,)).fetchone()

    active_sessions = db.execute(
        "SELECT * FROM sessions WHERE user_id = ? AND status = 'active'",
        (user_id,),
    ).fetchall()
    active_seconds = sum(max(0, now - row["started_at"]) for row in active_sessions)
    used = account["used_seconds"] + active_seconds
    cooldown_until = account["cooldown_until"]
    if cooldown_until is None and used >= ACCESS_SECONDS:
        cooldown_until = now + REST_SECONDS
        db.execute(
            "UPDATE sessions SET status = 'quota_exhausted', ended_at = ? "
            "WHERE user_id = ? AND status = 'active'",
            (now, user_id),
        )
        db.execute(
            "UPDATE accounts SET used_seconds = ?, cooldown_until = ?, updated_at = ? "
            "WHERE user_id = ?",
            (ACCESS_SECONDS, cooldown_until, now, user_id),
        )
        used = ACCESS_SECONDS

    remaining = max(0, ACCESS_SECONDS - used)
    rest_remaining = max(0, (cooldown_until or now) - now)
    return {
        "user_id": user_id,
        "plan": account["plan"],
        "billing": "none",
        "quota_seconds": ACCESS_SECONDS,
        "used_seconds": int(min(ACCESS_SECONDS, used)),
        "remaining_seconds": int(remaining),
        "rest_seconds": REST_SECONDS,
        "cooldown_until": utc_iso(cooldown_until),
        "rest_remaining_seconds": int(rest_remaining),
        "can_start": cooldown_until is None and remaining > 0,
        "active_sessions": [
            {
                "id": row["session_id"],
                "game_id": row["game_id"],
                "status": row["status"],
                "mode": row["mode"],
                "started_at": utc_iso(row["started_at"]),
            }
            for row in active_sessions
            if row["status"] == "active" and cooldown_until is None
        ],
    }


def status_payload() -> dict:
    gpus = detect_gpus()
    return {
        "name": "TITAN Cloud Core",
        "mode": "authenticated_webrtc_prototype",
        "game_execution": False,
        "remote_streaming": False,
        "signaling_available": True,
        "gpu_detection": "nvidia-smi + Linux PCI sysfs",
        "gpus": gpus,
        "gpu_count": len(gpus),
        "host_resources": host_resources(),
        "plans": {
            "FREE": {"price": 0, "currency": "USD", "billing": "none"},
            "PREMIUM": {"price": 0, "currency": "USD", "billing": "none"},
        },
        "access_seconds": ACCESS_SECONDS,
        "rest_seconds": REST_SECONDS,
        "limitations": [
            "Жодна гра не запускається цим прототипом.",
            "PREMIUM — демонстраційний прапорець без реальних переваг або платежів.",
            "VRAM/utilization показуються лише за наявності доступного nvidia-smi.",
            "Без NVIDIA telemetry доступні лише PCI display IDs із Linux sysfs.",
            "Signaling API готовий; підключення browser-клієнтів до віддаленого медіапотоку ще не завершене.",
        ],
    }


class APIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def configured_users() -> dict[str, str]:
    raw = os.environ.get("TITAN_AUTH_USERS", "")
    if not raw:
        return {}
    try:
        users = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("TITAN_AUTH_USERS must be a JSON object of username/password pairs") from exc
    if not isinstance(users, dict) or not users:
        raise ValueError("TITAN_AUTH_USERS must be a non-empty JSON object")
    for username, password in users.items():
        if not isinstance(username, str) or not ID_PATTERN.fullmatch(username):
            raise ValueError("TITAN_AUTH_USERS contains an invalid username")
        if not isinstance(password, str) or len(password) < 12:
            raise ValueError("TITAN_AUTH_USERS passwords must be at least 12 characters")
    return users


def is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def create_auth_token(user_id: str) -> tuple[str, float]:
    user_id = require_user_id(user_id)
    now = time.time()
    token = secrets.token_urlsafe(32)
    expires_at = now + AUTH_TOKEN_TTL
    with DB_LOCK, connect_db() as db:
        db.execute(
            "INSERT INTO accounts(user_id, updated_at) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO NOTHING",
            (user_id, now),
        )
        db.execute(
            "INSERT INTO auth_tokens(token_hash, user_id, expires_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            (token_hash(token), user_id, expires_at, now),
        )
        db.commit()
    return token, expires_at


def auth_cookie_header(handler: BaseHTTPRequestHandler, token: str) -> str:
    secure = "; Secure" if getattr(handler.server, "tls_enabled", False) else ""
    return f"TitanAuth={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={AUTH_TOKEN_TTL}{secure}"


def authenticated_user(handler: BaseHTTPRequestHandler) -> str:
    authorization = handler.headers.get("Authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not separator:
        cookie = SimpleCookie()
        try:
            cookie.load(handler.headers.get("Cookie", ""))
            token = cookie["TitanAuth"].value if "TitanAuth" in cookie else ""
        except (KeyError, ValueError):
            token = ""
    if not token or len(token) > 256:
        raise APIError(401, "authentication_required", "Потрібна автентифікація.")
    with DB_LOCK, connect_db() as db:
        record = db.execute(
            "SELECT user_id, expires_at FROM auth_tokens WHERE token_hash = ?",
            (token_hash(token),),
        ).fetchone()
        if record is None or record["expires_at"] <= time.time():
            raise APIError(401, "invalid_token", "Токен відсутній, недійсний або завершився.")
    return record["user_id"]


def host_resources() -> dict:
    cpu_load = None
    try:
        cpu_load = round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        pass
    memory_total_mb = None
    memory_available_mb = None
    try:
        memory = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, _, value = line.partition(":")
            if key in {"MemTotal", "MemAvailable"}:
                memory[key] = int(value.strip().split()[0]) // 1024
        memory_total_mb = memory.get("MemTotal")
        memory_available_mb = memory.get("MemAvailable")
    except (OSError, ValueError, IndexError):
        pass
    return {
        "cpu_cores": os.cpu_count(),
        "cpu_load_1m": cpu_load,
        "ram_total_mb": memory_total_mb,
        "ram_available_mb": memory_available_mb,
    }


def configured_ice_servers() -> list[dict]:
    servers = []
    stun_urls = [
        value.strip()
        for value in os.environ.get("TITAN_STUN_URLS", "").split(",")
        if value.strip()
    ]
    turn_urls = [
        value.strip()
        for value in os.environ.get("TITAN_TURN_URLS", "").split(",")
        if value.strip()
    ]
    if any(not url.startswith(("stun:", "stuns:")) for url in stun_urls):
        raise APIError(503, "invalid_stun_config", "STUN URL має використовувати stun: або stuns:.")
    if any(not url.startswith(("turn:", "turns:")) for url in turn_urls):
        raise APIError(503, "invalid_turn_config", "TURN URL має використовувати turn: або turns:.")
    if stun_urls:
        servers.append({"urls": stun_urls})
    username = os.environ.get("TITAN_TURN_USERNAME", "")
    credential = os.environ.get("TITAN_TURN_CREDENTIAL", "")
    if turn_urls and (not username or not credential):
        raise APIError(
            503,
            "incomplete_turn_config",
            "TITAN_TURN_URLS потребує TITAN_TURN_USERNAME і TITAN_TURN_CREDENTIAL.",
        )
    if turn_urls:
        servers.append(
            {
                "urls": turn_urls,
                "username": username,
                "credential": credential,
            }
        )
    return servers


def join_stream(user_id: str, join_code: object) -> dict:
    if not isinstance(join_code, str) or not 20 <= len(join_code) <= 128:
        raise APIError(400, "invalid_join_code", "Некоректний код сесії.")
    now = time.time()
    with DB_LOCK, connect_db() as db:
        db.execute("BEGIN IMMEDIATE")
        session = db.execute(
            "SELECT session_id FROM sessions "
            "WHERE join_code_hash = ? AND status = 'active'",
            (token_hash(join_code),),
        ).fetchone()
        if session is None:
            raise APIError(404, "session_not_found", "Активну сесію з таким кодом не знайдено.")
        session_id = session["session_id"]
        participant_count = db.execute(
            "SELECT COUNT(*) AS count FROM stream_participants WHERE session_id = ?",
            (session_id,),
        ).fetchone()["count"]
        if participant_count >= 2:
            raise APIError(409, "session_full", "До тестової трансляції вже підключено клієнта.")
        if db.execute(
            "SELECT 1 FROM stream_participants WHERE session_id = ? AND user_id = ?",
            (session_id, user_id),
        ).fetchone():
            raise APIError(409, "already_a_participant", "Цей обліковий запис уже бере участь у сесії.")
        participant_token = secrets.token_urlsafe(32)
        participant_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO stream_participants"
            "(participant_id, session_id, user_id, token_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, 'viewer', ?)",
            (participant_id, session_id, user_id, token_hash(participant_token), now),
        )
        db.commit()
    return {
        "session_id": session_id,
        "participant_token": participant_token,
        "role": "viewer",
    }


def get_stream_participant(
    db: sqlite3.Connection, session_id: str, user_id: str, participant_token: str | None
) -> sqlite3.Row:
    if not isinstance(participant_token, str) or len(participant_token) > 256:
        raise APIError(403, "not_a_participant", "Потрібен токен учасника цієї сесії.")
    participant = db.execute(
        "SELECT p.* FROM stream_participants p "
        "JOIN sessions s ON s.session_id = p.session_id "
        "WHERE p.session_id = ? AND p.user_id = ? AND p.token_hash = ? "
        "AND s.status = 'active'",
        (session_id, user_id, token_hash(participant_token)),
    ).fetchone()
    if participant is None:
        raise APIError(403, "not_a_participant", "Токен не має доступу до цієї сесії.")
    return participant


def post_stream_signal(
    session_id: str, user_id: str, participant_token: str | None, data: dict
) -> dict:
    signal_type = data.get("type")
    payload = data.get("payload")
    if signal_type not in {"offer", "answer", "candidate"}:
        raise APIError(400, "invalid_signal_type", "Дозволені сигнали offer, answer та candidate.")
    if signal_type == "candidate":
        if payload is not None and not isinstance(payload, dict):
            raise APIError(400, "invalid_signal", "ICE candidate має бути об'єктом або null.")
        if payload is not None and not isinstance(payload.get("candidate"), str):
            raise APIError(400, "invalid_signal", "ICE candidate має містити candidate.")
    elif (
        not isinstance(payload, dict)
        or payload.get("type") != signal_type
        or not isinstance(payload.get("sdp"), str)
        or not payload["sdp"]
    ):
        raise APIError(400, "invalid_signal", "SDP має відповідати типу сигналу та містити sdp.")
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 64_000:
        raise APIError(413, "signal_too_large", "Сигнал WebRTC перевищує дозволений розмір.")
    with DB_LOCK, connect_db() as db:
        db.execute("BEGIN IMMEDIATE")
        participant = get_stream_participant(
            db, session_id, user_id, participant_token
        )
        cursor = db.execute(
            "INSERT INTO stream_signals"
            "(session_id, participant_id, signal_type, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, participant["participant_id"], signal_type, encoded, time.time()),
        )
        db.execute(
            "DELETE FROM stream_signals WHERE session_id = ? AND signal_id NOT IN "
            "(SELECT signal_id FROM stream_signals WHERE session_id = ? "
            "ORDER BY signal_id DESC LIMIT 500)",
            (session_id, session_id),
        )
        signal_id = cursor.lastrowid
        db.commit()
    return {"signal_id": signal_id}


def read_stream_signals(
    session_id: str,
    user_id: str,
    participant_token: str | None,
    after: int,
) -> list[dict]:
    with DB_LOCK, connect_db() as db:
        participant = get_stream_participant(
            db, session_id, user_id, participant_token
        )
        rows = db.execute(
            "SELECT signal_id, signal_type, payload, created_at "
            "FROM stream_signals WHERE session_id = ? AND participant_id != ? "
            "AND signal_id > ? ORDER BY signal_id LIMIT 100",
            (session_id, participant["participant_id"], after),
        ).fetchall()
    return [
        {
            "id": row["signal_id"],
            "type": row["signal_type"],
            "payload": json.loads(row["payload"]),
            "created_at": utc_iso(row["created_at"]),
        }
        for row in rows
    ]


def validate_gpu_report(value: object) -> list[dict]:
    if not isinstance(value, list) or len(value) > 16:
        raise APIError(400, "invalid_gpu_report", "Очікується список до 16 виявлених GPU.")
    result = []
    for gpu in value:
        if not isinstance(gpu, dict) or not isinstance(gpu.get("name"), str):
            raise APIError(400, "invalid_gpu_report", "Некоректний опис GPU.")
        if len(gpu["name"]) > 160:
            raise APIError(400, "invalid_gpu_report", "Назва GPU завелика.")
        clean = {"name": gpu["name"], "source": str(gpu.get("source", "unknown"))[:40]}
        for field in ("memory_total_mb", "memory_free_mb", "utilization_percent"):
            field_value = gpu.get(field)
            if field_value is not None and (
                not isinstance(field_value, int) or isinstance(field_value, bool) or field_value < 0
            ):
                raise APIError(400, "invalid_gpu_report", f"Некоректне поле {field}.")
            clean[field] = field_value
        if (
            clean["utilization_percent"] is not None
            and clean["utilization_percent"] > 100
        ):
            raise APIError(400, "invalid_gpu_report", "utilization_percent має бути від 0 до 100.")
        if (
            clean["memory_total_mb"] is not None
            and clean["memory_free_mb"] is not None
            and clean["memory_free_mb"] > clean["memory_total_mb"]
        ):
            raise APIError(400, "invalid_gpu_report", "memory_free_mb перевищує memory_total_mb.")
        result.append(clean)
    return result


def register_node(data: dict) -> dict:
    node_id = data.get("node_id")
    hostname = data.get("hostname")
    cpu_cores = data.get("cpu_cores")
    ram_total_mb = data.get("ram_total_mb")
    ram_available_mb = data.get("ram_available_mb")
    cpu_load = data.get("cpu_load_1m")
    if not isinstance(node_id, str) or not ID_PATTERN.fullmatch(node_id):
        raise APIError(400, "invalid_node_id", "Некоректний node_id.")
    if not isinstance(hostname, str) or not hostname or len(hostname) > 255:
        raise APIError(400, "invalid_node_report", "Некоректний hostname.")
    for field, value, maximum in (
        ("cpu_cores", cpu_cores, 1024),
        ("ram_total_mb", ram_total_mb, 2**40),
        ("ram_available_mb", ram_available_mb, 2**40),
    ):
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= maximum:
            raise APIError(400, "invalid_node_report", f"Некоректне поле {field}.")
    if cpu_load is not None and (
        not isinstance(cpu_load, (int, float))
        or isinstance(cpu_load, bool)
        or not math.isfinite(cpu_load)
        or cpu_load < 0
    ):
        raise APIError(400, "invalid_node_report", "Некоректне поле cpu_load_1m.")
    gpus = validate_gpu_report(data.get("gpus", []))
    now = time.time()
    with DB_LOCK, connect_db() as db:
        db.execute(
            "INSERT INTO gpu_nodes(node_id, hostname, cpu_cores, cpu_load_1m, "
            "ram_total_mb, ram_available_mb, gpus_json, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(node_id) DO UPDATE SET "
            "hostname=excluded.hostname, cpu_cores=excluded.cpu_cores, "
            "cpu_load_1m=excluded.cpu_load_1m, ram_total_mb=excluded.ram_total_mb, "
            "ram_available_mb=excluded.ram_available_mb, gpus_json=excluded.gpus_json, "
            "last_seen=excluded.last_seen",
            (
                node_id,
                hostname,
                cpu_cores,
                cpu_load,
                ram_total_mb,
                ram_available_mb,
                json.dumps(gpus),
                now,
            ),
        )
        db.commit()
    return {"node_id": node_id, "last_seen": utc_iso(now)}


def list_nodes() -> list[dict]:
    now = time.time()
    with DB_LOCK, connect_db() as db:
        rows = db.execute("SELECT * FROM gpu_nodes ORDER BY node_id").fetchall()
    return [
        {
            "node_id": row["node_id"],
            "hostname": row["hostname"],
            "cpu_cores": row["cpu_cores"],
            "cpu_load_1m": row["cpu_load_1m"],
            "ram_total_mb": row["ram_total_mb"],
            "ram_available_mb": row["ram_available_mb"],
            "gpus": json.loads(row["gpus_json"]),
            "last_seen": utc_iso(row["last_seen"]),
            "online": now - row["last_seen"] <= NODE_ONLINE_WINDOW,
            "source": "authenticated_node_report",
        }
        for row in rows
    ]


def require_user_id(value: object) -> str:
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise APIError(400, "invalid_user_id", "user_id має містити до 80 символів A-Z, a-z, 0-9, _ або -.")
    return value


def create_session(user_id: str, game_id: object) -> dict:
    if not isinstance(game_id, str) or game_id not in {game["id"] for game in GAMES}:
        raise APIError(400, "unknown_game", "Невідомий game_id.")
    now = time.time()
    with DB_LOCK, connect_db() as db:
        db.execute("BEGIN IMMEDIATE")
        view = account_view(db, user_id, now)
        if view["cooldown_until"] is not None:
            raise APIError(429, "rest_period", "Доступ відновиться після 3-годинної перерви.")
        if view["remaining_seconds"] <= 0:
            raise APIError(429, "quota_exhausted", "Ліміт 9 годин використано; почалася перерва.")
        if view["active_sessions"]:
            raise APIError(409, "active_session_exists", "Для одного облікового запису дозволена одна активна тестова сесія.")
        session_id = str(uuid.uuid4())
        join_code = secrets.token_urlsafe(24)
        participant_token = secrets.token_urlsafe(32)
        participant_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO sessions"
            "(session_id, user_id, game_id, status, mode, started_at, join_code_hash) "
            "VALUES (?, ?, ?, 'active', 'webrtc_test_scene', ?, ?)",
            (session_id, user_id, game_id, now, token_hash(join_code)),
        )
        db.execute(
            "INSERT INTO stream_participants"
            "(participant_id, session_id, user_id, token_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, 'owner', ?)",
            (participant_id, session_id, user_id, token_hash(participant_token), now),
        )
        db.commit()
        return {
            "id": session_id,
            "user_id": user_id,
            "game_id": game_id,
            "status": "active",
            "mode": "webrtc_test_scene",
            "join_code": join_code,
            "participant_token": participant_token,
            "role": "owner",
            "game_started": False,
            "stream_started": False,
            "started_at": utc_iso(now),
            "message": "Створено WebRTC-тестову сесію; гра та віддалений обчислювальний вузол не запущені.",
        }


def stop_session(user_id: str, session_id: str) -> dict:
    now = time.time()
    with DB_LOCK, connect_db() as db:
        db.execute("BEGIN IMMEDIATE")
        session = db.execute(
            "SELECT * FROM sessions WHERE session_id = ? AND user_id = ?",
            (session_id, user_id),
        ).fetchone()
        if session is None:
            raise APIError(404, "session_not_found", "Сесію не знайдено.")
        if session["status"] == "active":
            duration = max(0, now - session["started_at"])
            account = db.execute(
                "SELECT used_seconds FROM accounts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            used = min(ACCESS_SECONDS, account["used_seconds"] + duration)
            cooldown_until = now + REST_SECONDS if used >= ACCESS_SECONDS else None
            db.execute(
                "UPDATE accounts SET used_seconds = ?, cooldown_until = ?, updated_at = ? "
                "WHERE user_id = ?",
                (used, cooldown_until, now, user_id),
            )
            db.execute(
                "UPDATE sessions SET status = 'stopped', ended_at = ? WHERE session_id = ?",
                (now, session_id),
            )
        db.commit()
        return {
            "id": session_id,
            "status": "stopped" if session["status"] == "active" else session["status"],
            "game_started": False,
            "stream_started": False,
        }


class TitanHandler(BaseHTTPRequestHandler):
    server_version = "TitanCloudCore/0.1"

    def log_message(self, fmt: str, *args: object) -> None:
        if os.environ.get("TITAN_ACCESS_LOG") == "1":
            super().log_message(fmt, *args)

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise APIError(400, "invalid_content_length", "Некоректна довжина запиту.") from exc
        if length < 0 or length > 80_000:
            raise APIError(413, "body_too_large", "Запит завеликий.")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise APIError(400, "invalid_json", "Очікується коректний JSON.") from exc
        if not isinstance(data, dict):
            raise APIError(400, "invalid_body", "Тіло запиту має бути JSON-об'єктом.")
        return data

    def _user_id(self) -> str:
        return authenticated_user(self)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/status":
                self._user_id()
                self._json(200, status_payload())
                return
            if path == "/api/games":
                self._json(200, {"games": GAMES})
                return
            if path == "/api/auth/me":
                self._json(200, {"user_id": self._user_id()})
                return
            if path == "/api/account":
                user_id = self._user_id()
                with DB_LOCK, connect_db() as db:
                    self._json(200, account_view(db, user_id, time.time()))
                return
            if path == "/api/sessions":
                user_id = self._user_id()
                with DB_LOCK, connect_db() as db:
                    view = account_view(db, user_id, time.time())
                    self._json(200, {"sessions": view["active_sessions"]})
                return
            if path == "/api/stream/config":
                self._user_id()
                ice_servers = configured_ice_servers()
                self._json(
                    200,
                    {
                        "ice_servers": ice_servers,
                        "stun_configured": any(
                            str(url).startswith("stun:")
                            for item in ice_servers
                            for url in ([item["urls"]] if isinstance(item["urls"], str) else item["urls"])
                        ),
                        "turn_configured": any(
                            str(url).startswith("turn")
                            for item in ice_servers
                            for url in ([item["urls"]] if isinstance(item["urls"], str) else item["urls"])
                        ),
                    },
                )
                return
            if path == "/api/nodes":
                self._user_id()
                self._json(200, {"nodes": list_nodes()})
                return
            signal_match = re.fullmatch(r"/api/sessions/([^/]+)/signals", path)
            if signal_match:
                user_id = self._user_id()
                query = parse_qs(parsed.query)
                try:
                    after = int(query.get("after", ["0"])[0])
                except (TypeError, ValueError) as exc:
                    raise APIError(400, "invalid_cursor", "Некоректний сигнал cursor.") from exc
                if after < 0:
                    raise APIError(400, "invalid_cursor", "Некоректний сигнал cursor.")
                signals = read_stream_signals(
                    unquote(signal_match.group(1)),
                    user_id,
                    self.headers.get("X-Participant-Token"),
                    after,
                )
                self._json(200, {"signals": signals})
                return
            if path.startswith("/api/"):
                self._json(404, {"error": "not_found", "message": "API route не знайдено."})
                return
            self._static(path)
        except APIError as error:
            self._json(error.status, {"error": error.code, "message": str(error)})
        except sqlite3.Error:
            self._json(500, {"error": "internal_error", "message": "Помилка сховища Cloud Core."})
        except OSError:
            self._json(500, {"error": "internal_error", "message": "Помилка читання ресурсу Cloud Core."})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/login":
            self._login_form()
            return
        try:
            data = self._body()
            if path == "/api/auth/guest":
                if not getattr(self.server, "allow_guest_auth", False):
                    raise APIError(
                        403,
                        "guest_auth_disabled",
                        "Гостьова автентифікація дозволена лише у локальному режимі.",
                    )
                user_id = f"guest-{uuid.uuid4().hex}"
                token, expires_at = create_auth_token(user_id)
                self._json(
                    201,
                    {"user_id": user_id, "token": token, "expires_at": utc_iso(expires_at)},
                )
                return
            if path == "/api/auth/login":
                users = configured_users()
                if not users:
                    raise APIError(503, "login_unconfigured", "Сервер не має налаштованих облікових записів.")
                username = data.get("username")
                password = data.get("password")
                if not isinstance(username, str) or not isinstance(password, str):
                    raise APIError(400, "invalid_credentials", "Введіть ім'я користувача та пароль.")
                expected = users.get(username)
                if not secrets.compare_digest(password, expected or "invalid-password-placeholder"):
                    raise APIError(401, "invalid_credentials", "Неправильне ім'я користувача або пароль.")
                token, expires_at = create_auth_token(username)
                self._json(
                    200,
                    {"user_id": username, "token": token, "expires_at": utc_iso(expires_at)},
                )
                return
            if path == "/api/nodes/heartbeat":
                configured_node_token = getattr(self.server, "node_token", None) or os.environ.get(
                    "TITAN_NODE_TOKEN", ""
                )
                scheme, separator, supplied_token = self.headers.get(
                    "Authorization", ""
                ).partition(" ")
                if not configured_node_token:
                    raise APIError(503, "node_registration_unconfigured", "Реєстрація GPU-вузлів не налаштована.")
                if (
                    scheme.lower() != "bearer"
                    or not separator
                    or not secrets.compare_digest(supplied_token, configured_node_token)
                ):
                    raise APIError(401, "invalid_node_token", "Недійсний токен GPU-вузла.")
                self._json(200, register_node(data))
                return
            user_id = self._user_id()
            if path == "/api/sessions":
                self._json(201, create_session(user_id, data.get("game_id")))
                return
            if path == "/api/stream/join":
                self._json(200, join_stream(user_id, data.get("join_code")))
                return
            signal_match = re.fullmatch(r"/api/sessions/([^/]+)/signals", path)
            if signal_match:
                result = post_stream_signal(
                    unquote(signal_match.group(1)),
                    user_id,
                    data.get("participant_token"),
                    data,
                )
                self._json(201, result)
                return
            if path == "/api/plan":
                plan = data.get("plan")
                if plan not in ("FREE", "PREMIUM"):
                    raise APIError(400, "invalid_plan", "Доступні лише FREE або PREMIUM.")
                with DB_LOCK, connect_db() as db:
                    db.execute(
                        "INSERT INTO accounts(user_id, plan, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(user_id) DO UPDATE SET plan = excluded.plan, updated_at = excluded.updated_at",
                        (user_id, plan, time.time()),
                    )
                    db.commit()
                    self._json(200, {"user_id": user_id, "plan": plan, "billing": "none"})
                return
            self._json(404, {"error": "not_found", "message": "API route не знайдено."})
        except APIError as error:
            self._json(error.status, {"error": error.code, "message": str(error)})
        except (sqlite3.Error, OSError) as error:
            self._json(500, {"error": "internal_error", "message": "Помилка Cloud Core."})

    def _login_form(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 16_384:
                raise APIError(400, "invalid_form", "Некоректна форма входу.")
            form = parse_qs(self.rfile.read(length).decode("utf-8"), strict_parsing=True)
            username = form.get("username", [""])[0]
            password = form.get("password", [""])[0]
            users = configured_users()
            expected = users.get(username)
            if not expected or not secrets.compare_digest(password, expected):
                raise APIError(401, "invalid_credentials", "Неправильне ім'я користувача або пароль.")
            token, _ = create_auth_token(username)
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", auth_cookie_header(self, token))
            self.send_header("Content-Length", "0")
            self.end_headers()
        except APIError as error:
            self._json(error.status, {"error": error.code, "message": str(error)})
        except (UnicodeDecodeError, ValueError) as error:
            self._json(400, {"error": "invalid_form", "message": "Некоректна форма входу."})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        match = re.fullmatch(r"/api/sessions/([^/]+)", path)
        if not match:
            self._json(404, {"error": "not_found", "message": "API route не знайдено."})
            return
        try:
            user_id = self._user_id()
            result = stop_session(user_id, unquote(match.group(1)))
            self._json(200, result)
        except APIError as error:
            self._json(error.status, {"error": error.code, "message": str(error)})
        except sqlite3.Error:
            self._json(500, {"error": "internal_error", "message": "Помилка сховища Cloud Core."})

    def _static(self, raw_path: str) -> None:
        relative = unquote(raw_path).lstrip("/") or "index.html"
        if relative == "favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if relative not in {"index.html", "styles.css", "titan-app.js"}:
            self._json(404, {"error": "not_found", "message": "Файл не знайдено."})
            return
        requested = ROOT / relative
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
        }.get(requested.suffix, "application/octet-stream")
        body = requested.read_bytes()
        set_guest_cookie = None
        if relative == "index.html":
            try:
                authenticated_user(self)
            except APIError:
                if getattr(self.server, "allow_guest_auth", False):
                    guest_id = f"guest-{uuid.uuid4().hex}"
                    set_guest_cookie, _ = create_auth_token(guest_id)
                elif configured_users():
                    body = body.replace(
                        b'<dialog class="login-dialog" id="loginDialog"',
                        b'<dialog open class="login-dialog" id="loginDialog"',
                    )
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if relative == "index.html":
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
                "media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
            )
            self.send_header("Cache-Control", "no-store")
        if set_guest_cookie:
            self.send_header("Set-Cookie", auth_cookie_header(self, set_guest_cookie))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Запустити локальний TITAN Cloud Core прототип")
    parser.add_argument("--host", default="127.0.0.1", help="За замовчуванням доступний лише локально")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--tls-certfile",
        default=os.environ.get("TITAN_TLS_CERTFILE"),
        help="PEM сертифікат TLS; обов'язковий для нелокального bind",
    )
    parser.add_argument(
        "--tls-keyfile",
        default=os.environ.get("TITAN_TLS_KEYFILE"),
        help="PEM приватний ключ TLS; обов'язковий для нелокального bind",
    )
    arguments = parser.parse_args()
    try:
        users = configured_users()
    except ValueError as error:
        parser.error(str(error))
    bind_is_loopback = is_loopback_host(arguments.host)
    if not bind_is_loopback and (not arguments.tls_certfile or not arguments.tls_keyfile):
        parser.error("Нелокальний bind потребує TLS: задайте --tls-certfile і --tls-keyfile.")
    if not bind_is_loopback and not users:
        parser.error("Нелокальний bind потребує облікові записи у TITAN_AUTH_USERS.")
    if not users and os.environ.get("TITAN_ALLOW_GUEST", "1") != "1":
        parser.error("Без TITAN_AUTH_USERS локальна автентифікація потребує TITAN_ALLOW_GUEST=1.")
    node_token = os.environ.get("TITAN_NODE_TOKEN", "")
    if node_token and len(node_token) < 32:
        parser.error("TITAN_NODE_TOKEN має містити щонайменше 32 символи.")
    initialize_db()
    server = ThreadingHTTPServer((arguments.host, arguments.port), TitanHandler)
    server.allow_guest_auth = (
        bind_is_loopback and not users and os.environ.get("TITAN_ALLOW_GUEST", "1") == "1"
    )
    server.node_token = node_token
    server.tls_enabled = bool(arguments.tls_certfile and arguments.tls_keyfile)
    scheme = "http"
    if arguments.tls_certfile and arguments.tls_keyfile:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(arguments.tls_certfile, arguments.tls_keyfile)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    print(f"TITAN Cloud Core ({scheme}) {arguments.host}:{arguments.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
