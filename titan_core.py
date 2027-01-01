#!/usr/bin/env python3
"""Local-only TITAN Cloud Core prototype; it does not launch games or rent GPUs."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("TITAN_DB", ROOT / "titan-core.sqlite3"))
ACCESS_SECONDS = max(1, int(os.environ.get("TITAN_ACCESS_SECONDS", 9 * 60 * 60)))
REST_SECONDS = max(1, int(os.environ.get("TITAN_REST_SECONDS", 3 * 60 * 60)))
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
                ended_at REAL
            );
            CREATE INDEX IF NOT EXISTS sessions_user_status
                ON sessions(user_id, status);
            """
        )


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
        "mode": "local_prototype",
        "game_execution": False,
        "remote_streaming": False,
        "gpu_detection": "nvidia-smi + Linux PCI sysfs",
        "gpus": gpus,
        "gpu_count": len(gpus),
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
        ],
    }


class APIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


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
        db.execute(
            "INSERT INTO sessions(session_id, user_id, game_id, status, mode, started_at) "
            "VALUES (?, ?, ?, 'active', 'demo_record_only', ?)",
            (session_id, user_id, game_id, now),
        )
        db.commit()
        return {
            "id": session_id,
            "user_id": user_id,
            "game_id": game_id,
            "status": "active",
            "mode": "demo_record_only",
            "game_started": False,
            "stream_started": False,
            "started_at": utc_iso(now),
            "message": "Створено лише тестовий запис сесії; гра й віддалений стрим не запущені.",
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
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise APIError(400, "invalid_content_length", "Некоректна довжина запиту.") from exc
        if length < 0 or length > 16_384:
            raise APIError(413, "body_too_large", "Запит завеликий.")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise APIError(400, "invalid_json", "Очікується коректний JSON.") from exc
        if not isinstance(data, dict):
            raise APIError(400, "invalid_body", "Тіло запиту має бути JSON-об'єктом.")
        return data

    def _user_id(self, data: dict | None = None) -> str:
        raw = data.get("user_id") if data is not None else parse_user_id(self.path)
        return require_user_id(raw)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/status":
                self._json(200, status_payload())
                return
            if path == "/api/games":
                self._json(200, {"games": GAMES})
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
            if path.startswith("/api/"):
                self._json(404, {"error": "not_found", "message": "API route не знайдено."})
                return
            self._static(path)
        except APIError as error:
            self._json(error.status, {"error": error.code, "message": str(error)})
        except (sqlite3.Error, OSError) as error:
            self._json(500, {"error": "internal_error", "message": str(error)})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            data = self._body()
            user_id = self._user_id(data)
            if path == "/api/sessions":
                self._json(201, create_session(user_id, data.get("game_id")))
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
            self._json(500, {"error": "internal_error", "message": str(error)})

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
        except (sqlite3.Error, OSError) as error:
            self._json(500, {"error": "internal_error", "message": str(error)})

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
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def parse_user_id(path: str) -> str | None:
    query = urlparse(path).query
    for item in query.split("&"):
        key, separator, value = item.partition("=")
        if key == "user_id" and separator:
            return unquote(value)
    return None


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Запустити локальний TITAN Cloud Core прототип")
    parser.add_argument("--host", default="127.0.0.1", help="За замовчуванням доступний лише локально")
    parser.add_argument("--port", type=int, default=8000)
    arguments = parser.parse_args()
    initialize_db()
    server = ThreadingHTTPServer((arguments.host, arguments.port), TitanHandler)
    print(f"TITAN Cloud Core (demo) http://{arguments.host}:{arguments.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
