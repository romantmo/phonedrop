"""PhoneDrop — чат между телефоном и твоими компьютерами по QR-коду.

Как это устроено (похоже на WhatsApp Web):
- Телефон — это «аккаунт». Он получает секретный ключ при первом сканировании QR-кода.
- Компьютер подключается к телефону по одноразовому QR-коду. У каждого компьютера свой чат.
- Режим компьютера:
    «чужой»  — переписка удаляется через минуту после закрытия вкладки (по умолчанию);
    «мой»    — компьютер запоминается, переписка сохраняется (файлы — 30 дней).
- Новые сообщения приходят мгновенно (WebSocket), а если приложение закрыто — push-уведомлением.
- Данные хранятся в SQLite и папке с файлами (DATA_DIR) и переживают перезапуск сервера.

Модель безопасности описана в SECURITY.md.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sqlite3
import time
import uuid
import zipfile
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
import qrcode
import qrcode.image.svg
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response,
)
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.datastructures import Headers, UploadFile

from . import mailcheck, nettools
from .i18n import LANG_COOKIE, T, pick_lang, tr

STATIC_DIR = Path(__file__).parent / "static"
PC_COOKIE = "pd_pc"
PHONE_COOKIE = "pd_phone"
ROLE_HEADER = "x-pd-role"
ROOM_COOKIE = "pd_rg"  # собеседник в «чате с человеком» (без регистрации)
ROLES = ("pc", "phone", "room")
MODES = ("temp", "remember")
MB = 1024 * 1024
DAY = 86400
MAX_TEXT_CHARS = 20_000
MAX_DEVICES = 10
MAX_VOICE_SEC = 600
PHONE_COOKIE_DAYS = 365
ROOM_INVITE_HOURS = 24   # одноразовый код приглашения в чат действует сутки
MAX_ROOMS = 50
MAX_VOICE_MB = 50
CONVERTED_MAX = 1024 * MB     # результат конвертации — не больше 1 ГБ
PUSH_HOSTS = ("fcm.googleapis.com", "android.googleapis.com", "push.services.mozilla.com",
              "push.apple.com", "notify.windows.com")

# Что можно показывать прямо в браузере. Всё остальное (html, svg, exe...) — только скачивание.
INLINE_SAFE_PREFIXES = ("video/", "audio/")
INLINE_SAFE_TYPES = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
    "application/pdf",
    "text/plain",
}


def viewable(mime: str | None) -> bool:
    """Можно ли открыть файл прямо в браузере (а не только скачать)."""
    mime = mime or ""
    return mime in INLINE_SAFE_TYPES or mime.startswith(INLINE_SAFE_PREFIXES)


# Как защищаем открытый файл. Обычно — «песочница»: даже если в файле спрятан скрипт,
# он не запустится и не получит доступ к сайту. Но встроенный просмотрщик PDF в Chrome
# в песочнице не работает, поэтому PDF отдаём без неё. Это безопасно: PDF не может
# стать веб-страницей (точный тип + nosniff), а его собственные скрипты браузер
# выполняет отдельно от сайта, без доступа к cookie и нашим API.
def file_csp(mime: str) -> str | None:
    return None if mime == "application/pdf" else "sandbox"


# ------------------------------------------------------------ конвертация
# Документы, которые конвертер умеет превращать в PDF (через LibreOffice).
OFFICE_EXTS = {
    "doc", "docx", "docm", "odt", "rtf",
    "xls", "xlsx", "xlsm", "ods", "csv",
    "ppt", "pptx", "pps", "ppsx", "odp",
}
HEIC_EXTS = {"heic", "heif"}
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "bmp", "tif", "tiff", "avif"} | HEIC_EXTS
TOOL_OPS = ("office-pdf", "images-pdf", "merge-pdf", "pdf-images", "images-jpg", "compress-pdf",
            # v2.2: фото — размер и формат; страницы PDF (превью, правка); пароль; подпись
            "images-convert", "pdf-thumbs", "pdf-pages", "pdf-protect", "pdf-unprotect", "pdf-sign",
            "pdf-fields", "pdf-fill")
PDF_ONE_OPS = ("pdf-images", "compress-pdf", "pdf-thumbs", "pdf-pages", "pdf-protect", "pdf-unprotect", "pdf-fields")
IMAGE_EXT_MIME = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


def file_ext(name: str | None) -> str:
    return Path(name or "").suffix.lower().lstrip(".")


def stem(name: str | None) -> str:
    return Path(name or "file").stem or "file"


def is_image(name: str | None, mime: str | None) -> bool:
    if mime == "image/svg+xml" or file_ext(name) == "svg":
        return False  # SVG — это код, а не фото
    return (mime or "").startswith("image/") or file_ext(name) in IMAGE_EXTS


def is_pdf(name: str | None, mime: str | None) -> bool:
    return mime == "application/pdf" or file_ext(name) == "pdf"


def convert_to(name: str | None, mime: str | None) -> str | None:
    """Во что можно превратить файл прямо в чате: Word/Excel/PowerPoint → PDF, HEIC → JPG."""
    ext = file_ext(name)
    if ext in OFFICE_EXTS:
        return "pdf"
    if ext in HEIC_EXTS or mime in ("image/heic", "image/heif"):
        return "jpg"
    return None

# Content-Security-Policy: браузер выполняет только наши скрипты и стили с этого же сайта.
# Даже если кто-то пришлёт в чат текст со скриптом, он не запустится.
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' blob: data:; media-src 'self' blob:; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; "
    "manifest-src 'self'; worker-src 'self'; connect-src 'self' https://speed.cloudflare.com"
)
HOST_RE = re.compile(r"[A-Za-z0-9.\-:\[\]]+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id          TEXT PRIMARY KEY,
    token_hash  TEXT UNIQUE NOT NULL,
    created     REAL NOT NULL,
    last_active REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id            TEXT PRIMARY KEY,
    token_hash    TEXT UNIQUE NOT NULL,
    account_id    TEXT REFERENCES accounts(id) ON DELETE CASCADE,
    label         TEXT NOT NULL,
    mode          TEXT NOT NULL DEFAULT 'temp',
    created       REAL NOT NULL,
    last_seen     REAL NOT NULL,
    pair_hash     TEXT UNIQUE,
    pair_expires  REAL NOT NULL DEFAULT 0,
    used_bytes    INTEGER NOT NULL DEFAULT 0,
    phone_read_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id        TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    sender    TEXT NOT NULL,
    kind      TEXT NOT NULL,
    created   REAL NOT NULL,
    text      TEXT,
    name      TEXT,
    size      INTEGER NOT NULL DEFAULT 0,
    mime      TEXT,
    duration  REAL,
    expired   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS messages_by_device ON messages(device_id, created);
CREATE TABLE IF NOT EXISTS push_subs (
    endpoint TEXT PRIMARY KEY,
    owner    TEXT NOT NULL,
    p256dh   TEXT NOT NULL,
    auth     TEXT NOT NULL,
    created  REAL NOT NULL,
    lang     TEXT NOT NULL DEFAULT 'ru'
);
CREATE INDEX IF NOT EXISTS push_by_owner ON push_subs(owner);
CREATE TABLE IF NOT EXISTS tool_results (
    id      TEXT PRIMARY KEY,
    owner   TEXT NOT NULL,
    name    TEXT NOT NULL,
    mime    TEXT NOT NULL,
    size    INTEGER NOT NULL,
    created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_results_by_owner ON tool_results(owner, created);
CREATE TABLE IF NOT EXISTS transfers (
    id         TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    from_dev   TEXT,
    from_label TEXT NOT NULL,
    to_dev     TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    mime       TEXT,
    received   INTEGER NOT NULL DEFAULT 0,
    created    REAL NOT NULL,
    done       REAL
);
CREATE INDEX IF NOT EXISTS transfers_by_account ON transfers(account_id);
-- Кому разрешён вход через Google (кроме админов из ALLOWED_EMAILS). Добавляет админ в приложении.
CREATE TABLE IF NOT EXISTS allowed_users (
    email    TEXT PRIMARY KEY,
    added_by TEXT,
    created  REAL NOT NULL
);
-- Чаты с людьми: владелец (аккаунт) + один собеседник без регистрации.
CREATE TABLE IF NOT EXISTS rooms (
    id             TEXT PRIMARY KEY,
    account_id     TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    title          TEXT NOT NULL,
    owner_name     TEXT NOT NULL,
    guest_hash     TEXT,
    invite_code    TEXT UNIQUE,
    invite_token   TEXT UNIQUE,
    invite_expires REAL NOT NULL DEFAULT 0,
    created        REAL NOT NULL,
    last_activity  REAL NOT NULL,
    joined         REAL,
    owner_read_at  REAL NOT NULL DEFAULT 0,
    guest_read_at  REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS rooms_by_account ON rooms(account_id);
CREATE INDEX IF NOT EXISTS rooms_by_guest ON rooms(guest_hash);
CREATE TABLE IF NOT EXISTS room_messages (
    id       TEXT PRIMARY KEY,
    room_id  TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
    sender   TEXT NOT NULL,
    kind     TEXT NOT NULL,
    created  REAL NOT NULL,
    text     TEXT,
    name     TEXT,
    size     INTEGER NOT NULL DEFAULT 0,
    mime     TEXT,
    duration REAL,
    received INTEGER NOT NULL DEFAULT 0,
    done     REAL,
    expired  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS room_messages_by_room ON room_messages(room_id, created);
CREATE TABLE IF NOT EXISTS scan_pages (
    id      TEXT PRIMARY KEY,
    owner   TEXT NOT NULL,
    name    TEXT NOT NULL,
    created REAL NOT NULL
);

-- v2.3: одноразовые ссылки для паролей. Сервер хранит ТОЛЬКО шифровку: ключ живёт в ссылке после «#»
-- и на сервер не попадает. После открытия шифровка стирается, остаётся отметка «открыта» для автора.
CREATE TABLE IF NOT EXISTS secrets (
    id      TEXT PRIMARY KEY,
    owner   TEXT NOT NULL,
    label   TEXT NOT NULL DEFAULT '',
    iv      TEXT,
    ct      TEXT,
    notify  INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL,
    expires REAL NOT NULL,
    opened  REAL
);
CREATE INDEX IF NOT EXISTS secrets_by_owner ON secrets(owner);
-- v2.6: человек с СВОИМ аккаунтом вошёл в чужой чат по коду (например, жена в чат мужа).
-- Тогда уведомления и звонки этого чата приходят и на его аккаунт — иначе iPhone молчит:
-- подписка на push у него записана на аккаунт, а не на «собеседника».
-- Связь появляется, только когда ОДИН И ТОТ ЖЕ браузер предъявил оба ключа.
CREATE TABLE IF NOT EXISTS guest_links (
    guest_hash TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    created    REAL NOT NULL
);
"""


def _env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def token_hash(token: str) -> str:
    # В базе лежат только хэши ключей: даже утечка базы не даст войти в чужой чат.
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------- настройки


@dataclass
class Settings:
    """Все настройки берутся из переменных окружения — удобно для Docker."""

    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "/tmp/phonedrop")))
    public_url: str = field(default_factory=lambda: os.getenv("PUBLIC_URL", "").rstrip("/"))
    max_upload_mb: int = field(default_factory=lambda: _env_int("MAX_UPLOAD_MB", 500))
    chat_quota_mb: int = field(default_factory=lambda: _env_int("CHAT_QUOTA_MB", 4096))
    min_free_disk_mb: int = field(default_factory=lambda: _env_int("MIN_FREE_DISK_MB", 2048))
    file_ttl_days: int = field(default_factory=lambda: _env_int("FILE_TTL_DAYS", 30))
    remember_days: int = field(default_factory=lambda: _env_int("REMEMBER_DAYS", 90))
    pc_grace_sec: int = field(default_factory=lambda: _env_int("PC_GRACE_SEC", 60))
    pair_ttl_sec: int = field(default_factory=lambda: _env_int("PAIR_TTL_SEC", 300))
    max_pending: int = field(default_factory=lambda: _env_int("MAX_PENDING", 500))
    devices_per_ip: int = field(default_factory=lambda: _env_int("DEVICES_PER_IP_PER_10MIN", 30))
    sends_per_min: int = field(default_factory=lambda: _env_int("SENDS_PER_MIN", 120))
    vapid_subject: str = field(default_factory=lambda: os.getenv("VAPID_SUBJECT", ""))
    cleanup_interval_sec: int = field(default_factory=lambda: _env_int("CLEANUP_INTERVAL_SEC", 30))
    # Конвертер — отдельный контейнер во внутренней сети (см. converter/main.py).
    converter_url: str = field(default_factory=lambda: os.getenv("CONVERTER_URL", "http://converter:8001"))
    tool_max_mb: int = field(default_factory=lambda: _env_int("TOOL_MAX_MB", 100))
    tool_ttl_min: int = field(default_factory=lambda: _env_int("TOOL_TTL_MIN", 30))
    tools_per_min: int = field(default_factory=lambda: _env_int("TOOLS_PER_MIN", 20))
    # Передачи между компьютерами: большие файлы по частям, хранятся сутки.
    transfer_max_mb: int = field(default_factory=lambda: _env_int("TRANSFER_MAX_MB", 10240))
    transfer_quota_mb: int = field(default_factory=lambda: _env_int("TRANSFER_QUOTA_MB", 20480))
    transfer_ttl_hours: int = field(default_factory=lambda: _env_int("TRANSFER_TTL_HOURS", 24))
    transfer_chunk_mb: int = field(default_factory=lambda: _env_int("TRANSFER_CHUNK_MB", 8))
    # Чаты с людьми: файлы живут TRANSFER_TTL_HOURS, чат без активности закрывается через ROOM_IDLE_DAYS.
    room_idle_days: int = field(default_factory=lambda: _env_int("ROOM_IDLE_DAYS", 30))
    # Вход через Google. Ключи лежат только на сервере (файл .env), не в GitHub.
    google_client_id: str = field(default_factory=lambda: os.getenv("GOOGLE_CLIENT_ID", ""))
    google_client_secret: str = field(default_factory=lambda: os.getenv("GOOGLE_CLIENT_SECRET", ""))
    allowed_emails: set = field(default_factory=lambda: {
        e.strip().lower() for e in os.getenv("ALLOWED_EMAILS", "").split(",") if e.strip()})

    # Звонки (v2.1): TURN-сервер coturn пересылает звук и видео, если браузеры не видят друг друга напрямую.
    # Секрет общий с coturn (--static-auth-secret), лежит только в .env на сервере. Нет секрета — звонки
    # всё равно работают, но только когда устройства могут соединиться напрямую (например, одна Wi-Fi сеть).
    turn_secret: str = field(default_factory=lambda: os.getenv("TURN_SECRET", ""))
    turn_host: str = field(default_factory=lambda: os.getenv("TURN_HOST", ""))
    turn_port: int = field(default_factory=lambda: _env_int("TURN_PORT", 3478))
    call_ring_sec: float = field(default_factory=lambda: _env_int("CALL_RING_SEC", 45))
    call_rering_sec: float = field(default_factory=lambda: _env_int("CALL_RERING_SEC", 5))  # v2.6.2: iPhone звенит только уведомлениями — чаще
    # Инструменты сисадмина (v2.3). Внутренние адреса проверять нельзя; 1 — только для автотестов.
    net_allow_private: bool = field(default_factory=lambda: os.getenv("NET_ALLOW_PRIVATE", "") == "1")
    # v2.4: VirusTotal (ключ только в .env, бесплатный — для личного использования) и антивирус ClamAV.
    vt_api_key: str = field(default_factory=lambda: os.getenv("VT_API_KEY", ""))
    clamav_host: str = field(default_factory=lambda: os.getenv("CLAMAV_HOST", "clamav"))
    clamav_port: int = field(default_factory=lambda: _env_int("CLAMAV_PORT", 3310))
    mail_max_mb: int = field(default_factory=lambda: _env_int("MAIL_MAX_MB", 25))
    # v2.5 (аудит): на сервере REQUIRE_LOGIN=1 — без входа через Google приложение НЕ запускается,
    # а не открывает регистрацию всем (если ключи Google вдруг пропадут из .env).
    require_login: bool = field(default_factory=lambda: os.getenv("REQUIRE_LOGIN", "") == "1")
    # Push-уведомления отправляем только настоящим push-сервисам браузеров (иначе сервер можно
    # заставить слать запросы куда угодно).
    push_hosts: tuple = field(default_factory=lambda: tuple(
        h.strip().lower() for h in os.getenv("PUSH_HOSTS", ",".join(PUSH_HOSTS)).split(",") if h.strip()))
    # Адреса самого сервера: сетевые инструменты не должны ходить на него в обход файрвола Hetzner.
    net_block: tuple = field(default_factory=lambda: tuple(
        x.strip() for x in os.getenv("NET_BLOCK_IPS", "").split(",") if x.strip()))

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def login_required(self) -> bool:
        # Как только включён вход через Google, новые телефоны без него аккаунт не получают.
        return self.google_enabled or self.require_login


class PushGone(Exception):
    """Подписка на уведомления больше не действует (браузер её удалил)."""


# ------------------------------------------------------------- хранилище


class Store:
    """База SQLite + файлы на диске + живые WebSocket-соединения."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.files_root = settings.data_dir / "files"
        self.tools_root = settings.data_dir / "tools"  # результаты инструментов (живут 30 минут)
        self.tmp_root = settings.data_dir / "tmp"
        self.transfers_root = settings.data_dir / "transfers"
        self.transfer_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.converter_transport = None  # в тестах сюда подставляется конвертер «в памяти»
        self.google_transport = None     # в тестах — «поддельный Google»
        self.preview_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.db: sqlite3.Connection | None = None
        self.pc_sockets: dict[str, set[WebSocket]] = defaultdict(set)  # компьютер -> соединения
        self.phone_sockets: dict[str, set[WebSocket]] = defaultdict(set)  # аккаунт -> соединения
        self.room_sockets: dict[str, dict[WebSocket, str]] = defaultdict(dict)  # чат с человеком -> {соединение: "owner"|"guest"}
        self.vapid = None
        self.vapid_public = ""
        self.push_sender = self._send_webpush
        self.push_tasks: set[asyncio.Task] = set()
        self.calls: dict[str, dict] = {}            # идущие звонки — только в памяти, в базу не пишем
        self.call_tasks: set[asyncio.Task] = set()  # таймеры «никто не ответил»

    # ---------- запуск
    def open(self) -> None:
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.files_root.mkdir(parents=True, exist_ok=True)
        self.tools_root.mkdir(parents=True, exist_ok=True)
        self.transfers_root.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(self.tmp_root, ignore_errors=True)  # остатки прерванных конвертаций
        self.tmp_root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            self.settings.data_dir / "phonedrop.db", check_same_thread=False, isolation_level=None
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()
        # После перезапуска (например, деплоя) даём «чужим» компьютерам время переподключиться.
        self.run("UPDATE devices SET last_seen=? WHERE mode='temp' OR account_id IS NULL", time.time())
        self._load_vapid()
        self._load_secret()

    def _migrate(self) -> None:
        """Новые колонки для уже существующей базы (на сервере база живёт между версиями)."""
        def add(table: str, column: str, ddl: str) -> None:
            if column not in {r["name"] for r in self.q(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
        add("accounts", "google_sub", "google_sub TEXT")
        add("accounts", "email", "email TEXT")
        add("devices", "place", "place TEXT NOT NULL DEFAULT ''")  # v1.9: где стоит компьютер — дом / работа
        add("push_subs", "lang", "lang TEXT NOT NULL DEFAULT 'ru'")  # v2.0: уведомления на языке человека
        # v1.8: «Посылки» и «Попросить файлы» заменены чатами с людьми — убираем их таблицы и файлы.
        for table in ("share_sessions", "share_access", "share_files", "shares"):
            self.db.execute(f"DROP TABLE IF EXISTS {table}")
        for f in self.transfers_root.glob("s-*"):
            f.unlink(missing_ok=True)
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS accounts_by_google ON accounts(google_sub) "
                        "WHERE google_sub IS NOT NULL")

    def close(self) -> None:
        if self.db:
            self.db.close()

    def _load_secret(self) -> None:
        # Секрет сервера: им «подписываются» отпечатки ссылок и кодов посылок.
        path = self.settings.data_dir / "secret.key"
        if not path.exists():
            path.write_bytes(secrets.token_bytes(32))
            path.chmod(0o600)
        self.secret = path.read_bytes()

    def keyed_hash(self, value: str) -> str:
        return hmac.new(self.secret, value.encode(), hashlib.sha256).hexdigest()

    def _load_vapid(self) -> None:
        # Ключ VAPID подписывает наши push-уведомления. Создаётся один раз и хранится в DATA_DIR.
        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid01

        path = self.settings.data_dir / "vapid_private.pem"
        if path.exists():
            self.vapid = Vapid01.from_file(str(path))
        else:
            self.vapid = Vapid01()
            self.vapid.generate_keys()
            path.write_bytes(self.vapid.private_pem())
            path.chmod(0o600)
        raw = self.vapid.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self.vapid_public = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    # ---------- SQL-помощники
    def q(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.db.execute(sql, args).fetchone()

    def run(self, sql: str, *args) -> int:
        return self.db.execute(sql, args).rowcount

    # ---------- аккаунты и компьютеры
    def account_by_token(self, token: str | None) -> sqlite3.Row | None:
        return self.one("SELECT * FROM accounts WHERE token_hash=?", token_hash(token)) if token else None

    def device_by_token(self, token: str | None) -> sqlite3.Row | None:
        return self.one("SELECT * FROM devices WHERE token_hash=?", token_hash(token)) if token else None

    def device(self, device_id: str) -> sqlite3.Row | None:
        return self.one("SELECT * FROM devices WHERE id=?", device_id)

    def create_device(self, label: str) -> tuple[sqlite3.Row, str]:
        pending = self.one("SELECT COUNT(*) AS n FROM devices WHERE account_id IS NULL")["n"]
        if pending >= self.settings.max_pending:
            raise HTTPException(503, "Сервер перегружен, попробуй через пару минут")
        token = secrets.token_urlsafe(32)
        did = uuid.uuid4().hex
        now = time.time()
        self.run(
            "INSERT INTO devices (id, token_hash, label, mode, created, last_seen) VALUES (?,?,?,?,?,?)",
            did, token_hash(token), label, "temp", now, now,
        )
        return self.device(did), token

    def new_pair_code(self, device_id: str) -> tuple[str, float]:
        code = secrets.token_urlsafe(24)
        expires = time.time() + self.settings.pair_ttl_sec
        self.run("UPDATE devices SET pair_hash=?, pair_expires=? WHERE id=?", token_hash(code), expires, device_id)
        return code, expires

    def consume_pair_code(self, code: str, phone_token: str | None):
        """Одноразовый код из QR: после подключения он перестаёт работать.
        Возвращает (компьютер, аккаунт, новый ключ телефона или None, старые push-подписки или None)."""
        dev = self.one("SELECT * FROM devices WHERE pair_hash=?", token_hash(code)) if code else None
        if not dev or time.time() > dev["pair_expires"]:
            raise HTTPException(410, "Код недействителен или уже использован. Обнови страницу на компьютере")
        if dev["account_id"]:
            return self.relink_phone(dev, phone_token)
        now = time.time()
        account = self.account_by_token(phone_token)
        new_token = None
        if account is None:
            if self.settings.login_required:
                # Новый человек не может просто так завести аккаунт на твоём сервере — сначала вход через Google.
                raise HTTPException(401, "Сначала войди через Google — кнопка на главном экране приложения")
            account, new_token = self.create_account()
        count = self.one("SELECT COUNT(*) AS n FROM devices WHERE account_id=?", account["id"])["n"]
        if count >= MAX_DEVICES:
            raise HTTPException(409, T("Подключено максимум компьютеров ({MAX_DEVICES}). Отключи ненужные", MAX_DEVICES=MAX_DEVICES))
        changed = self.run(
            "UPDATE devices SET account_id=?, pair_hash=NULL, pair_expires=0, last_seen=? "
            "WHERE id=? AND account_id IS NULL",
            account["id"], now, dev["id"],
        )
        if not changed:
            raise HTTPException(410, "Код уже использован")
        self.run("UPDATE accounts SET last_active=? WHERE id=?", now, account["id"])
        return self.device(dev["id"]), account, new_token, None

    def link_pc(self, dev: sqlite3.Row, account: sqlite3.Row) -> sqlite3.Row:
        """Подключить компьютер к аккаунту без QR — после входа через Google на самом компьютере."""
        count = self.one("SELECT COUNT(*) AS n FROM devices WHERE account_id=?", account["id"])["n"]
        if count >= MAX_DEVICES:
            raise HTTPException(409, T("Подключено максимум компьютеров ({MAX_DEVICES}). Отключи ненужные", MAX_DEVICES=MAX_DEVICES))
        self.run("UPDATE devices SET account_id=?, pair_hash=NULL, pair_expires=0, last_seen=? "
                 "WHERE id=? AND account_id IS NULL", account["id"], time.time(), dev["id"])
        return self.device(dev["id"])

    def reattach_pc(self, chat: sqlite3.Row, code: str) -> tuple[sqlite3.Row, sqlite3.Row]:
        """«Переподключить компьютер» с телефона: браузер компьютера потерял вход
        (почистили cookie, другой браузер) и показывает новый QR. Телефон сканирует его,
        и этот браузер получает СТАРЫЙ чат со всей перепиской — новый пустой чат не создаётся.
        Возвращает (новое «пустое» устройство, которое исчезает; чат, который получил новый ключ)."""
        fresh = self.one("SELECT * FROM devices WHERE pair_hash=?", token_hash(code)) if code else None
        if not fresh or fresh["account_id"] or time.time() > fresh["pair_expires"]:
            raise HTTPException(410, "Код недействителен. Обнови страницу на компьютере и отсканируй новый QR")
        # Ключ браузера переносим на старый чат; старый ключ (если где-то остался) перестаёт работать.
        self.run("DELETE FROM devices WHERE id=?", fresh["id"])
        self.run("UPDATE devices SET token_hash=?, last_seen=? WHERE id=?", fresh["token_hash"], time.time(), chat["id"])
        return fresh, self.device(chat["id"])

    def relink_phone(self, dev: sqlite3.Row, phone_token: str | None):
        """Переподключение телефона через «свой» компьютер (телефон переустановили или сбросили).

        Телефон получает НОВЫЙ ключ от аккаунта этого компьютера — старый ключ перестаёт работать,
        поэтому у аккаунта всегда только один телефон. Если на новом телефоне уже были свои
        компьютеры, они переезжают в этот аккаунт — ничего не теряется."""
        if dev["mode"] != "remember":
            raise HTTPException(403, "Переподключать телефон можно только через «Мой компьютер»")
        now = time.time()
        target = self.one("SELECT * FROM accounts WHERE id=?", dev["account_id"])
        current = self.account_by_token(phone_token)
        self.run("UPDATE devices SET pair_hash=NULL, pair_expires=0 WHERE id=?", dev["id"])
        if current and current["id"] == target["id"]:
            return dev, target, None, None  # это и так тот же телефон
        if current and current["google_sub"] and not target["google_sub"]:
            # Телефон уже вошёл через Google, а компьютер — из «старого» аккаунта без Google:
            # переносим компьютеры старого аккаунта в Google-аккаунт, вход через Google сохраняется.
            total = self.one("SELECT COUNT(*) AS n FROM devices WHERE account_id IN (?,?)",
                             target["id"], current["id"])["n"]
            if total > MAX_DEVICES:
                raise HTTPException(409, T("Вместе получится больше {MAX_DEVICES} компьютеров. Отключи ненужные", MAX_DEVICES=MAX_DEVICES))
            old_subs = self.q("SELECT * FROM push_subs WHERE owner=?", f"acc:{target['id']}")
            for table in ("devices", "transfers", "rooms"):
                self.run(f"UPDATE {table} SET account_id=? WHERE account_id=?", current["id"], target["id"])
            self.run("DELETE FROM push_subs WHERE owner=?", f"acc:{target['id']}")
            self.delete_owner_tools(f"acc:{target['id']}")
            self.run("DELETE FROM accounts WHERE id=?", target["id"])
            return self.device(dev["id"]), current, None, old_subs
        target, new_token, old_subs = self.take_over_phone(target, current)
        return dev, target, new_token, old_subs

    def take_over_phone(self, target: sqlite3.Row, current: sqlite3.Row | None):
        """Этот телефон становится телефоном аккаунта target: новый ключ, старый телефон отключается.
        Если у телефона был свой аккаунт без Google — его компьютеры и посылки переезжают в target."""
        merge = current is not None and current["id"] != target["id"] and not current["google_sub"]
        if merge:
            total = self.one("SELECT COUNT(*) AS n FROM devices WHERE account_id IN (?,?)",
                             target["id"], current["id"])["n"]
            if total > MAX_DEVICES:
                raise HTTPException(409, T("Вместе получится больше {MAX_DEVICES} компьютеров. Отключи ненужные", MAX_DEVICES=MAX_DEVICES))
        old_subs = self.q("SELECT * FROM push_subs WHERE owner=?", f"acc:{target['id']}")
        self.run("DELETE FROM push_subs WHERE owner=?", f"acc:{target['id']}")  # старый телефон больше не получает
        new_token = secrets.token_urlsafe(32)
        self.run("UPDATE accounts SET token_hash=?, last_active=? WHERE id=?", token_hash(new_token), time.time(), target["id"])
        if merge:
            self.run("UPDATE devices SET account_id=? WHERE account_id=?", target["id"], current["id"])
            self.run("UPDATE transfers SET account_id=? WHERE account_id=?", target["id"], current["id"])
            self.run("UPDATE rooms SET account_id=? WHERE account_id=?", target["id"], current["id"])
            self.run("UPDATE push_subs SET owner=? WHERE owner=?", f"acc:{target['id']}", f"acc:{current['id']}")
            self.delete_owner_tools(f"acc:{current['id']}")
            self.run("DELETE FROM accounts WHERE id=?", current["id"])
        return self.one("SELECT * FROM accounts WHERE id=?", target["id"]), new_token, old_subs

    def create_account(self, google_sub: str | None = None, email: str | None = None) -> tuple[sqlite3.Row, str]:
        token = secrets.token_urlsafe(32)
        aid = uuid.uuid4().hex
        now = time.time()
        self.run("INSERT INTO accounts (id, token_hash, created, last_active, google_sub, email) VALUES (?,?,?,?,?,?)",
                 aid, token_hash(token), now, now, google_sub, email)
        return self.one("SELECT * FROM accounts WHERE id=?", aid), token

    def delete_device(self, device_id: str) -> None:
        for t in self.q("SELECT id FROM transfers WHERE to_dev=?", device_id):
            self.transfer_path(t["id"]).unlink(missing_ok=True)  # получателя нет — файл не нужен
        self.run("DELETE FROM push_subs WHERE owner=?", f"dev:{device_id}")
        self.run("DELETE FROM devices WHERE id=?", device_id)  # сообщения удалятся каскадом

    # ---------- пользователи (вход через Google)
    def email_allowed(self, email: str) -> bool:
        """Админы — из ALLOWED_EMAILS (файл .env на сервере), остальных добавляет админ в приложении."""
        admins = self.settings.allowed_emails
        if not admins and not self.one("SELECT 1 FROM allowed_users"):
            return True  # список не задан — вход открыт (так работает локальная разработка)
        return email in admins or bool(self.one("SELECT 1 FROM allowed_users WHERE email=?", email))

    def is_admin(self, acc: sqlite3.Row) -> bool:
        return bool(acc["email"]) and acc["email"] in self.settings.allowed_emails

    async def delete_account(self, acc: sqlite3.Row, reason: str) -> None:
        """Доступ закрыт: выходим на всех устройствах и удаляем всё, что принадлежит аккаунту."""
        for dev in self.q("SELECT * FROM devices WHERE account_id=?", acc["id"]):
            await self.close_device(dev, reason)
        for room in self.q("SELECT id FROM rooms WHERE account_id=?", acc["id"]):
            await self.close_room(room["id"], "room_closed")
        for t in self.q("SELECT id FROM transfers WHERE account_id=?", acc["id"]):
            self.delete_transfer(t["id"])
        for ws in list(self.phone_sockets.pop(acc["id"], set())):
            try:
                await ws.send_json({"type": "closed", "reason": reason})
                await ws.close(code=4000)
            except Exception:
                pass
        self.run("DELETE FROM push_subs WHERE owner=?", f"acc:{acc['id']}")
        self.delete_owner_tools(f"acc:{acc['id']}")
        self.run("DELETE FROM accounts WHERE id=?", acc["id"])

    def pc_online(self, device_id: str) -> bool:
        return bool(self.pc_sockets.get(device_id))

    def phone_online(self, account_id: str | None) -> bool:
        return bool(account_id and self.phone_sockets.get(account_id))

    # ---------- сообщения
    def message_public(self, row: sqlite3.Row) -> dict:
        data = {"id": row["id"], "chat_id": row["device_id"], "sender": row["sender"],
                "kind": row["kind"], "created": row["created"]}
        if row["kind"] == "text":
            data["text"] = row["text"]
            return data
        data.update(name=row["name"], size=row["size"], mime=row["mime"])
        if row["duration"] is not None:
            data["duration"] = row["duration"]
        if row["expired"]:
            data["expired"] = True
        else:
            data.update(url=f"/f/{row['id']}", download_url=f"/f/{row['id']}?dl=1",
                        viewable=viewable(row["mime"]))
            target = convert_to(row["name"], row["mime"])
            if target:
                data["convert_to"] = target
            if target == "pdf":
                data["preview_url"] = f"/f/{row['id']}/preview"
        return data

    def messages(self, device_id: str) -> list[dict]:
        rows = self.q(
            "SELECT * FROM (SELECT * FROM messages WHERE device_id=? ORDER BY created DESC LIMIT 1000) "
            "ORDER BY created", device_id,
        )
        return [self.message_public(r) for r in rows]

    def file_path(self, device_id: str, mid: str) -> Path:
        return self.files_root / device_id / mid

    def preview_path(self, device_id: str, mid: str) -> Path:
        return self.files_root / device_id / f"{mid}.preview.pdf"

    def remove_file(self, row: sqlite3.Row) -> None:
        self.file_path(row["device_id"], row["id"]).unlink(missing_ok=True)
        self.preview_path(row["device_id"], row["id"]).unlink(missing_ok=True)

    def tool_path(self, rid: str) -> Path:
        return self.tools_root / rid

    # ---------- передачи между компьютерами
    def transfer_path(self, tid: str) -> Path:
        return self.transfers_root / tid

    def delete_transfer(self, tid: str) -> None:
        self.transfer_path(tid).unlink(missing_ok=True)
        self.run("DELETE FROM transfers WHERE id=?", tid)
        self.transfer_locks.pop(tid, None)

    def transfer_public(self, row: sqlite3.Row, me: str) -> dict:
        target = self.device(row["to_dev"])
        data = {
            "id": row["id"], "name": row["name"], "size": row["size"], "mime": row["mime"],
            "received": row["received"], "done": bool(row["done"]), "created": row["created"],
            "expires": row["created"] + self.settings.transfer_ttl_hours * 3600,
            "from_label": row["from_label"], "to_label": target["label"] if target else "?",
            "direction": "in" if row["to_dev"] == me else "out",
            "peer": row["from_dev"] if row["to_dev"] == me else row["to_dev"],  # второй компьютер (для чата с ним)
        }
        if row["done"]:
            data["url"] = f"/x/{row['id']}"
        return data

    def account_used_bytes(self, account_id: str) -> int:
        a = self.one("SELECT COALESCE(SUM(size), 0) AS n FROM transfers WHERE account_id=?", account_id)["n"]
        c = self.one("SELECT COALESCE(SUM(m.size), 0) AS n FROM room_messages m JOIN rooms r ON r.id=m.room_id "
                     "WHERE r.account_id=? AND m.kind!='text' AND m.expired=0", account_id)["n"]
        return a + c

    def reserved_bytes(self) -> int:
        """Сколько ещё должно «доехать» во все незаконченные загрузки — это место уже занято."""
        a = self.one("SELECT COALESCE(SUM(size-received), 0) AS n FROM transfers WHERE done IS NULL")["n"]
        c = self.one("SELECT COALESCE(SUM(size-received), 0) AS n FROM room_messages WHERE done IS NULL")["n"]
        return a + c

    # ---------- чаты с людьми
    def room_path(self, mid: str) -> Path:
        return self.transfers_root / f"r-{mid}"

    def room_preview_path(self, mid: str) -> Path:
        return self.transfers_root / f"r-{mid}.preview.pdf"

    def remove_room_file(self, mid: str) -> None:
        self.room_path(mid).unlink(missing_ok=True)
        self.room_preview_path(mid).unlink(missing_ok=True)
        self.transfer_locks.pop(mid, None)

    def delete_room_message(self, row: sqlite3.Row) -> None:
        if row["kind"] != "text":
            self.remove_room_file(row["id"])
        self.run("DELETE FROM room_messages WHERE id=?", row["id"])

    def delete_room(self, rid: str) -> None:
        for row in self.q("SELECT id FROM room_messages WHERE room_id=? AND kind!='text'", rid):
            self.remove_room_file(row["id"])
        self.run("DELETE FROM rooms WHERE id=?", rid)  # сообщения удалятся каскадом

    def room_message_public(self, row: sqlite3.Row) -> dict:
        data = {"id": row["id"], "chat_id": row["room_id"], "sender": row["sender"],
                "kind": row["kind"], "created": row["created"]}
        if row["kind"] == "text":
            data["text"] = row["text"]
            return data
        data.update(name=row["name"], size=row["size"], mime=row["mime"])
        if row["duration"] is not None:
            data["duration"] = row["duration"]
        if row["expired"]:
            data["expired"] = True
        else:
            data.update(url=f"/r/{row['id']}", download_url=f"/r/{row['id']}?dl=1", viewable=viewable(row["mime"]),
                        expires=(row["done"] or row["created"]) + self.settings.transfer_ttl_hours * 3600)
            if convert_to(row["name"], row["mime"]) == "pdf":
                data["preview_url"] = f"/r/{row['id']}/preview"
        return data

    def room_online(self, rid: str, side: str) -> bool:
        return side in self.room_sockets.get(rid, {}).values()

    async def to_room(self, rid: str, message: dict, side: str | None = None) -> None:
        pool = self.room_sockets.get(rid, {})
        for ws, who in list(pool.items()):
            if side and who != side:
                continue
            try:
                await ws.send_json(message)
            except Exception:
                pool.pop(ws, None)

    async def kick_room(self, rid: str, side: str | None, reason: str) -> None:
        """Закрывает соединения чата (все или только одной стороны) с причиной."""
        pool = self.room_sockets.get(rid, {})
        for ws, who in list(pool.items()):
            if side and who != side:
                continue
            pool.pop(ws, None)
            try:
                await ws.send_json({"type": "closed", "reason": reason})
                await ws.close(code=4000)
            except Exception:
                pass

    async def to_account(self, account_id: str, message: dict) -> None:
        """Событие для всех устройств владельца: телефон и его компьютеры (обновить список чатов)."""
        await self.send_ws(self.phone_sockets.get(account_id, set()), message)
        for d in self.q("SELECT id FROM devices WHERE account_id=?", account_id):
            await self.send_ws(self.pc_sockets.get(d["id"], set()), message)

    async def close_room(self, rid: str, reason: str) -> None:
        room = self.one("SELECT * FROM rooms WHERE id=?", rid)
        for cid in [c for c, call in self.calls.items() if call["chat_id"] == rid]:
            self.calls.pop(cid, None)  # чат закрыли посреди звонка — звонок тоже заканчивается
        await self.kick_room(rid, None, reason)
        self.room_sockets.pop(rid, None)
        self.delete_room(rid)
        if room:
            await self.to_account(room["account_id"], {"type": "rooms_changed"})

    def scan_path(self, pid: str, kind: str) -> Path:
        # kind: "orig" — фото как есть, "work" — уменьшенная копия для быстрых превью
        return self.tools_root / f"scan-{pid}.{kind}"

    def remove_scan_page(self, pid: str) -> None:
        for kind in ("orig", "work"):
            self.scan_path(pid, kind).unlink(missing_ok=True)
        self.run("DELETE FROM scan_pages WHERE id=?", pid)

    def tool_public(self, row: sqlite3.Row) -> dict:
        return {"id": row["id"], "name": row["name"], "mime": row["mime"], "size": row["size"],
                "url": f"/t/{row['id']}", "download_url": f"/t/{row['id']}?dl=1",
                "viewable": viewable(row["mime"]), "expires": row["created"] + self.settings.tool_ttl_min * 60}

    def delete_message(self, row: sqlite3.Row) -> None:
        if row["kind"] != "text" and not row["expired"]:
            self.remove_file(row)
            self.run("UPDATE devices SET used_bytes=MAX(used_bytes-?,0) WHERE id=?", row["size"], row["device_id"])
        self.run("DELETE FROM messages WHERE id=?", row["id"])

    def chat_summary(self, dev: sqlite3.Row) -> dict:
        last = self.one("SELECT * FROM messages WHERE device_id=? ORDER BY created DESC LIMIT 1", dev["id"])
        unread = self.one(
            "SELECT COUNT(*) AS n FROM messages WHERE device_id=? AND sender='pc' AND created>?",
            dev["id"], dev["phone_read_at"],
        )["n"]
        return {
            "id": dev["id"],
            "label": dev["label"],
            "mode": dev["mode"],
            "place": dev["place"],
            "pc_online": self.pc_online(dev["id"]),
            "unread": unread,
            "last": {"sender": last["sender"], "preview": preview(last), "created": last["created"]} if last else None,
            "last_seen": dev["last_seen"],
        }

    def phone_chats(self, account_id: str) -> list[dict]:
        devs = self.q("SELECT * FROM devices WHERE account_id=?", account_id)
        chats = [self.chat_summary(d) for d in devs]
        chats.sort(key=lambda c: max(c["last"]["created"] if c["last"] else 0, c["last_seen"]), reverse=True)
        return chats

    # ---------- рассылка событий
    async def send_ws(self, sockets: set[WebSocket], message: dict) -> None:
        for ws in list(sockets):
            try:
                await ws.send_json(message)
            except Exception:
                sockets.discard(ws)

    async def to_chat(self, dev: sqlite3.Row, message: dict) -> None:
        await self.send_ws(self.pc_sockets.get(dev["id"], set()), message)
        if dev["account_id"]:
            await self.send_ws(self.phone_sockets.get(dev["account_id"], set()), message)

    async def presence(self, dev: sqlite3.Row) -> None:
        await self.to_chat(dev, {
            "type": "presence", "chat_id": dev["id"],
            "pc_online": self.pc_online(dev["id"]), "phone_online": self.phone_online(dev["account_id"]),
        })

    async def close_device(self, dev: sqlite3.Row, reason: str) -> None:
        """Отключает компьютер: удаляет его чат и файлы, сообщает обеим сторонам."""
        for ws in list(self.pc_sockets.pop(dev["id"], set())):
            try:
                await ws.send_json({"type": "closed", "reason": reason})
                await ws.close(code=4000)
            except Exception:
                pass
        if dev["account_id"]:
            await self.send_ws(self.phone_sockets.get(dev["account_id"], set()),
                               {"type": "chat_removed", "chat_id": dev["id"], "reason": reason})
        self.delete_device(dev["id"])
        self.delete_owner_tools(f"dev:{dev['id']}")
        # Файлы стираем в фоне: на большой папке это может занять время.
        await run_in_threadpool(shutil.rmtree, self.files_root / dev["id"], True)

    # ---------- push-уведомления
    def _send_webpush(self, info: dict, data: str, ttl: int = DAY) -> None:
        from pywebpush import WebPushException, webpush

        subject = self.settings.vapid_subject or (
            self.settings.public_url if self.settings.public_url.startswith("https://") else "mailto:admin@localhost"
        )
        try:
            # Urgency: high — доставить сразу, даже если телефон спит (иначе Android/iPhone
            # копят «обычные» push и выдают пачкой позже). Мы шлём только то, что человек увидит.
            webpush(info, data=data, vapid_private_key=self.vapid, vapid_claims={"sub": subject},
                    ttl=ttl, timeout=10, headers={"Urgency": "high"})
        except WebPushException as exc:
            if exc.response is not None and exc.response.status_code in (404, 410):
                raise PushGone() from exc
            raise

    def link_guest(self, guest_hash: str, account_id: str) -> None:
        if not self.one("SELECT 1 FROM guest_links WHERE guest_hash=? AND account_id=?", guest_hash, account_id):
            self.run("INSERT OR REPLACE INTO guest_links (guest_hash, account_id, created) VALUES (?,?,?)",
                     guest_hash, account_id, time.time())

    def linked_account(self, owner: str) -> str | None:
        """Аккаунт, на который ещё приходят уведомления собеседника «guest:…» (см. guest_links)."""
        if not owner.startswith("guest:"):
            return None
        row = self.one("SELECT account_id FROM guest_links WHERE guest_hash=?", owner[6:])
        return row["account_id"] if row else None

    def push_subs_of(self, owner: str) -> list[sqlite3.Row]:
        owners = [owner] + ([f"acc:{a}"] if (a := self.linked_account(owner)) else [])
        subs = {}
        for o in owners:
            for sub in self.q("SELECT * FROM push_subs WHERE owner=?", o):
                subs.setdefault(sub["endpoint"], sub)
        return list(subs.values())

    def push(self, owner: str, payload: dict, ttl: int = DAY) -> None:
        """ttl — сколько секунд push может ждать доставки (звонок через минуту уже не нужен)."""
        for sub in self.push_subs_of(owner):
            task = asyncio.create_task(self._push_one(sub, payload, ttl))
            self.push_tasks.add(task)
            task.add_done_callback(self.push_tasks.discard)

    async def _push_one(self, sub: sqlite3.Row, payload: dict, ttl: int = DAY) -> None:
        info = {"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}}
        try:
            lang = sub["lang"] if "lang" in sub.keys() else "ru"
            text = {k: tr(v, lang) for k, v in payload.items()}  # каждому — на его языке
            await run_in_threadpool(self.push_sender, info, json.dumps(text, ensure_ascii=False), ttl)
        except PushGone:
            self.run("DELETE FROM push_subs WHERE endpoint=?", sub["endpoint"])
        except Exception as exc:
            # Содержимое сообщений в логи не пишем — только тип ошибки, ответ push-сервиса и его имя.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            print(f"push error: {type(exc).__name__} {status or '-'} {urlsplit(sub['endpoint']).hostname or '-'}")

    async def flush_push(self) -> None:
        if self.push_tasks:
            await asyncio.gather(*list(self.push_tasks), return_exceptions=True)

    # ---------- автоматическая уборка
    async def cleanup(self) -> None:
        s = self.settings
        now = time.time()
        # 1) Компьютеры, которые так и не подключили (закрыли вкладку с QR-кодом).
        for dev in self.q("SELECT * FROM devices WHERE account_id IS NULL AND last_seen<?", now - s.pc_grace_sec):
            if not self.pc_online(dev["id"]):
                await self.close_device(dev, "pc_left")
        # 2) «Чужие» компьютеры: вкладку закрыли — удаляем переписку.
        for dev in self.q("SELECT * FROM devices WHERE mode='temp' AND account_id IS NOT NULL AND last_seen<?",
                          now - s.pc_grace_sec):
            if not self.pc_online(dev["id"]):
                await self.close_device(dev, "pc_left")
        # 3) «Свои» компьютеры, на которые давно не заходили.
        for dev in self.q("SELECT * FROM devices WHERE mode='remember' AND last_seen<?", now - s.remember_days * DAY):
            if not self.pc_online(dev["id"]):
                await self.close_device(dev, "expired")
        # 4) Файлы старше срока хранения: файл удаляем, сообщение оставляем с пометкой.
        for row in self.q("SELECT * FROM messages WHERE kind!='text' AND expired=0 AND created<?",
                          now - s.file_ttl_days * DAY):
            self.remove_file(row)
            self.run("UPDATE messages SET expired=1 WHERE id=?", row["id"])
            self.run("UPDATE devices SET used_bytes=MAX(used_bytes-?,0) WHERE id=?", row["size"], row["device_id"])
        # 5) Аккаунты без компьютеров, которыми давно не пользовались.
        for acc in self.q("SELECT * FROM accounts WHERE last_active<? AND NOT EXISTS "
                          "(SELECT 1 FROM devices WHERE account_id=accounts.id) AND NOT EXISTS "
                          "(SELECT 1 FROM rooms WHERE account_id=accounts.id)", now - s.file_ttl_days * DAY):
            if not self.phone_online(acc["id"]):
                self.run("DELETE FROM push_subs WHERE owner=?", f"acc:{acc['id']}")
                self.run("DELETE FROM accounts WHERE id=?", acc["id"])
        # 6) Результаты инструментов: хранятся недолго, только чтобы успеть скачать или поделиться.
        for row in self.q("SELECT * FROM tool_results WHERE created<?", now - s.tool_ttl_min * 60):
            self.tool_path(row["id"]).unlink(missing_ok=True)
            self.run("DELETE FROM tool_results WHERE id=?", row["id"])
        # 7а) Передачи между компьютерами: живут сутки (и недокачанные тоже).
        for row in self.q("SELECT id FROM transfers WHERE created<?", now - s.transfer_ttl_hours * 3600):
            self.delete_transfer(row["id"])
        # 8) Чаты с людьми: файлы живут сутки (недокачанные — тоже), текст остаётся.
        #    Чат, в котором 30 дней ничего не происходило, закрывается сам.
        ttl = now - s.transfer_ttl_hours * 3600
        for row in self.q("SELECT id FROM room_messages WHERE kind!='text' AND expired=0 AND done IS NOT NULL AND done<?", ttl):
            self.remove_room_file(row["id"])
            self.run("UPDATE room_messages SET expired=1 WHERE id=?", row["id"])
        for row in self.q("SELECT * FROM room_messages WHERE done IS NULL AND created<?", ttl):
            self.delete_room_message(row)
        for room in self.q("SELECT id FROM rooms WHERE last_activity<?", now - s.room_idle_days * DAY):
            await self.close_room(room["id"], "idle")
        # 7) Страницы сканера, с которыми давно ничего не делали.
        for row in self.q("SELECT id FROM scan_pages WHERE created<?", now - s.tool_ttl_min * 60):
            self.remove_scan_page(row["id"])
        # 9) Одноразовые ссылки: просроченные стираем, открытые — через сутки после открытия.
        self.run("DELETE FROM secrets WHERE expires<? OR (opened IS NOT NULL AND opened<?)", now, now - DAY)

    def delete_owner_tools(self, owner: str) -> None:
        for row in self.q("SELECT * FROM tool_results WHERE owner=?", owner):
            self.tool_path(row["id"]).unlink(missing_ok=True)
        self.run("DELETE FROM tool_results WHERE owner=?", owner)
        for row in self.q("SELECT id FROM scan_pages WHERE owner=?", owner):
            self.remove_scan_page(row["id"])


def preview(row: sqlite3.Row) -> str:
    if row["kind"] == "text":
        text = " ".join(row["text"].split())
        return text[:120] + ("…" if len(text) > 120 else "")
    if row["kind"] == "voice":
        return "🎤 Голосовое сообщение"
    mime = row["mime"] or ""
    icon = "🖼" if mime.startswith("image/") else "🎬" if mime.startswith("video/") else "📎"
    return f"{icon} {row['name']}"


class RateLimiter:
    """Простой ограничитель: не больше N действий за окно времени."""

    def __init__(self):
        self.hits: dict[str, deque] = defaultdict(deque)

    def hit(self, key: str, limit: int, window_sec: int) -> None:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > window_sec:
            q.popleft()
        if len(q) >= limit:
            raise HTTPException(429, "Слишком много запросов. Подожди немного и попробуй снова")
        q.append(now)

    def allow(self, key: str, limit: int, window_sec: int) -> bool:
        try:
            self.hit(key, limit, window_sec)
            return True
        except HTTPException:
            return False

    def prune(self) -> None:
        now = time.monotonic()
        for key in [k for k, q in self.hits.items() if not q or now - q[-1] > 3600]:
            del self.hits[key]


def make_qr_svg(data: str) -> str:
    img = qrcode.make(
        data,
        image_factory=qrcode.image.svg.SvgPathImage,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
    )
    return img.to_string(encoding="unicode")


def device_label(user_agent: str) -> str:
    ua = user_agent or ""
    if "Windows" in ua:
        system = "Windows"
    elif "Macintosh" in ua:
        system = "Mac"
    elif "CrOS" in ua:
        system = "Chromebook"
    elif "Linux" in ua and "Android" not in ua:
        system = "Linux"
    else:
        system = "Компьютер"
    for marker, name in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"),
                         ("Chrome/", "Chrome"), ("Safari/", "Safari")):
        if marker in ua:
            return f"{system} · {name}"
    return system


def clean_label(name: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", name or "").strip()
    if not name:
        raise HTTPException(400, "Название не может быть пустым")
    return name[:40]


def normalize_mime(content_type: str | None) -> str:
    mime = (content_type or "").split(";")[0].strip().lower()
    return mime if "/" in mime and mime != "application/octet-stream" else ""


def safe_filename(name: str | None) -> str:
    # Имя файла только для показа: на диске файл лежит под случайным id.
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return name[:150] or "file"


def copy_limited(src, dest: Path, limit: int) -> int | None:
    """Копирует загруженный файл на диск. None — если файл больше лимита."""
    total = 0
    with dest.open("wb") as out:
        while chunk := src.read(MB):
            total += len(chunk)
            if total > limit:
                return None
            out.write(chunk)
    return total


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# --------------------------------------------------------------- приложение


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    if settings.require_login and not (settings.google_enabled and settings.allowed_emails):
        # «Закрытый» отказ: лучше сайт не запустится (деплой покажет ошибку), чем откроется всем.
        raise RuntimeError("REQUIRE_LOGIN=1 but GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / ALLOWED_EMAILS are not set in .env")
    store = Store(settings)
    limiter = RateLimiter()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store.open()
        nettools.BLOCKED_NETS[:] = await nettools.own_networks(settings.public_url, settings.net_block)

        async def cleanup_loop():
            while True:
                await asyncio.sleep(settings.cleanup_interval_sec)
                try:
                    await store.cleanup()
                    limiter.prune()
                except Exception as exc:  # фоновая задача не должна падать
                    print(f"cleanup error: {exc}")

        task = asyncio.create_task(cleanup_loop())
        yield
        task.cancel()
        for t in list(store.call_tasks):
            t.cancel()
        await store.flush_push()
        store.close()

    app = FastAPI(title="PhoneDrop", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = store
    app.state.settings = settings
    app.state.limiter = limiter

    def lang_of(request: Request) -> str:
        return pick_lang(request.cookies.get(LANG_COOKIE), request.headers.get("accept-language"))

    @app.exception_handler(StarletteHTTPException)
    async def translated_error(request: Request, exc: StarletteHTTPException):
        """Ошибки уходят человеку на его языке (в коде они по-русски)."""
        detail = tr(exc.detail, lang_of(request))
        return JSONResponse({"detail": detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        h = response.headers
        host = request.headers.get("host", "")
        csp = CSP + (f" wss://{host} ws://{host}" if HOST_RE.fullmatch(host) else "")
        path = request.url.path
        if not path.startswith(("/f/", "/t/", "/s/", "/x/", "/r/")):  # для файлов политику ставят сами обработчики
            h.setdefault("Content-Security-Policy", csp)
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "no-referrer")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        h.setdefault("Permissions-Policy", "camera=(self), microphone=(self), geolocation=(self)")
        if path.startswith("/static/") or path in ("/sw.js", "/manifest.webmanifest"):
            h.setdefault("Cache-Control", "no-cache")  # всегда проверять свежую версию после деплоя
        else:
            # Ничего не оставлять в кэше браузера — важно на чужих рабочих компьютерах.
            h["Cache-Control"] = "no-store"
        return response

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # ------------------------------------------------------------- помощники

    def is_https(request: Request) -> bool:
        return request.url.scheme == "https" or settings.public_url.startswith("https://")

    def base_url(request: Request) -> str:
        return settings.public_url or str(request.base_url).rstrip("/")

    def check_origin(headers) -> None:
        # Защита от CSRF: запросы с чужих сайтов отклоняются.
        origin = headers.get("origin")
        if not origin:
            return
        allowed = {headers.get("host", "")}
        if settings.public_url:
            allowed.add(urlsplit(settings.public_url).netloc)
        if urlsplit(origin).netloc not in allowed:
            raise HTTPException(403, "Запрос с чужого сайта отклонён")

    def role_of(request: Request, only: str | None = None) -> str:
        check_origin(request.headers)
        role = request.headers.get(ROLE_HEADER)
        if role not in ROLES:
            raise HTTPException(400, "Нет заголовка X-PD-Role")
        if only and role != only:
            raise HTTPException(403, "Это действие недоступно")
        return role

    not_linked = HTTPException(401, "Нет подключения. Отсканируй QR-код на компьютере")

    def require_pc(request: Request, linked: bool = True) -> sqlite3.Row:
        role_of(request, "pc")
        dev = store.device_by_token(request.cookies.get(PC_COOKIE))
        if not dev or (linked and not dev["account_id"]):
            raise not_linked
        store.run("UPDATE devices SET last_seen=? WHERE id=?", time.time(), dev["id"])
        return dev

    def require_phone(request: Request) -> sqlite3.Row:
        role_of(request, "phone")
        acc = store.account_by_token(request.cookies.get(PHONE_COOKIE))
        if not acc or (acc["email"] and settings.google_enabled and not store.email_allowed(acc["email"])):
            raise not_linked
        store.run("UPDATE accounts SET last_active=? WHERE id=?", time.time(), acc["id"])
        return acc

    def phone_chat(acc: sqlite3.Row, chat_id: str | None) -> sqlite3.Row:
        dev = store.device(chat_id) if chat_id else None
        if not dev or dev["account_id"] != acc["id"]:
            raise HTTPException(404, "Чат не найден — возможно, компьютер отключили")
        return dev

    def set_pc_cookie(response, request: Request, token: str, mode: str) -> None:
        # «Чужой» компьютер: cookie живёт, пока открыт браузер. «Свой»: REMEMBER_DAYS.
        response.set_cookie(
            PC_COOKIE, token,
            max_age=settings.remember_days * DAY if mode == "remember" else None,
            httponly=True, samesite="strict", secure=is_https(request), path="/",
        )

    def set_phone_cookie(response, request: Request, token: str) -> None:
        # SameSite=Lax нужен для меню «Поделиться» на Android.
        response.set_cookie(
            PHONE_COOKIE, token, max_age=PHONE_COOKIE_DAYS * DAY,
            httponly=True, samesite="lax", secure=is_https(request), path="/",
        )

    def common_info() -> dict:
        return {
            "google": settings.google_enabled,
            "max_upload_mb": settings.max_upload_mb,
            "file_ttl_days": settings.file_ttl_days,
            "vapid_key": store.vapid_public,
        }

    def pc_state(request: Request, dev: sqlite3.Row, pair: tuple[str, float] | None = None) -> dict:
        data = common_info()
        data.update(
            linked=bool(dev["account_id"]),
            chat_id=dev["id"],
            device={"label": dev["label"], "mode": dev["mode"], "place": dev["place"]},
        )
        if dev["account_id"]:
            data["messages"] = store.messages(dev["id"])
            data["phone_online"] = store.phone_online(dev["account_id"])
            owner = store.one("SELECT * FROM accounts WHERE id=?", dev["account_id"])
            data["admin"] = bool(owner) and store.is_admin(owner)
        if pair:
            code, expires = pair
            url = f"{base_url(request)}/pair/{code}"
            data["pair"] = {"url": url, "qr_svg": make_qr_svg(url), "expires_in": int(expires - time.time())}
        return data

    async def read_form(request: Request, limit_mb: int | None = None):
        """Читает форму с файлами, обрывая загрузку сверх лимита."""
        limit_mb = limit_mb or settings.max_upload_mb
        limit = limit_mb * MB
        too_big = HTTPException(413, T("Слишком большой размер. Лимит {limit_mb} МБ за раз", limit_mb=limit_mb))
        length = request.headers.get("content-length")
        if length is not None:
            try:
                if int(length) > limit:
                    raise too_big
            except ValueError:
                raise HTTPException(400, "Неверный заголовок Content-Length")
        received = 0
        receive = request.receive

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise too_big
            return message

        limited = Request(request.scope, limited_receive)
        return await limited.form(max_files=50, max_fields=20, max_part_size=MAX_TEXT_CHARS * 4 + 1024)

    def ensure_disk_space() -> None:
        if shutil.disk_usage(store.files_root).free < settings.min_free_disk_mb * MB:
            raise HTTPException(507, "На сервере заканчивается место, попробуй позже")

    async def add_messages(dev: sqlite3.Row, sender: str, texts: list[str], files: list[UploadFile],
                           voice: UploadFile | None, duration: str | None) -> list[dict]:
        rows: list[tuple] = []
        for text in texts:
            text = text.replace("\r\n", "\n").strip()
            if not text:
                continue
            if len(text) > MAX_TEXT_CHARS:
                raise HTTPException(413, T("Слишком длинный текст (максимум {MAX_TEXT_CHARS} символов)", MAX_TEXT_CHARS=MAX_TEXT_CHARS))
            rows.append((uuid.uuid4().hex, "text", text, None, 0, None, None))

        uploads = [(f, "file") for f in files if f.filename]
        if voice is not None:
            uploads.append((voice, "voice"))
        if uploads:
            ensure_disk_space()

        saved: list[tuple[str, int]] = []
        folder = store.files_root / dev["id"]
        used = store.one("SELECT used_bytes FROM devices WHERE id=?", dev["id"])["used_bytes"]
        try:
            for up, kind in uploads:
                mime = normalize_mime(up.content_type) or (
                    mimetypes.guess_type(up.filename or "")[0] or "application/octet-stream"
                )
                if kind == "voice" and not mime.startswith("audio/"):
                    raise HTTPException(400, "Голосовое сообщение должно быть аудиофайлом")
                folder.mkdir(parents=True, exist_ok=True)
                mid = uuid.uuid4().hex
                dest = folder / mid
                remaining = settings.chat_quota_mb * MB - used
                size = await run_in_threadpool(copy_limited, up.file, dest, max(remaining, 0))
                if size is None:
                    dest.unlink(missing_ok=True)
                    raise HTTPException(
                        413, T("В этом чате закончилось место ({chat_quota_mb} МБ). Удали старые файлы", chat_quota_mb=settings.chat_quota_mb)
                    )
                used += size
                saved.append((mid, size))
                if kind == "voice":
                    ext = mimetypes.guess_extension(mime) or ".webm"
                    try:
                        dur = round(min(max(float(duration or 0), 0.0), MAX_VOICE_SEC), 1)
                    except ValueError:
                        dur = 0.0
                    rows.append((mid, "voice", None, f"voice-{time.strftime('%H%M%S')}{ext}", size, mime, dur))
                else:
                    rows.append((mid, "file", None, safe_filename(up.filename), size, mime, None))
        except BaseException:
            # Если что-то пошло не так посреди загрузки — не оставляем «сирот» на диске.
            for mid, _ in saved:
                (folder / mid).unlink(missing_ok=True)
            raise

        now = time.time()
        for i, (mid, kind, text, name, size, mime, dur) in enumerate(rows):
            store.run(
                "INSERT INTO messages (id, device_id, sender, kind, created, text, name, size, mime, duration) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                mid, dev["id"], sender, kind, now + i / 1000, text, name, size, mime, dur,
            )
        store.run("UPDATE devices SET used_bytes=? WHERE id=?", used, dev["id"])
        if sender == "phone":
            store.run("UPDATE devices SET phone_read_at=? WHERE id=?", now + 1, dev["id"])

        result = [store.message_public(store.one("SELECT * FROM messages WHERE id=?", r[0])) for r in rows]
        for m in result:
            await store.to_chat(dev, {"type": "message", "chat_id": dev["id"], "message": m})
        if result:
            notify(dev, sender, store.one("SELECT * FROM messages WHERE id=?", rows[-1][0]), len(result))
        return result

    def notify(dev: sqlite3.Row, sender: str, last: sqlite3.Row, count: int) -> None:
        body = preview(last) if count == 1 else T("{first} и ещё {more}", first=preview(last), more=count - 1)
        if sender == "phone":
            store.push(f"dev:{dev['id']}", {"title": "📱 Телефон", "body": body, "url": "/", "tag": dev["id"]})
        else:
            store.push(f"acc:{dev['account_id']}", {
                "title": f"💻 {dev['label']}", "body": body, "url": f"/chat?c={dev['id']}", "tag": dev["id"],
            })

    # ---------------------------------------------------------- конвертер

    def uploads_from_paths(items: list[tuple[Path, str, str]]) -> list[UploadFile]:
        """Готовые файлы с диска → «загрузки», чтобы положить их в чат обычным путём."""
        return [UploadFile(path.open("rb"), filename=name, headers=Headers({"content-type": mime}))
                for path, name, mime in items]

    async def converter_post(path: str, inputs: list[tuple[Path, str, str]], data: dict) -> httpx.Response:
        """Отправляет файлы конвертеру. Его ошибки превращаются в понятные сообщения."""
        handles = [p.open("rb") for p, _, _ in inputs]
        try:
            files = [("files", (name, fh, mime)) for fh, (_, name, mime) in zip(handles, inputs)]
            async with httpx.AsyncClient(base_url=settings.converter_url, transport=store.converter_transport,
                                         timeout=httpx.Timeout(300, connect=5)) as client:
                response = await client.post(path, data=data, files=files)
        except httpx.HTTPError:
            raise HTTPException(503, "Конвертер сейчас недоступен, попробуй через минуту")
        finally:
            for fh in handles:
                fh.close()
        if response.status_code == 422:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = None
            raise HTTPException(422, detail if isinstance(detail, str) else "Не получилось конвертировать файл")
        if response.status_code != 200:
            raise HTTPException(502, "Конвертер не справился с этим файлом")
        return response

    async def run_converter(op: str, inputs: list[tuple[Path, str, str]], options: dict, out_dir: Path) -> list[Path]:
        """Отправляет файлы конвертеру и раскладывает результаты в out_dir (по порядку)."""
        response = await converter_post(f"/convert/{op}", inputs, options)
        out_dir.mkdir(parents=True, exist_ok=True)

        def unpack() -> list[Path]:
            outs = []
            with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
                names = sorted(zf.namelist())
                if len(names) > 200:
                    raise HTTPException(502, "Слишком много файлов в результате")
                total = 0
                for i, member in enumerate(names):
                    dest = out_dir / f"out-{i:03d}"  # своё имя — никаких путей из архива
                    with zf.open(member) as src, dest.open("wb") as out:
                        while chunk := src.read(MB):
                            total += len(chunk)
                            if total > CONVERTED_MAX:   # «бомба» в ответе не заполнит диск и память
                                raise HTTPException(502, "Конвертер вернул слишком большой результат")
                            out.write(chunk)
                    outs.append(dest)
            return outs

        try:
            return await run_in_threadpool(unpack)
        except zipfile.BadZipFile:
            raise HTTPException(502, "Конвертер вернул повреждённый ответ")

    def save_results(owner: str, outs: list[Path], names: list[tuple[str, str]]) -> list[dict]:
        results = []
        now = time.time()
        for i, (path, (name, mime)) in enumerate(zip(outs, names)):
            rid = uuid.uuid4().hex
            size = path.stat().st_size
            path.replace(store.tool_path(rid))
            store.run("INSERT INTO tool_results (id, owner, name, mime, size, created) VALUES (?,?,?,?,?,?)",
                      rid, owner, name, mime, size, now + i / 1000)
            results.append(store.tool_public(store.one("SELECT * FROM tool_results WHERE id=?", rid)))
        return results

    def tool_owner(request: Request) -> tuple[str, str, sqlite3.Row]:
        role = role_of(request)
        if role == "pc":
            dev = require_pc(request)
            return role, f"dev:{dev['id']}", dev
        acc = require_phone(request)
        return role, f"acc:{acc['id']}", acc

    def guest_key(request: Request) -> str | None:
        """Отпечаток ключа собеседника (cookie pd_rg), если он вошёл хотя бы в один чат."""
        key = request.cookies.get(ROOM_COOKIE)
        if key and store.one("SELECT 1 FROM rooms WHERE guest_hash=?", token_hash(key)):
            return token_hash(key)
        return None

    def tool_user(request: Request) -> str:
        """Кто пользуется инструментами: компьютер, аккаунт — или собеседник по коду (гость)."""
        role = role_of(request)
        if role == "pc":
            return f"dev:{require_pc(request)['id']}"
        if store.account_by_token(request.cookies.get(PHONE_COOKIE)):
            return f"acc:{require_phone(request)['id']}"
        if g := guest_key(request):
            return f"guest:{g}"
        raise not_linked

    def owner_from_cookies(request: Request) -> set[str]:
        owners = set()
        if g := guest_key(request):
            owners.add(f"guest:{g}")
        if pc := store.device_by_token(request.cookies.get(PC_COOKIE)):
            owners.add(f"dev:{pc['id']}")
        if acc := store.account_by_token(request.cookies.get(PHONE_COOKIE)):
            owners.add(f"acc:{acc['id']}")
        return owners

    def result_names(op: str, inputs: list[tuple[Path, str, str]], count: int, title: str | None,
                     lang: str = "ru", options: dict | None = None) -> list[tuple[str, str]]:
        first = stem(inputs[0][1]) if inputs else "file"
        options = options or {}
        pdf = "application/pdf"
        if op == "images-convert":
            fmt = options.get("format") if options.get("format") in IMAGE_EXT_MIME else "jpg"
            return [(f"{stem(inputs[i][1]) if i < len(inputs) else first}.{fmt}", IMAGE_EXT_MIME[fmt]) for i in range(count)]
        if op == "pdf-thumbs":
            return [(f"page-{i + 1}.jpg", "image/jpeg") for i in range(count)]
        if op == "pdf-pages":
            if count > 1 or options.get("split") == "split":
                return [(tr(T("{first} — стр. {n}.pdf", first=first, n=i + 1), lang), pdf) for i in range(count)]
            return [(tr(T("{first} (страницы).pdf", first=first), lang), pdf)]
        if op == "pdf-protect":
            return [(tr(T("{first} (с паролем).pdf", first=first), lang), pdf)]
        if op == "pdf-unprotect":
            return [(tr(T("{first} (без пароля).pdf", first=first), lang), pdf)]
        if op == "pdf-sign":
            return [(tr(T("{first} (подписан).pdf", first=first), lang), pdf)]
        if op == "pdf-fill":
            return [(tr(T("{first} (заполнен).pdf", first=first), lang), pdf)]
        if op == "pdf-fields":
            return [("fields.json", "application/json")]
        if op == "office-pdf":
            return [(f"{first}.pdf", "application/pdf")]
        if op == "images-pdf":
            name = safe_filename(title) if title else tr("Скан", lang)
            return [(name if name.lower().endswith(".pdf") else f"{name}.pdf", "application/pdf")]
        if op == "merge-pdf":
            return [(tr(T("{first} (объединённый).pdf", first=first), lang), "application/pdf")]
        if op == "compress-pdf":
            return [(tr(T("{first} (сжатый).pdf", first=first), lang), "application/pdf")]
        if op == "pdf-images":
            return [(tr(T("{first} — стр. {n}.jpg", first=first, n=i + 1), lang), "image/jpeg") for i in range(count)]
        return [(f"{stem(inputs[i][1]) if i < len(inputs) else first}.jpg", "image/jpeg") for i in range(count)]

    def check_tool_inputs(op: str, inputs: list[tuple[Path, str, str]]) -> None:
        if not inputs:
            raise HTTPException(400, "Выбери файлы")
        if op == "office-pdf":
            if len(inputs) != 1 or file_ext(inputs[0][1]) not in OFFICE_EXTS:
                raise HTTPException(400, "Выбери один документ Word, Excel или PowerPoint")
        elif op in ("images-pdf", "images-jpg", "images-convert"):
            if not all(is_image(name, mime) for _, name, mime in inputs):
                raise HTTPException(400, "Здесь можно использовать только фото и картинки")
        elif op == "merge-pdf":
            if len(inputs) < 2 or not all(is_pdf(name, mime) for _, name, mime in inputs):
                raise HTTPException(400, "Выбери хотя бы два PDF")
        elif op in PDF_ONE_OPS:
            if len(inputs) != 1 or not is_pdf(inputs[0][1], inputs[0][2]):
                raise HTTPException(400, "Выбери один PDF")
        elif op == "pdf-sign":
            # PDF и картинка подписи (PNG, нарисованная пальцем) — не больше 2 МБ
            if (len(inputs) != 2 or not is_pdf(inputs[0][1], inputs[0][2]) or not is_image(inputs[1][1], inputs[1][2])
                    or inputs[1][0].stat().st_size > 2 * MB):
                raise HTTPException(400, "Нужны PDF и подпись")
        elif op == "pdf-fill":
            # PDF и, если есть, картинка подписи (PNG, нарисованная пальцем) — не больше 2 МБ
            if (not 1 <= len(inputs) <= 2 or not is_pdf(inputs[0][1], inputs[0][2])
                    or (len(inputs) == 2 and (not is_image(inputs[1][1], inputs[1][2])
                                              or inputs[1][0].stat().st_size > 2 * MB))):
                raise HTTPException(400, "Выбери один PDF")

    # ------------------------------------------------------------ страницы

    def guest_only(request: Request) -> bool:
        """Собеседник из «чата с человеком»: своего аккаунта нет, но есть чаты, в которые он вошёл по коду."""
        c = request.cookies
        if store.account_by_token(c.get(PHONE_COOKIE)) or store.device_by_token(c.get(PC_COOKIE)):
            return False
        key = c.get(ROOM_COOKIE)
        return bool(key and store.one("SELECT 1 FROM rooms WHERE guest_hash=?", token_hash(key)))

    def is_phone(user_agent: str) -> bool:
        ua = user_agent or ""
        return ("Android" in ua and "Mobile" in ua) or "iPhone" in ua

    @app.get("/", include_in_schema=False)
    async def desktop_page(request: Request, desktop: int = 0):
        # С телефона главная страница сразу ведёт в приложение для телефона.
        # Планшеты (без слова Mobile) остаются «компьютером». ?desktop=1 — открыть страницу компьютера вручную.
        if not desktop and guest_only(request):
            return RedirectResponse("/chat", status_code=302)
        if not desktop and is_phone(request.headers.get("user-agent", "")):
            return RedirectResponse("/chat", status_code=302)
        return FileResponse(STATIC_DIR / "desktop.html")

    @app.get("/chat", include_in_schema=False)
    async def phone_page():
        return FileResponse(STATIC_DIR / "phone.html")

    @app.get("/pair/{code}", include_in_schema=False)
    async def pair_page(code: str):
        # Код здесь НЕ тратится: его тратит скрипт страницы через POST.
        # Так сканеры QR и превью ссылок не могут «съесть» одноразовый код.
        return FileResponse(STATIC_DIR / "phone.html")

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest():
        return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker():
        return FileResponse(STATIC_DIR / "sw.js", media_type="text/javascript")

    @app.get("/healthz")
    async def healthz():
        # Используется Docker'ом и CI/CD: жив ли сервис и какая версия запущена.
        store.one("SELECT 1")
        return {"status": "ok", "version": os.getenv("APP_VERSION", "dev")}

    # ------------------------------------------------------------ компьютер

    @app.post("/api/pc/session")
    async def pc_session(request: Request):
        role_of(request, "pc")
        token = request.cookies.get(PC_COOKIE)
        dev = store.device_by_token(token)
        if dev is None:
            limiter.hit(f"device:{client_ip(request)}", settings.devices_per_ip, 600)
            dev, token = store.create_device(device_label(request.headers.get("user-agent", "")))
        store.run("UPDATE devices SET last_seen=? WHERE id=?", time.time(), dev["id"])
        pair = None if dev["account_id"] else store.new_pair_code(dev["id"])
        response = JSONResponse(pc_state(request, dev, pair))
        set_pc_cookie(response, request, token, dev["mode"])  # для «своего» — продлеваем срок
        return response

    @app.post("/api/pc/pair")
    async def pc_new_pair(request: Request):
        dev = require_pc(request, linked=False)
        if dev["account_id"]:
            raise HTTPException(409, "Компьютер уже подключён")
        return {"pair": pc_state(request, dev, store.new_pair_code(dev["id"]))["pair"]}

    @app.post("/api/pc/relink")
    async def pc_relink(request: Request):
        """«Переподключить телефон»: QR-код для нового (переустановленного) телефона."""
        dev = require_pc(request)
        if dev["mode"] != "remember":
            raise HTTPException(403, "Переподключать телефон можно только через «Мой компьютер»")
        limiter.hit(f"relink:{dev['id']}", 10, 600)
        return {"pair": pc_state(request, dev, store.new_pair_code(dev["id"]))["pair"]}

    @app.post("/api/pc/mode")
    async def pc_mode(request: Request):
        dev = require_pc(request, linked=False)
        body = await request.json()
        mode = body.get("mode") if isinstance(body, dict) else None
        if mode not in MODES:
            raise HTTPException(400, "Неизвестный режим")
        store.run("UPDATE devices SET mode=? WHERE id=?", mode, dev["id"])
        dev = store.device(dev["id"])
        if dev["account_id"]:
            await store.send_ws(store.phone_sockets.get(dev["account_id"], set()),
                                {"type": "chats_changed", "chat_id": dev["id"]})
        response = JSONResponse({"mode": mode})
        set_pc_cookie(response, request, request.cookies.get(PC_COOKIE), mode)
        return response

    @app.post("/api/pc/rename")
    async def pc_rename(request: Request):
        # Название можно задать ещё до сканирования QR — оно сразу появится на телефоне.
        dev = require_pc(request, linked=False)
        body = await request.json()
        label = clean_label(body.get("name") if isinstance(body, dict) else "")
        store.run("UPDATE devices SET label=? WHERE id=?", label, dev["id"])
        if dev["account_id"]:
            await store.to_chat(dev, {"type": "renamed", "chat_id": dev["id"], "label": label})
        return {"label": label}

    @app.post("/api/pc/logout")
    async def pc_logout(request: Request):
        dev = require_pc(request, linked=False)
        await store.close_device(dev, "pc_closed")
        response = JSONResponse({"ok": True})
        response.delete_cookie(PC_COOKIE, path="/")
        return response

    @app.get("/api/state")
    async def pc_get_state(request: Request):
        return pc_state(request, require_pc(request))

    # -------------------------------------------------------------- телефон

    async def kick_old_phone(acc: sqlite3.Row, old: sqlite3.Row | None, old_subs: list) -> None:
        """Старый телефон аккаунта: закрываем его соединения и предупреждаем последним уведомлением."""
        for key in {acc["id"], old["id"] if old else None} - {None}:
            for ws in list(store.phone_sockets.pop(key, set())):
                try:
                    await ws.send_json({"type": "closed", "reason": "relinked"})
                    await ws.close(code=4000)
                except Exception:
                    pass
        for sub in old_subs:
            task = asyncio.create_task(store._push_one(sub, {
                "title": "PhoneDrop", "url": "/chat", "tag": "relinked",
                "body": "Твои чаты открыты на другом телефоне. Если это был не ты — войди снова и смени пароль Google."}))
            store.push_tasks.add(task)
            task.add_done_callback(store.push_tasks.discard)
        for d in store.q("SELECT * FROM devices WHERE account_id=?", acc["id"]):
            await store.presence(d)

    # ------------------------------------------------------- вход через Google
    # Стандарт OpenID Connect: «код авторизации» + PKCE + state + nonce.
    # Мы получаем от Google только адрес почты и постоянный номер аккаунта (sub). Пароль Google мы не видим.
    GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
    GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
    OAUTH_COOKIE = "pd_oauth"

    def b64url(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    def sign(payload: dict) -> str:
        body = b64url(json.dumps(payload, separators=(",", ":")).encode())
        return body + "." + store.keyed_hash(body)

    def unsign(value: str | None) -> dict | None:
        if not value or "." not in value:
            return None
        body, mac = value.rsplit(".", 1)
        if not hmac.compare_digest(mac, store.keyed_hash(body)):
            return None
        try:
            return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except ValueError:
            return None

    def redirect_uri() -> str:
        return f"{settings.public_url}/auth/google/callback"

    def login_failed(request: Request, role: str, text: str) -> RedirectResponse:
        target = "/chat" if role == "phone" else "/"
        return RedirectResponse(f"{target}?login_error={quote(tr(text, lang_of(request)))}", status_code=303)

    @app.get("/auth/google", include_in_schema=False)
    async def google_start(request: Request, role: str = "phone"):
        if not settings.google_enabled:
            raise HTTPException(404, "Вход через Google не настроен")
        if role not in ROLES:
            raise HTTPException(400, "Неизвестная роль")
        limiter.hit(f"login:{client_ip(request)}", 30, 600)
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = b64url(hashlib.sha256(verifier.encode()).digest())
        params = {
            "client_id": settings.google_client_id, "redirect_uri": redirect_uri(), "response_type": "code",
            "scope": "openid email", "state": state, "nonce": nonce, "prompt": "select_account",
            "code_challenge": challenge, "code_challenge_method": "S256",
        }
        response = RedirectResponse(GOOGLE_AUTH + "?" + "&".join(f"{k}={quote(v)}" for k, v in params.items()),
                                    status_code=303)
        response.set_cookie(OAUTH_COOKIE, sign({"s": state, "n": nonce, "v": verifier, "r": role, "t": time.time()}),
                            max_age=600, httponly=True, samesite="lax", secure=is_https(request), path="/auth")
        return response

    @app.get("/auth/google/callback", include_in_schema=False)
    async def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
        saved = unsign(request.cookies.get(OAUTH_COOKIE))
        role = saved.get("r", "phone") if saved else "phone"
        if error:
            return login_failed(request, role, "Вход отменён")
        if not saved or not state or not hmac.compare_digest(saved.get("s", ""), state) or time.time() - saved.get("t", 0) > 600:
            return login_failed(request, role, "Вход устарел — попробуй ещё раз")
        try:
            async with httpx.AsyncClient(transport=store.google_transport, timeout=15) as client:
                r = await client.post(GOOGLE_TOKEN, data={
                    "code": code, "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret, "redirect_uri": redirect_uri(),
                    "grant_type": "authorization_code", "code_verifier": saved["v"],
                })
            id_token = r.json().get("id_token", "") if r.status_code == 200 else ""
            claims = json.loads(base64.urlsafe_b64decode(id_token.split(".")[1] + "==="))
        except Exception:
            return login_failed(request, role, "Google не ответил — попробуй ещё раз")
        # Токен пришёл напрямую от Google по HTTPS (OpenID Connect, п. 3.1.3.7) — проверяем поля.
        ok = (claims.get("iss") in ("https://accounts.google.com", "accounts.google.com")
              and claims.get("aud") == settings.google_client_id
              and claims.get("exp", 0) > time.time()
              and hmac.compare_digest(str(claims.get("nonce", "")), saved["n"])
              and claims.get("email_verified") is True and claims.get("sub"))
        if not ok:
            return login_failed(request, role, "Google вернул неверные данные — попробуй ещё раз")
        email = str(claims.get("email", "")).lower()
        if not store.email_allowed(email):
            return login_failed(request, role, T("Доступ закрыт: адреса {email} нет в списке разрешённых. Попроси владельца добавить его", email=email))
        sub = str(claims["sub"])
        account = store.one("SELECT * FROM accounts WHERE google_sub=?", sub)
        if role == "phone":
            current = store.account_by_token(request.cookies.get(PHONE_COOKIE))
            new_token = None
            if account is None and current is not None and not current["google_sub"]:
                # Первый вход с уже работающего телефона — просто привязываем Google к нему.
                store.run("UPDATE accounts SET google_sub=?, email=? WHERE id=?", sub, email, current["id"])
            elif account is None:
                account, new_token = store.create_account(sub, email)
            elif not current or current["id"] != account["id"]:
                account, new_token, old_subs = store.take_over_phone(account, current)
                await kick_old_phone(account, current, old_subs)
            response = RedirectResponse("/chat?login=ok", status_code=303)
            if new_token:
                set_phone_cookie(response, request, new_token)
        else:
            dev = store.device_by_token(request.cookies.get(PC_COOKIE))
            if not dev:
                return login_failed(request, role, "Обнови страницу и попробуй ещё раз")
            if account is None:
                account, _ = store.create_account(sub, email)  # ключ телефона появится, когда войдёшь на телефоне
            if dev["account_id"] and dev["account_id"] != account["id"]:
                return login_failed(request, role, "Этот компьютер уже подключён к другому аккаунту — сначала отключи его")
            if not dev["account_id"]:
                try:
                    dev = store.link_pc(dev, account)
                except HTTPException as exc:
                    return login_failed(request, role, exc.detail)
                await store.send_ws(store.phone_sockets.get(account["id"], set()),
                                    {"type": "chats_changed", "chat_id": dev["id"]})
            response = RedirectResponse("/?login=ok", status_code=303)
        response.delete_cookie(OAUTH_COOKIE, path="/auth")
        return response

    @app.post("/api/phone/logout")
    async def phone_logout(request: Request):
        acc = require_phone(request)
        if not acc["google_sub"]:
            raise HTTPException(409, "Сначала привяжи Google — иначе после выхода не сможешь вернуться к своим чатам")
        response = JSONResponse({"ok": True})
        response.delete_cookie(PHONE_COOKIE, path="/")
        return response

    # ------------------------------------------------- пользователи (только админ)
    # Админ — адреса из ALLOWED_EMAILS в файле .env на сервере. Он добавляет в приложении Gmail
    # родных и коллег: они входят через Google, создают свои чаты и пользуются инструментами.
    EMAIL_RE = re.compile(r"[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,190}\.[a-z]{2,24}")
    MAX_USERS = 100

    def require_admin(request: Request) -> sqlite3.Row:
        role, _, who = tool_owner(request)
        acc = store.one("SELECT * FROM accounts WHERE id=?", account_of(role, who))
        if not acc or not store.is_admin(acc):
            raise HTTPException(403, "Это может только администратор")
        return acc

    def users_public() -> dict:
        rows = store.q("SELECT * FROM allowed_users ORDER BY created")
        users = []
        for r in rows:
            acc = store.one("SELECT last_active FROM accounts WHERE email=?", r["email"])
            users.append({"email": r["email"], "created": r["created"], "signed_in": bool(acc),
                          "last_active": acc["last_active"] if acc else None})
        return {"admins": sorted(settings.allowed_emails), "users": users, "google": settings.google_enabled}

    @app.get("/api/admin/users")
    async def admin_users(request: Request):
        require_admin(request)
        return users_public()

    @app.post("/api/admin/users")
    async def admin_add_user(request: Request):
        admin = require_admin(request)
        limiter.hit(f"admin:{admin['id']}", 60, 600)
        body = await request.json()
        email = (body.get("email") if isinstance(body, dict) and isinstance(body.get("email"), str) else "").strip().lower()
        if not EMAIL_RE.fullmatch(email):
            raise HTTPException(400, "Это не похоже на адрес почты. Пример: mama@gmail.com")
        if email in settings.allowed_emails or store.one("SELECT 1 FROM allowed_users WHERE email=?", email):
            raise HTTPException(409, "Этот адрес уже в списке")
        if store.one("SELECT COUNT(*) AS n FROM allowed_users")["n"] >= MAX_USERS:
            raise HTTPException(400, T("Не больше {MAX_USERS} пользователей", MAX_USERS=MAX_USERS))
        store.run("INSERT INTO allowed_users (email, added_by, created) VALUES (?,?,?)", email, admin["email"], time.time())
        return users_public()

    @app.delete("/api/admin/users/{email}")
    async def admin_remove_user(email: str, request: Request):
        require_admin(request)
        email = email.strip().lower()
        if email in settings.allowed_emails:
            raise HTTPException(400, "Администратора можно убрать только в файле .env на сервере")
        if not store.one("SELECT 1 FROM allowed_users WHERE email=?", email):
            raise HTTPException(404, "Такого адреса нет в списке")
        store.run("DELETE FROM allowed_users WHERE email=?", email)
        # Доступ закрыт сразу: выход на всех устройствах, его чаты и файлы удаляются.
        for acc in store.q("SELECT * FROM accounts WHERE email=?", email):
            await store.delete_account(acc, "access_revoked")
        return users_public()

    # ---------- где стоит компьютер: дом / работа (только для удобства списка)
    PLACES = ("", "home", "work")

    async def set_place(dev: sqlite3.Row, place) -> dict:
        if place not in PLACES:
            raise HTTPException(400, "Неизвестное место")
        store.run("UPDATE devices SET place=? WHERE id=?", place, dev["id"])
        await store.send_ws(store.pc_sockets.get(dev["id"], set()), {"type": "place", "place": place})
        if dev["account_id"]:
            await store.send_ws(store.phone_sockets.get(dev["account_id"], set()),
                                {"type": "chats_changed", "chat_id": dev["id"]})
        return {"place": place}

    @app.post("/api/pc/place")
    async def pc_place(request: Request):
        dev = require_pc(request, linked=False)
        body = await request.json()
        return await set_place(dev, body.get("place") if isinstance(body, dict) else None)

    @app.post("/api/chats/{chat_id}/place")
    async def phone_place(chat_id: str, request: Request):
        dev = phone_chat(require_phone(request), chat_id)
        body = await request.json()
        return await set_place(dev, body.get("place") if isinstance(body, dict) else None)

    @app.post("/api/pair/{code}")
    async def pair(code: str, request: Request):
        role_of(request, "phone")
        limiter.hit(f"pair:{client_ip(request)}", 30, 600)
        old = store.account_by_token(request.cookies.get(PHONE_COOKIE))
        dev, acc, new_token, old_subs = store.consume_pair_code(code, request.cookies.get(PHONE_COOKIE))
        relinked = old_subs is not None
        if relinked:
            await store.send_ws(store.pc_sockets.get(dev["id"], set()), {"type": "relinked"})
            await kick_old_phone(acc, old, old_subs)
        else:
            await store.send_ws(store.pc_sockets.get(dev["id"], set()), {"type": "linked"})
        await store.send_ws(store.phone_sockets.get(acc["id"], set()), {"type": "chats_changed", "chat_id": dev["id"]})
        response = JSONResponse({"chat_id": dev["id"], "relinked": relinked})
        if new_token:
            set_phone_cookie(response, request, new_token)
        return response

    @app.get("/api/login-info")
    async def login_info():
        return {"google": settings.google_enabled}

    @app.get("/api/phone/chats")
    async def phone_chats(request: Request):
        acc = require_phone(request)
        data = common_info()
        data["account"] = {"email": acc["email"], "google": bool(acc["google_sub"]), "admin": store.is_admin(acc)}
        data["chats"] = store.phone_chats(acc["id"])
        return data

    @app.get("/api/chats/{chat_id}")
    async def phone_get_chat(chat_id: str, request: Request):
        dev = phone_chat(require_phone(request), chat_id)
        return {"chat": store.chat_summary(dev), "messages": store.messages(dev["id"])}

    @app.post("/api/chats/{chat_id}/read")
    async def phone_read(chat_id: str, request: Request):
        dev = phone_chat(require_phone(request), chat_id)
        store.run("UPDATE devices SET phone_read_at=? WHERE id=?", time.time(), dev["id"])
        return {"ok": True}

    @app.post("/api/chats/{chat_id}/rename")
    async def phone_rename(chat_id: str, request: Request):
        dev = phone_chat(require_phone(request), chat_id)
        body = await request.json()
        label = clean_label(body.get("name") if isinstance(body, dict) else "")
        store.run("UPDATE devices SET label=? WHERE id=?", label, dev["id"])
        await store.to_chat(dev, {"type": "renamed", "chat_id": dev["id"], "label": label})
        return {"label": label}

    @app.post("/api/chats/{chat_id}/reattach")
    async def phone_reattach_pc(chat_id: str, request: Request):
        acc = require_phone(request)
        dev = phone_chat(acc, chat_id)
        limiter.hit(f"pair:{client_ip(request)}", 30, 600)
        body = await request.json()
        code = body.get("code") if isinstance(body, dict) else None
        old_sockets = store.pc_sockets.pop(dev["id"], set())
        fresh, dev = store.reattach_pc(dev, code if isinstance(code, str) else "")
        # Старый браузер (если он ещё открыт) отключаем, новый — перезагружает переписку.
        for ws in list(old_sockets):
            try:
                await ws.send_json({"type": "closed", "reason": "moved"})
                await ws.close(code=4000)
            except Exception:
                pass
        for ws in list(store.pc_sockets.pop(fresh["id"], set())):
            try:
                await ws.send_json({"type": "closed", "reason": "reattached"})
                await ws.close(code=4000)
            except Exception:
                pass
        store.run("DELETE FROM push_subs WHERE owner=?", f"dev:{dev['id']}")  # уведомления — заново в новом браузере
        await store.presence(dev)
        return {"chat_id": dev["id"], "label": dev["label"]}

    @app.delete("/api/chats/{chat_id}")
    async def phone_remove_chat(chat_id: str, request: Request):
        dev = phone_chat(require_phone(request), chat_id)
        await store.close_device(dev, "phone_removed")
        return {"ok": True}

    # ------------------------------------------------------------ сообщения

    @app.post("/api/send")
    async def send(request: Request):
        role = role_of(request)
        if role == "pc":
            dev = require_pc(request)
            limiter.hit(f"send:{dev['id']}", settings.sends_per_min, 60)
        else:
            acc = require_phone(request)
            limiter.hit(f"send:{acc['id']}", settings.sends_per_min, 60)
        form = await read_form(request)
        try:
            if role == "phone":
                chat_id = form.get("chat_id")
                dev = phone_chat(acc, chat_id if isinstance(chat_id, str) else None)
            voice = form.get("voice")
            duration = form.get("duration")
            items = await add_messages(
                dev, role,
                [v for v in form.getlist("text") if isinstance(v, str)],
                [v for v in form.getlist("files") if isinstance(v, UploadFile)],
                voice if isinstance(voice, UploadFile) else None,
                duration if isinstance(duration, str) else None,
            )
        finally:
            await form.close()
        if not items:
            raise HTTPException(400, "Нечего отправлять")
        return {"messages": items}

    @app.delete("/api/messages/{mid}")
    async def delete_message(mid: str, request: Request):
        role = role_of(request)
        row = store.one("SELECT * FROM messages WHERE id=?", mid)
        dev = store.device(row["device_id"]) if row else None
        if role == "pc":
            me = require_pc(request)
            allowed = dev is not None and dev["id"] == me["id"]
        else:
            acc = require_phone(request)
            allowed = dev is not None and dev["account_id"] == acc["id"]
        if not allowed:
            raise HTTPException(404, "Сообщение не найдено")
        store.delete_message(row)
        await store.to_chat(dev, {"type": "deleted", "chat_id": dev["id"], "id": mid})
        return {"ok": True}

    @app.post("/share", include_in_schema=False)
    async def share_target(request: Request):
        # Сюда Android присылает то, чем поделились через меню «Поделиться».
        # Чужой сайт сюда отправить не сможет: cookie с SameSite=Lax не уходит с чужих форм.
        acc = store.account_by_token(request.cookies.get(PHONE_COOKIE))
        chats = store.phone_chats(acc["id"]) if acc else []
        if not chats:
            return RedirectResponse("/chat?share=nosession", status_code=303)
        # Отправляем на компьютер, который сейчас онлайн; если таких нет — в последний активный чат.
        target = next((c for c in chats if c["pc_online"]), chats[0])
        dev = store.device(target["id"])
        limiter.hit(f"send:{acc['id']}", settings.sends_per_min, 60)
        form = await read_form(request)
        try:
            parts: list[str] = []
            for key in ("title", "text", "url"):
                value = form.get(key)
                if isinstance(value, str) and value.strip() and value.strip() not in parts:
                    parts.append(value.strip())
            items = await add_messages(
                dev, "phone", ["\n".join(parts)] if parts else [],
                [v for v in form.getlist("files") if isinstance(v, UploadFile)], None, None,
            )
        finally:
            await form.close()
        return RedirectResponse(f"/chat?c={dev['id']}&shared={len(items)}", status_code=303)

    # ------------------------------------------------- передачи между компьютерами
    # Большой файл (до 10 ГБ) идёт с компьютера на компьютер через сервер частями по 8 МБ.
    # Оборвалась связь — загрузка продолжается с последней принятой части. Хранится сутки.

    async def write_chunk(path: Path, size: int, offset: int, request: Request) -> int:
        """Пишет одну часть (до TRANSFER_CHUNK_MB) в файл с нужного места. Возвращает, сколько всего получено."""
        if shutil.disk_usage(store.transfers_root).free < settings.min_free_disk_mb * MB:
            raise HTTPException(507, "На сервере заканчивается место, попробуй позже")
        limit = min(settings.transfer_chunk_mb * MB, size - offset)
        written = 0
        with path.open("r+b") as f:
            f.seek(offset)
            async for piece in request.stream():
                written += len(piece)
                if written > limit:
                    raise HTTPException(413, "Слишком большая часть файла")
                await run_in_threadpool(f.write, piece)
        return offset + written

    def check_space(account_id: str, size: int) -> None:
        if size > settings.transfer_max_mb * MB:
            raise HTTPException(413, T("Слишком большой файл. Максимум {n} ГБ", n=settings.transfer_max_mb // 1024))
        if store.account_used_bytes(account_id) + size > settings.transfer_quota_mb * MB:
            raise HTTPException(507, T("Лимит — {n} ГБ файлов одновременно. Удали старые передачи или подожди, пока они удалятся сами", n=settings.transfer_quota_mb // 1024))
        if shutil.disk_usage(store.transfers_root).free - store.reserved_bytes() - size < settings.min_free_disk_mb * MB:
            raise HTTPException(507, "На сервере сейчас не хватает места для такого файла. Попробуй позже")

    def my_transfer(tid: str, dev: sqlite3.Row) -> sqlite3.Row:
        row = store.one("SELECT * FROM transfers WHERE id=? AND account_id=?", tid, dev["account_id"])
        if not row or dev["id"] not in (row["from_dev"], row["to_dev"]):
            raise HTTPException(404, "Передача не найдена — возможно, прошли сутки и файл удалён")
        return row

    async def transfers_changed(row: sqlite3.Row) -> None:
        for dev_id in {row["from_dev"], row["to_dev"]} - {None}:
            await store.send_ws(store.pc_sockets.get(dev_id, set()), {"type": "transfers_changed"})

    @app.get("/api/pc/devices")
    async def pc_devices(request: Request):
        """Другие мои компьютеры — куда можно отправить файл."""
        me = require_pc(request)
        rows = store.q("SELECT * FROM devices WHERE account_id=? AND id!=?", me["account_id"], me["id"])
        devices = [{"id": d["id"], "label": d["label"], "mode": d["mode"], "place": d["place"],
                    "online": store.pc_online(d["id"])}
                   for d in rows]
        devices.sort(key=lambda d: (not d["online"], d["label"].lower()))
        return {"devices": devices}

    @app.get("/api/transfers")
    async def list_transfers(request: Request):
        me = require_pc(request)
        rows = store.q("SELECT * FROM transfers WHERE account_id=? AND (from_dev=? OR to_dev=?) ORDER BY created DESC",
                       me["account_id"], me["id"], me["id"])
        items = [store.transfer_public(r, me["id"]) for r in rows]
        used = store.account_used_bytes(me["account_id"])
        return {
            "incoming": [t for t in items if t["direction"] == "in" and t["done"]],
            "outgoing": [t for t in items if t["direction"] == "out"],
            "max_mb": settings.transfer_max_mb, "quota_mb": settings.transfer_quota_mb, "used": used,
            "ttl_hours": settings.transfer_ttl_hours, "chunk_mb": settings.transfer_chunk_mb,
        }

    @app.post("/api/transfers")
    async def create_transfer(request: Request):
        me = require_pc(request)
        limiter.hit(f"transfer:{me['account_id']}", 60, 600)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(400, "Неверный запрос")
        name = safe_filename(body.get("name") if isinstance(body.get("name"), str) else "")
        size = body.get("size")
        if not isinstance(size, int) or size <= 0:
            raise HTTPException(400, "Пустой файл отправлять незачем")
        target = store.device(body.get("to")) if isinstance(body.get("to"), str) else None
        if not target or target["account_id"] != me["account_id"] or target["id"] == me["id"]:
            raise HTTPException(404, "Компьютер-получатель не найден")
        check_space(me["account_id"], size)
        mime = body.get("mime") if isinstance(body.get("mime"), str) else ""
        tid = uuid.uuid4().hex
        store.run("INSERT INTO transfers (id, account_id, from_dev, from_label, to_dev, name, size, mime, created) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", tid, me["account_id"], me["id"], me["label"], target["id"],
                  name, size, normalize_mime(mime) or mimetypes.guess_type(name)[0] or "application/octet-stream",
                  time.time())
        store.transfer_path(tid).touch()
        return store.transfer_public(store.one("SELECT * FROM transfers WHERE id=?", tid), me["id"])

    @app.put("/api/transfers/{tid}/data")
    async def upload_transfer_chunk(tid: str, request: Request, offset: int = -1):
        """Одна часть файла. Сервер принимает части строго по порядку: offset должен
        совпасть с тем, сколько уже получено, — иначе ответ 409 с правильным местом."""
        me = require_pc(request)
        async with store.transfer_locks[tid]:
            row = my_transfer(tid, me)
            if row["from_dev"] != me["id"]:
                raise HTTPException(403, "Догружать файл может только отправитель")
            if row["done"]:
                return {"received": row["received"], "done": True}
            if offset != row["received"]:
                return JSONResponse({"detail": "Не то место в файле", "received": row["received"]}, status_code=409)
            received = await write_chunk(store.transfer_path(tid), row["size"], offset, request)
            done = time.time() if received == row["size"] else None
            store.run("UPDATE transfers SET received=?, done=? WHERE id=?", received, done, tid)
        if done:
            row = store.one("SELECT * FROM transfers WHERE id=?", tid)
            await transfers_changed(row)
            store.push(f"dev:{row['to_dev']}", {
                "title": T("📦 Файл с «{from_label}»", from_label=row['from_label']),
                "body": T("{name} · {n} МБ — скачай в течение {transfer_ttl_hours} ч", name=row['name'], n=round(row['size'] / MB, 1), transfer_ttl_hours=settings.transfer_ttl_hours),
                "url": "/", "tag": f"transfer-{tid}",
            })
        return {"received": received, "done": bool(done)}

    @app.delete("/api/transfers/{tid}")
    async def delete_transfer(tid: str, request: Request):
        me = require_pc(request)
        row = my_transfer(tid, me)
        store.delete_transfer(tid)
        await transfers_changed(row)
        return {"ok": True}

    @app.get("/x/{tid}")
    async def download_transfer(tid: str, request: Request):
        # Скачивание поддерживает «докачку» (Range): Chrome продолжит прерванную загрузку.
        dev = store.device_by_token(request.cookies.get(PC_COOKIE))
        row = store.one("SELECT * FROM transfers WHERE id=?", tid)
        if not dev or not row or row["account_id"] != dev["account_id"] or dev["id"] not in (row["from_dev"], row["to_dev"]):
            raise HTTPException(404, "Файл не найден — возможно, прошли сутки и он удалён")
        if not row["done"]:
            raise HTTPException(409, "Файл ещё загружается")
        return FileResponse(store.transfer_path(tid), media_type="application/octet-stream", filename=row["name"],
                            content_disposition_type="attachment", headers={"Content-Security-Policy": "sandbox"})

    def account_of(role: str, who: sqlite3.Row) -> str:
        return who["account_id"] if role == "pc" else who["id"]

    def new_invite_code() -> str:
        """9 цифр для приглашения в чат. Совпадение с действующим кодом почти невозможно, но проверяем."""
        while True:
            code = f"{secrets.randbelow(10**9):09d}"
            if not store.one("SELECT 1 FROM rooms WHERE invite_code=?", store.keyed_hash(code)):
                return code

    # ------------------------------------------------------- чаты с людьми
    # Владелец (аккаунт) создаёт чат и получает одноразовый код/ссылку на сутки.
    # Собеседник вводит код — и без регистрации попадает в общий чат: текст, фото, голосовые,
    # файлы до 10 ГБ в обе стороны. Его браузер получает cookie pd_rg (в базе — только отпечаток).
    # Текст хранится, пока чат не закроют; файлы — сутки; чат без активности 30 дней закрывается сам.

    def clean_name(value, default: str = "") -> str:
        text = re.sub(r"[\x00-\x1f\x7f]", "", value if isinstance(value, str) else "").strip()
        return text[:40] or default

    def room_side(room: sqlite3.Row, cookies) -> str | None:
        """Кто открыл чат: "owner" (телефон или компьютер владельца), "guest" (собеседник) или никто."""
        acc = store.account_by_token(cookies.get(PHONE_COOKIE))
        if acc and acc["id"] == room["account_id"]:
            return "owner"
        dev = store.device_by_token(cookies.get(PC_COOKIE))
        if dev and dev["account_id"] and dev["account_id"] == room["account_id"]:
            return "owner"
        key = cookies.get(ROOM_COOKIE)
        if key and room["guest_hash"] and hmac.compare_digest(token_hash(key), room["guest_hash"]):
            return "guest"
        return None

    def room_member(rid: str, request: Request) -> tuple[sqlite3.Row, str]:
        role_of(request, "room")
        room = store.one("SELECT * FROM rooms WHERE id=?", rid)
        side = room_side(room, request.cookies) if room else None
        if not side:
            raise HTTPException(404, "Чат не найден — возможно, его закрыли")
        if side == "owner":
            store.run("UPDATE accounts SET last_active=? WHERE id=?", time.time(), room["account_id"])
        return room, side

    def room_owner(rid: str, request: Request) -> sqlite3.Row:
        room, side = room_member(rid, request)
        if side != "owner":
            raise HTTPException(403, "Это может только тот, кто создал чат")
        return room

    def room_last(rid: str, unread_from: str, read_at: float) -> tuple[dict | None, int]:
        last = store.one("SELECT * FROM room_messages WHERE room_id=? AND done IS NOT NULL "
                         "ORDER BY created DESC LIMIT 1", rid)
        unread = store.one("SELECT COUNT(*) AS n FROM room_messages WHERE room_id=? AND sender=? "
                           "AND done IS NOT NULL AND created>?", rid, unread_from, read_at)["n"]
        info = {"sender": last["sender"], "preview": preview(last), "created": last["created"]} if last else None
        return info, unread

    def room_summary(room: sqlite3.Row) -> dict:
        """Строка в списке чатов владельца."""
        last, unread = room_last(room["id"], "guest", room["owner_read_at"])
        pending = bool(room["invite_code"]) and room["invite_expires"] > time.time()
        return {"id": room["id"], "title": room["title"], "owner_name": room["owner_name"],
                "joined": bool(room["guest_hash"]), "online": store.room_online(room["id"], "guest"),
                "unread": unread, "last": last, "last_activity": room["last_activity"], "created": room["created"],
                "invite_expires": room["invite_expires"] if pending else None}

    def room_guest_summary(room: sqlite3.Row) -> dict:
        last, unread = room_last(room["id"], "owner", room["guest_read_at"])
        return {"id": room["id"], "title": room["owner_name"], "unread": unread, "last": last, "guest": True,
                "joined": True, "online": store.room_online(room["id"], "owner"), "last_activity": room["last_activity"]}

    def new_invite(rid: str, request: Request) -> dict:
        code = new_invite_code()
        token = secrets.token_urlsafe(24)
        expires = time.time() + ROOM_INVITE_HOURS * 3600
        store.run("UPDATE rooms SET invite_code=?, invite_token=?, invite_expires=? WHERE id=?",
                  store.keyed_hash(code), store.keyed_hash(token), expires, rid)
        return {"code": f"{code[:3]} {code[3:6]} {code[6:]}", "link": f"{base_url(request)}/j/{token}",
                "get_url": f"{base_url(request)}/get", "expires": expires}

    async def room_presence(rid: str) -> None:
        await store.to_room(rid, {"type": "presence", "chat_id": rid,
                                  "guest_online": store.room_online(rid, "guest"),
                                  "owner_online": store.room_online(rid, "owner")})

    def push_room_owner(room: sqlite3.Row, payload: dict, ttl: int = DAY) -> None:
        store.push(f"acc:{room['account_id']}", payload, ttl)
        for d in store.q("SELECT id FROM devices WHERE account_id=? AND mode='remember'", room["account_id"]):
            store.push(f"dev:{d['id']}", payload, ttl)

    async def room_posted(room: sqlite3.Row, side: str, row: sqlite3.Row) -> dict:
        """Новое сообщение: показать обеим сторонам, обновить списки, отправить уведомление."""
        message = store.room_message_public(row)
        now = time.time()
        read_col = "owner_read_at" if side == "owner" else "guest_read_at"
        store.run(f"UPDATE rooms SET last_activity=?, {read_col}=? WHERE id=?", now, now + 1, room["id"])
        await store.to_room(room["id"], {"type": "message", "chat_id": room["id"], "message": message})
        await store.to_account(room["account_id"], {"type": "rooms_changed"})
        body = preview(row)
        url, tag = f"/room/{room['id']}", f"room-{room['id']}"
        if side == "guest":
            if not store.room_online(room["id"], "owner"):
                push_room_owner(room, {"title": f"💬 {room['title']}", "body": body, "url": url, "tag": tag})
        elif room["guest_hash"] and not store.room_online(room["id"], "guest"):
            store.push(f"guest:{room['guest_hash']}", {"title": f"💬 {room['owner_name']}", "body": body,
                                                         "url": url, "tag": tag})
        return message

    async def join_room(room: sqlite3.Row, request: Request) -> JSONResponse:
        """Собеседник вошёл по коду или ссылке: приглашение сгорает, браузер получает ключ чата."""
        if room_side(room, request.cookies) == "owner":
            raise HTTPException(400, "Это приглашение в твой же чат. Отправь код собеседнику — войти должен он")
        key = request.cookies.get(ROOM_COOKIE) or ""
        if not re.fullmatch(r"[\w-]{32,64}", key):
            key = secrets.token_urlsafe(32)
        h = token_hash(key)
        old = room["guest_hash"]
        now = time.time()
        store.run("UPDATE rooms SET guest_hash=?, invite_code=NULL, invite_token=NULL, invite_expires=0, "
                  "joined=?, last_activity=? WHERE id=?", h, now, now, room["id"])
        if old and old != h:  # по новому коду вошёл другой браузер — старый вход больше не работает
            await store.kick_room(room["id"], "guest", "replaced")
        await room_presence(room["id"])
        await store.to_account(room["account_id"], {"type": "rooms_changed"})
        await store.to_room(room["id"], {"type": "joined", "chat_id": room["id"]}, side="owner")
        push_room_owner(room, {"title": T("✅ {title} вошёл в чат", title=room['title']), "body": "Можно переписываться",
                               "url": f"/room/{room['id']}", "tag": f"room-{room['id']}"})
        response = JSONResponse({"room": room["id"]})
        response.set_cookie(ROOM_COOKIE, key, max_age=PHONE_COOKIE_DAYS * DAY, httponly=True,
                            samesite="lax", secure=is_https(request), path="/")
        return response

    @app.get("/room/{rid}", include_in_schema=False)
    async def room_page(rid: str):
        return FileResponse(STATIC_DIR / "room.html")

    @app.get("/j/{token}", include_in_schema=False)
    async def room_invite_page(token: str):
        # Приглашение здесь НЕ тратится (его тратит кнопка на странице через POST):
        # превью ссылок в WhatsApp/Telegram не «съедят» одноразовую ссылку.
        return FileResponse(STATIC_DIR / "room.html")

    @app.get("/api/rooms")
    async def list_rooms(request: Request):
        role, _, who = tool_owner(request)
        rooms = [room_summary(r) for r in
                 store.q("SELECT * FROM rooms WHERE account_id=? ORDER BY last_activity DESC", account_of(role, who))]
        # Чаты, куда этот же браузер вошёл по чужому коду, — в том же списке.
        if g := guest_key(request):
            rooms += [room_guest_summary(r) for r in store.q("SELECT * FROM rooms WHERE guest_hash=?", g)]
            if role == "phone" and (acc := phone_account(request.cookies)):
                store.link_guest(g, acc["id"])  # тот же телефон — звонки этих чатов и на аккаунт
        rooms.sort(key=lambda r: r["last_activity"], reverse=True)
        return {"rooms": rooms, "idle_days": settings.room_idle_days, "file_ttl_hours": settings.transfer_ttl_hours}

    @app.post("/api/rooms")
    async def create_room(request: Request):
        role, _, who = tool_owner(request)
        account_id = account_of(role, who)
        limiter.hit(f"room-new:{account_id}", 20, 600)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(400, "Неверный запрос")
        if store.one("SELECT COUNT(*) AS n FROM rooms WHERE account_id=?", account_id)["n"] >= MAX_ROOMS:
            raise HTTPException(400, T("Не больше {MAX_ROOMS} чатов. Закрой старые", MAX_ROOMS=MAX_ROOMS))
        rid = uuid.uuid4().hex
        now = time.time()
        store.run("INSERT INTO rooms (id, account_id, title, owner_name, created, last_activity) VALUES (?,?,?,?,?,?)",
                  rid, account_id, clean_name(body.get("title"), "Собеседник"),
                  clean_name(body.get("owner_name"), "PhoneDrop"), now, now)
        await store.to_account(account_id, {"type": "rooms_changed"})
        return {"room": room_summary(store.one("SELECT * FROM rooms WHERE id=?", rid))}

    @app.get("/api/rooms/{rid}")
    async def get_room(rid: str, request: Request):
        room, side = room_member(rid, request)
        now = time.time()
        store.run(f"UPDATE rooms SET {side}_read_at=? WHERE id=?", now, rid)
        rows = store.q("SELECT * FROM (SELECT * FROM room_messages WHERE room_id=? AND done IS NOT NULL "
                       "ORDER BY created DESC LIMIT 1000) ORDER BY created", rid)
        mine = store.q("SELECT * FROM room_messages WHERE room_id=? AND sender=? AND done IS NULL ORDER BY created",
                       rid, side)
        owner = side == "owner"
        return {
            "room": {"id": rid, "me": side, "title": room["title"] if owner else room["owner_name"],
                     "owner_name": room["owner_name"], "joined": bool(room["guest_hash"]),
                     "peer_online": store.room_online(rid, "guest" if owner else "owner"),
                     "invite_expires": room["invite_expires"] if owner and room["invite_code"]
                     and room["invite_expires"] > now else None},
            "messages": [store.room_message_public(r) for r in rows],
            "uploads": [{"id": r["id"], "name": r["name"], "size": r["size"], "received": r["received"],
                         "kind": r["kind"]} for r in mine],
            "chunk_mb": settings.transfer_chunk_mb, "max_mb": settings.transfer_max_mb,
            "file_ttl_hours": settings.transfer_ttl_hours, "idle_days": settings.room_idle_days,
            "vapid_key": store.vapid_public,
        }

    @app.post("/api/rooms/{rid}/read")
    async def read_room(rid: str, request: Request):
        room, side = room_member(rid, request)
        store.run(f"UPDATE rooms SET {side}_read_at=? WHERE id=?", time.time(), rid)
        if side == "owner":
            await store.to_account(room["account_id"], {"type": "rooms_changed"})
        return {"ok": True}

    @app.post("/api/rooms/{rid}/invite")
    async def room_invite(rid: str, request: Request):
        """Новый код и ссылка (старые перестают работать). Кто войдёт — тот и станет собеседником."""
        room = room_owner(rid, request)
        limiter.hit(f"room-invite:{rid}", 20, 600)
        invite = new_invite(rid, request)
        await store.to_account(room["account_id"], {"type": "rooms_changed"})
        return {**invite, "replaces": bool(room["guest_hash"])}

    @app.post("/api/rooms/{rid}/rename")
    async def rename_room(rid: str, request: Request):
        room = room_owner(rid, request)
        body = await request.json()
        title = clean_label(body.get("title") if isinstance(body, dict) and isinstance(body.get("title"), str) else "")
        store.run("UPDATE rooms SET title=? WHERE id=?", title, rid)
        await store.to_account(room["account_id"], {"type": "rooms_changed"})
        return {"title": title}

    @app.delete("/api/rooms/{rid}")
    async def close_room(rid: str, request: Request):
        room_owner(rid, request)
        await store.close_room(rid, "room_closed")
        return {"ok": True}

    @app.post("/api/rooms/{rid}/leave")
    async def leave_room(rid: str, request: Request):
        room, side = room_member(rid, request)
        if side != "guest":
            raise HTTPException(400, "Создатель чата может его только закрыть")
        store.run("UPDATE rooms SET guest_hash=NULL WHERE id=?", rid)
        await store.kick_room(rid, "guest", "left")
        await room_presence(rid)
        await store.to_room(rid, {"type": "left", "chat_id": rid}, side="owner")
        await store.to_account(room["account_id"], {"type": "rooms_changed"})
        push_room_owner(room, {"title": T("🚪 {title} вышел из чата", title=room['title']),
                               "body": "Чтобы продолжить, отправь ему новый код", "url": f"/room/{rid}",
                               "tag": f"room-{rid}"})
        return {"ok": True}

    @app.post("/api/rooms/{rid}/messages")
    async def room_send_text(rid: str, request: Request):
        room, side = room_member(rid, request)
        limiter.hit(f"room-send:{rid}:{side}", settings.sends_per_min, 60)
        body = await request.json()
        text = body.get("text") if isinstance(body, dict) and isinstance(body.get("text"), str) else ""
        text = text.replace("\r\n", "\n").strip()
        if not text:
            raise HTTPException(400, "Пустое сообщение")
        if len(text) > MAX_TEXT_CHARS:
            raise HTTPException(413, T("Слишком длинный текст (максимум {MAX_TEXT_CHARS} символов)", MAX_TEXT_CHARS=MAX_TEXT_CHARS))
        mid, now = uuid.uuid4().hex, time.time()
        store.run("INSERT INTO room_messages (id, room_id, sender, kind, created, text, done) VALUES (?,?,?,?,?,?,?)",
                  mid, rid, side, "text", now, text, now)
        return {"message": await room_posted(room, side, store.one("SELECT * FROM room_messages WHERE id=?", mid))}

    @app.post("/api/rooms/{rid}/files")
    async def room_add_file(rid: str, request: Request):
        """Начать отправку файла (или голосового): дальше он грузится частями, как в «Передачах»."""
        room, side = room_member(rid, request)
        limiter.hit(f"room-file:{rid}:{side}", 120, 600)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(400, "Неверный запрос")
        size = body.get("size")
        if not isinstance(size, int) or size <= 0:
            raise HTTPException(400, "Пустой файл отправлять незачем")
        kind = "voice" if body.get("kind") == "voice" else "file"
        name = safe_filename(body.get("name") if isinstance(body.get("name"), str) else "")
        mime = normalize_mime(body.get("mime") if isinstance(body.get("mime"), str) else "") or \
            mimetypes.guess_type(name)[0] or "application/octet-stream"
        duration = None
        if kind == "voice":
            if not mime.startswith("audio/"):
                raise HTTPException(400, "Голосовое сообщение должно быть аудиофайлом")
            if size > MAX_VOICE_MB * MB:
                raise HTTPException(413, "Слишком длинное голосовое")
            try:
                duration = round(min(max(float(body.get("duration") or 0), 0.0), MAX_VOICE_SEC), 1)
            except (TypeError, ValueError):
                duration = 0.0
            name = f"voice-{time.strftime('%H%M%S')}{mimetypes.guess_extension(mime) or '.webm'}"
        if store.one("SELECT COUNT(*) AS n FROM room_messages WHERE room_id=? AND sender=? AND done IS NULL",
                     rid, side)["n"] >= 20:
            raise HTTPException(429, "Слишком много незаконченных загрузок — дождись их или удали")
        check_space(room["account_id"], size)
        mid = uuid.uuid4().hex
        store.run("INSERT INTO room_messages (id, room_id, sender, kind, created, name, size, mime, duration) "
                  "VALUES (?,?,?,?,?,?,?,?,?)", mid, rid, side, kind, time.time(), name, size, mime, duration)
        store.room_path(mid).touch()
        return {"id": mid, "name": name, "size": size, "received": 0, "kind": kind}

    def my_room_upload(rid: str, mid: str, side: str) -> sqlite3.Row:
        row = store.one("SELECT * FROM room_messages WHERE id=? AND room_id=? AND sender=? AND kind!='text'",
                        mid, rid, side)
        if not row:
            raise HTTPException(404, "Файл не найден — возможно, прошли сутки и загрузка удалена")
        return row

    @app.get("/api/rooms/{rid}/files/{mid}")
    async def room_file_status(rid: str, mid: str, request: Request):
        _, side = room_member(rid, request)
        row = my_room_upload(rid, mid, side)
        data = {"received": row["received"], "done": bool(row["done"])}
        if row["done"]:
            data["message"] = store.room_message_public(row)
        return data

    @app.put("/api/rooms/{rid}/files/{mid}/data")
    async def room_upload_chunk(rid: str, mid: str, request: Request, offset: int = -1):
        room, side = room_member(rid, request)
        async with store.transfer_locks[mid]:
            row = my_room_upload(rid, mid, side)
            if row["done"]:
                return {"received": row["received"], "done": True}
            if offset != row["received"]:
                return JSONResponse({"detail": "Не то место в файле", "received": row["received"]}, status_code=409)
            received = await write_chunk(store.room_path(mid), row["size"], offset, request)
            done = time.time() if received == row["size"] else None
            if done:  # файл появляется в чате в момент, когда загрузился целиком
                store.run("UPDATE room_messages SET received=?, done=?, created=? WHERE id=?", received, done, done, mid)
            else:
                store.run("UPDATE room_messages SET received=? WHERE id=?", received, mid)
        if done:
            await room_posted(room, side, store.one("SELECT * FROM room_messages WHERE id=?", mid))
        return {"received": received, "done": bool(done)}

    @app.delete("/api/rooms/{rid}/messages/{mid}")
    async def room_delete_message(rid: str, mid: str, request: Request):
        room, side = room_member(rid, request)
        row = store.one("SELECT * FROM room_messages WHERE id=? AND room_id=?", mid, rid)
        if not row:
            raise HTTPException(404, "Сообщение не найдено")
        if row["sender"] != side:
            raise HTTPException(403, "Удалять можно только свои сообщения")
        store.delete_room_message(row)
        await store.to_room(rid, {"type": "deleted", "chat_id": rid, "id": mid})
        await store.to_account(room["account_id"], {"type": "rooms_changed"})
        return {"ok": True}

    @app.get("/api/guest/rooms")
    async def guest_rooms(request: Request):
        """Чаты, в которые этот браузер вошёл по коду (для страницы /get)."""
        key = request.cookies.get(ROOM_COOKIE)
        rows = store.q("SELECT * FROM rooms WHERE guest_hash=? ORDER BY last_activity DESC", token_hash(key)) if key else []
        return {"rooms": [room_guest_summary(r) for r in rows], "vapid_key": store.vapid_public,
                "google": settings.google_enabled}

    def invite_by_token(token: str) -> sqlite3.Row:
        room = store.one("SELECT * FROM rooms WHERE invite_token=?", store.keyed_hash(token)) if token else None
        if not room or room["invite_expires"] < time.time():
            raise HTTPException(404, "Приглашение не работает: его уже использовали или прошли сутки. "
                                     "Попроси новый код")
        return room

    @app.get("/api/rooms/invite/{token}")
    async def room_invite_info(token: str, request: Request):
        limiter.hit(f"code:{client_ip(request)}", 30, 600)
        room = invite_by_token(token)
        return {"owner_name": room["owner_name"], "mine": room_side(room, request.cookies) == "owner"}

    @app.post("/api/rooms/join")
    async def room_join(request: Request):
        check_origin(request.headers)
        limiter.hit(f"code:{client_ip(request)}", 30, 600)
        body = await request.json()
        token = body.get("token") if isinstance(body, dict) and isinstance(body.get("token"), str) else ""
        return await join_room(invite_by_token(token), request)

    def room_file_row(mid: str, request: Request) -> sqlite3.Row:
        row = store.one("SELECT * FROM room_messages WHERE id=? AND kind!='text' AND done IS NOT NULL", mid)
        room = store.one("SELECT * FROM rooms WHERE id=?", row["room_id"]) if row else None
        if not room or not room_side(room, request.cookies):
            raise HTTPException(404, "Файл не найден")
        if row["expired"]:
            raise HTTPException(410, T("Файл удалён: файлы в чате хранятся {transfer_ttl_hours} ч", transfer_ttl_hours=settings.transfer_ttl_hours))
        return row

    @app.get("/r/{mid}")
    async def room_file(mid: str, request: Request, dl: int = 0):
        row = room_file_row(mid, request)
        mime = row["mime"] or "application/octet-stream"
        inline_ok = viewable(mime) and not dl
        if not viewable(mime):
            mime = "application/octet-stream"
        headers = {}
        if (policy := file_csp(mime)) is not None:
            headers["Content-Security-Policy"] = policy
        return FileResponse(store.room_path(mid), media_type=mime, filename=row["name"],
                            content_disposition_type="inline" if inline_ok else "attachment", headers=headers)

    @app.get("/r/{mid}/preview")
    async def room_file_preview(mid: str, request: Request):
        """Word/Excel/PowerPoint из чата с человеком — просмотр как PDF."""
        try:
            row = room_file_row(mid, request)
        except HTTPException as exc:
            return PlainTextResponse(exc.detail, exc.status_code)
        if convert_to(row["name"], row["mime"]) != "pdf":
            return PlainTextResponse("Этот файл нельзя показать как PDF", 404)
        if row["size"] > settings.tool_max_mb * MB:
            return PlainTextResponse(T("Файл больше {tool_max_mb} МБ — его можно только скачать", tool_max_mb=settings.tool_max_mb), 413)
        cached = store.room_preview_path(mid)
        async with store.preview_locks[mid]:
            if not cached.exists():
                limiter.hit(f"tool:room:{row['room_id']}", settings.tools_per_min, 60)
                work = store.tmp_root / uuid.uuid4().hex
                try:
                    (out,) = await run_converter("office-pdf", [(store.room_path(mid), row["name"], row["mime"])], {}, work)
                    out.replace(cached)
                except HTTPException as exc:
                    return PlainTextResponse(T("Не получилось показать документ: {detail}", detail=exc.detail), exc.status_code)
                finally:
                    shutil.rmtree(work, ignore_errors=True)
        store.preview_locks.pop(mid, None)
        return FileResponse(cached, media_type="application/pdf", filename=f"{stem(row['name'])}.pdf",
                            content_disposition_type="inline")

    async def room_socket(websocket: WebSocket) -> None:
        rid = websocket.query_params.get("room", "")
        room = store.one("SELECT * FROM rooms WHERE id=?", rid)
        side = room_side(room, websocket.cookies) if room else None
        await websocket.accept()
        if not side:
            await websocket.send_json({"type": "closed", "reason": "unauthorized"})
            await websocket.close(code=4401)
            return
        store.room_sockets[rid][websocket] = side

        async def announce():
            await room_presence(rid)
            await store.to_account(room["account_id"], {"type": "rooms_changed"})

        await announce()
        try:
            while True:
                await websocket.receive_text()  # пинги от браузера держат соединение
        except WebSocketDisconnect:
            pass
        finally:
            pool = store.room_sockets.get(rid)
            if pool is not None:
                pool.pop(websocket, None)
                if not pool:
                    store.room_sockets.pop(rid, None)
            if store.one("SELECT 1 FROM rooms WHERE id=?", rid):
                await announce()

    # ---------- получатель (без регистрации)

    @app.get("/get", include_in_schema=False)
    async def guest_code_page():
        return FileResponse(STATIC_DIR / "guest.html")

    @app.post("/api/get/code")
    async def guest_by_code(request: Request):
        """Собеседник вводит код приглашения на /get — и попадает в чат."""
        check_origin(request.headers)
        # Защита от подбора: 10 попыток за 10 минут с одного адреса и общий «предохранитель» на всех.
        limiter.hit(f"code:{client_ip(request)}", 10, 600)
        limiter.hit("code:all", 600, 600)
        body = await request.json()
        raw = body.get("code") if isinstance(body, dict) and isinstance(body.get("code"), str) else ""
        code = re.sub(r"\D", "", raw)
        room = store.one("SELECT * FROM rooms WHERE invite_code=?", store.keyed_hash(code)) if len(code) == 9 else None
        if not room or room["invite_expires"] < time.time():
            raise HTTPException(404, "Код не подходит: проверь цифры. Код одноразовый и действует сутки")
        return await join_room(room, request)

    @app.get("/f/{mid}")
    async def get_file(mid: str, request: Request, dl: int = 0):
        # Файл отдаётся только участникам того чата, которому он принадлежит.
        row = store.one("SELECT * FROM messages WHERE id=? AND kind!='text'", mid)
        dev = store.device(row["device_id"]) if row else None
        pc = store.device_by_token(request.cookies.get(PC_COOKIE))
        acc = store.account_by_token(request.cookies.get(PHONE_COOKIE))
        allowed = dev is not None and (
            (pc is not None and pc["id"] == dev["id"]) or (acc is not None and acc["id"] == dev["account_id"])
        )
        if not allowed:
            raise HTTPException(404, "Файл не найден")
        if row["expired"]:
            raise HTTPException(410, T("Файл удалён: он хранился {file_ttl_days} дней", file_ttl_days=settings.file_ttl_days))
        mime = row["mime"] or "application/octet-stream"
        inline_ok = viewable(mime) and not dl
        if not viewable(mime):
            mime = "application/octet-stream"
        headers = {}
        if (policy := file_csp(mime)) is not None:
            headers["Content-Security-Policy"] = policy
        return FileResponse(
            store.file_path(dev["id"], row["id"]),
            media_type=mime,
            filename=row["name"],
            content_disposition_type="inline" if inline_ok else "attachment",
            headers=headers,
        )

    @app.get("/f/{mid}/preview")
    async def preview_file(mid: str, request: Request):
        """Word/Excel/PowerPoint: показываем как PDF прямо в браузере (без скачивания)."""
        row = store.one("SELECT * FROM messages WHERE id=? AND kind='file'", mid)
        dev = store.device(row["device_id"]) if row else None
        allowed = dev is not None and (f"dev:{dev['id']}" in owner_from_cookies(request) or
                                       f"acc:{dev['account_id']}" in owner_from_cookies(request))
        if not allowed or convert_to(row["name"], row["mime"]) != "pdf":
            return PlainTextResponse("Файл не найден", 404)
        if row["expired"]:
            return PlainTextResponse(T("Файл удалён: он хранился {file_ttl_days} дней", file_ttl_days=settings.file_ttl_days), 410)
        cached = store.preview_path(dev["id"], row["id"])
        async with store.preview_locks[mid]:  # два одновременных открытия — одна конвертация
            if not cached.exists():
                limiter.hit(f"tool:{dev['id']}", settings.tools_per_min, 60)
                work = store.tmp_root / uuid.uuid4().hex
                try:
                    (out,) = await run_converter(
                        "office-pdf", [(store.file_path(dev["id"], row["id"]), row["name"], row["mime"])], {}, work)
                    out.replace(cached)
                except HTTPException as exc:
                    return PlainTextResponse(T("Не получилось показать документ: {detail}", detail=exc.detail), exc.status_code)
                finally:
                    shutil.rmtree(work, ignore_errors=True)
        store.preview_locks.pop(mid, None)
        return FileResponse(cached, media_type="application/pdf", filename=f"{stem(row['name'])}.pdf",
                            content_disposition_type="inline")

    @app.post("/api/messages/{mid}/convert")
    async def convert_message(mid: str, request: Request):
        """Кнопка «В PDF» / «В JPG» у файла в чате: результат появляется в чате новым файлом."""
        role = role_of(request)
        row = store.one("SELECT * FROM messages WHERE id=? AND kind='file'", mid)
        dev = store.device(row["device_id"]) if row else None
        if role == "pc":
            allowed = dev is not None and dev["id"] == require_pc(request)["id"]
        else:
            allowed = dev is not None and dev["account_id"] == require_phone(request)["id"]
        if not allowed:
            raise HTTPException(404, "Файл не найден")
        if row["expired"]:
            raise HTTPException(410, "Файл уже удалён")
        target = convert_to(row["name"], row["mime"])
        if target is None:
            raise HTTPException(400, "Этот файл нельзя конвертировать")
        limiter.hit(f"tool:{dev['id']}", settings.tools_per_min, 60)
        source = [(store.file_path(dev["id"], row["id"]), row["name"], row["mime"])]
        work = store.tmp_root / uuid.uuid4().hex
        try:
            if target == "pdf":
                (out,) = await run_converter("office-pdf", source, {}, work)
                result = [(out, f"{stem(row['name'])}.pdf", "application/pdf")]
            else:
                (out,) = await run_converter("images-jpg", source, {"preset": "original"}, work)
                result = [(out, f"{stem(row['name'])}.jpg", "image/jpeg")]
            uploads = uploads_from_paths(result)
            try:
                items = await add_messages(dev, role, [], uploads, None, None)
            finally:
                for up in uploads:
                    up.file.close()
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return {"messages": items}

    # ---------------------------------------------------------- инструменты

    # ------------------------------------------------------------ сканер 2.0
    # Каждое фото загружается ОДИН раз. Дальше телефон присылает только настройки
    # (уголки, режим, контраст…), а превью и PDF сервер делает из уже загруженного фото.

    def scan_page(pid: str, owners: set[str]) -> sqlite3.Row:
        row = store.one("SELECT * FROM scan_pages WHERE id=?", pid)
        if not row or row["owner"] not in owners or not store.scan_path(pid, "orig").exists():
            raise HTTPException(404, T("Страница не найдена — фото хранятся {tool_ttl_min} минут", tool_ttl_min=settings.tool_ttl_min))
        store.run("UPDATE scan_pages SET created=? WHERE id=?", time.time(), pid)  # продлеваем, пока работаем
        return row

    @app.post("/api/scan/pages")
    async def scan_add_pages(request: Request):
        owner = tool_user(request)
        limiter.hit(f"tool:{owner}", settings.tools_per_min, 60)
        ensure_disk_space()
        work = store.tmp_root / uuid.uuid4().hex
        work.mkdir(parents=True)
        pages = []
        try:
            form = await read_form(request, settings.tool_max_mb)
            try:
                uploads = [v for v in form.getlist("files") if isinstance(v, UploadFile)]
                if not uploads or len(uploads) > 20:
                    raise HTTPException(400, "Добавь от 1 до 20 фото за раз")
                for up in uploads:
                    name = safe_filename(up.filename)
                    mime = normalize_mime(up.content_type) or mimetypes.guess_type(name)[0] or ""
                    if not is_image(name, mime):
                        raise HTTPException(400, T("«{name}» — не фото", name=name))
                    pid = uuid.uuid4().hex
                    orig = store.scan_path(pid, "orig")
                    if await run_in_threadpool(copy_limited, up.file, orig, settings.tool_max_mb * MB) is None:
                        orig.unlink(missing_ok=True)
                        raise HTTPException(413, T("Слишком большое фото. Лимит {tool_max_mb} МБ", tool_max_mb=settings.tool_max_mb))
                    try:
                        info = (await converter_post("/scan/prepare", [(orig, name, mime)], {})).json()
                        store.scan_path(pid, "work").write_bytes(base64.b64decode(info["work"]))
                    except BaseException:
                        orig.unlink(missing_ok=True)
                        raise
                    store.run("INSERT INTO scan_pages (id, owner, name, created) VALUES (?,?,?,?)",
                              pid, owner, name, time.time())
                    pages.append({"id": pid, "name": name, "corners": info.get("corners"),
                                  "width": info.get("width"), "height": info.get("height"),
                                  "image_url": f"/s/{pid}/work"})
            finally:
                await form.close()
        except BaseException:
            for page in pages:  # что-то сломалось посреди пачки — убираем уже загруженное
                store.remove_scan_page(page["id"])
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return {"pages": pages}

    @app.get("/s/{pid}/work")
    async def scan_work_image(pid: str, request: Request):
        scan_page(pid, owner_from_cookies(request))
        return FileResponse(store.scan_path(pid, "work"), media_type="image/jpeg",
                            headers={"Content-Security-Policy": "sandbox"})

    @app.get("/s/{pid}/preview")
    async def scan_preview(pid: str, request: Request, p: str = ""):
        owners = owner_from_cookies(request)
        row = scan_page(pid, owners)
        limiter.hit(f"preview:{row['owner']}", 300, 60)
        if len(p) > 2000:
            raise HTTPException(400, "Слишком длинные параметры")
        response = await converter_post("/scan/render", [(store.scan_path(pid, "work"), "work.jpg", "image/jpeg")],
                                        {"params": p or "{}"})
        return Response(response.content, media_type="image/jpeg", headers={"Content-Security-Policy": "sandbox"})

    @app.post("/api/scan/pdf")
    async def scan_make_pdf(request: Request):
        owner = tool_user(request)
        limiter.hit(f"tool:{owner}", settings.tools_per_min, 60)
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("pages"), list) or not body["pages"]:
            raise HTTPException(400, "Добавь хотя бы одну страницу")
        if len(body["pages"]) > 50:
            raise HTTPException(400, "Не больше 50 страниц в одном PDF")
        common = {k: body.get(k) for k in ("mode", "contrast", "sharpness")}
        inputs, params = [], []
        for page in body["pages"]:
            pid = page.get("id") if isinstance(page, dict) else None
            row = scan_page(pid, {owner}) if isinstance(pid, str) else None
            if row is None:
                raise HTTPException(404, "Страница не найдена")
            inputs.append((store.scan_path(pid, "orig"), row["name"], "image/jpeg"))
            params.append({**common, "corners": page.get("corners"), "rot": page.get("rot", 0)})
        page_size = body.get("page_size") if body.get("page_size") in ("auto", "a4", "a5", "letter") else "auto"
        weight = body.get("weight") if body.get("weight") in ("light", "normal", "max") else "normal"
        title = safe_filename(body.get("name")) if isinstance(body.get("name"), str) else tr("Скан", lang_of(request))
        name = title if title.lower().endswith(".pdf") else f"{title}.pdf"
        work = store.tmp_root / uuid.uuid4().hex
        try:
            outs = await run_converter("scan-pdf", inputs, {
                "pages": json.dumps(params), "page_size": page_size, "weight": weight}, work)
            results = save_results(owner, outs, [(name, "application/pdf")])
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return {"results": results, "ttl_min": settings.tool_ttl_min}

    @app.post("/api/tools/send")
    async def send_tool_results(request: Request):
        """«Отправить на компьютер»: кладём готовые файлы в выбранный чат."""
        role, owner, who = tool_owner(request)
        body = await request.json()
        ids = body.get("ids") if isinstance(body, dict) else None
        if not isinstance(ids, list) or not ids or len(ids) > 200:
            raise HTTPException(400, "Нечего отправлять")
        dev = who if role == "pc" else phone_chat(who, body.get("chat_id"))
        limiter.hit(f"send:{who['id']}", settings.sends_per_min, 60)
        rows = []
        for rid in ids:
            row = store.one("SELECT * FROM tool_results WHERE id=? AND owner=?", rid, owner) if isinstance(rid, str) else None
            if not row or not store.tool_path(rid).exists():
                raise HTTPException(404, T("Файл не найден — результаты хранятся {tool_ttl_min} минут", tool_ttl_min=settings.tool_ttl_min))
            rows.append(row)
        uploads = uploads_from_paths([(store.tool_path(r["id"]), r["name"], r["mime"]) for r in rows])
        try:
            items = await add_messages(dev, role, [], uploads, None, None)
        finally:
            for up in uploads:
                up.file.close()
        return {"messages": items, "chat_id": dev["id"]}

    @app.post("/api/tools/{op}")
    async def run_tool(op: str, request: Request):
        if op not in TOOL_OPS:
            raise HTTPException(404, "Неизвестный инструмент")
        owner = tool_user(request)
        limiter.hit(f"tool:{owner}", settings.tools_per_min, 60)
        ensure_disk_space()
        work = store.tmp_root / uuid.uuid4().hex
        (work / "in").mkdir(parents=True)
        try:
            form = await read_form(request, settings.tool_max_mb)
            try:
                inputs = []
                for i, up in enumerate(v for v in form.getlist("files") if isinstance(v, UploadFile)):
                    dest = work / "in" / f"{i:03d}"
                    if await run_in_threadpool(copy_limited, up.file, dest, settings.tool_max_mb * MB) is None:
                        raise HTTPException(413, T("Слишком большой размер. Лимит {tool_max_mb} МБ за раз", tool_max_mb=settings.tool_max_mb))
                    mime = normalize_mime(up.content_type) or mimetypes.guess_type(up.filename or "")[0] or ""
                    inputs.append((dest, safe_filename(up.filename), mime))
                # Пароль (для «Пароль на PDF») уходит только конвертеру и нигде не сохраняется.
                options = {k: form.get(k)[:20000] for k in ("mode", "rotations", "preset", "size", "format", "pages",
                                                            "split", "password", "sign")
                           if isinstance(form.get(k), str)}
                if isinstance(form.get("fill"), str):   # «Заполнить»: много надписей — лимит больше
                    options["fill"] = form.get("fill")[:300_000]
                title = form.get("name") if isinstance(form.get("name"), str) else None
            finally:
                await form.close()
            check_tool_inputs(op, inputs)
            outs = await run_converter(op, inputs, options, work / "out")
            results = save_results(owner, outs, result_names(op, inputs, len(outs), title, lang_of(request), options))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return {"results": results, "ttl_min": settings.tool_ttl_min}

    @app.get("/t/{rid}")
    async def get_tool_result(rid: str, request: Request, dl: int = 0):
        row = store.one("SELECT * FROM tool_results WHERE id=?", rid)
        if not row or row["owner"] not in owner_from_cookies(request) or not store.tool_path(rid).exists():
            raise HTTPException(404, T("Файл не найден — результаты хранятся {tool_ttl_min} минут", tool_ttl_min=settings.tool_ttl_min))
        headers = {}
        if (policy := file_csp(row["mime"])) is not None:
            headers["Content-Security-Policy"] = policy
        return FileResponse(store.tool_path(rid), media_type=row["mime"], filename=row["name"],
                            content_disposition_type="attachment" if dl else "inline", headers=headers)

    # ------------------------------------------------------- уведомления

    def push_owner(request: Request) -> str:
        role = role_of(request)
        if role == "pc":
            return f"dev:{require_pc(request)['id']}"
        if role == "phone" and store.account_by_token(request.cookies.get(PHONE_COOKIE)):
            return f"acc:{require_phone(request)['id']}"
        # Страница чата с человеком или приложение собеседника: владелец — как его телефон/компьютер, собеседник — по своему ключу.
        if acc := store.account_by_token(request.cookies.get(PHONE_COOKIE)):
            return f"acc:{acc['id']}"
        if (dev := store.device_by_token(request.cookies.get(PC_COOKIE))) and dev["account_id"]:
            return f"dev:{dev['id']}"
        key = request.cookies.get(ROOM_COOKIE)
        if key and store.one("SELECT 1 FROM rooms WHERE guest_hash=?", token_hash(key)):
            return f"guest:{token_hash(key)}"
        raise not_linked

    @app.post("/api/push/subscribe")
    async def push_subscribe(request: Request):
        owner = push_owner(request)
        body = await request.json()
        try:
            endpoint = body["endpoint"]
            p256dh, auth = body["keys"]["p256dh"], body["keys"]["auth"]
        except (KeyError, TypeError):
            raise HTTPException(400, "Неверная подписка")
        host = (urlsplit(endpoint).hostname or "").lower() if isinstance(endpoint, str) else ""
        if not any(host == h or host.endswith("." + h) for h in settings.push_hosts):
            raise HTTPException(400, "Неверная подписка")
        if not (isinstance(endpoint, str) and endpoint.startswith("https://") and len(endpoint) < 1024
                and isinstance(p256dh, str) and len(p256dh) < 200 and isinstance(auth, str) and len(auth) < 100):
            raise HTTPException(400, "Неверная подписка")
        if owner.startswith("acc:") and (g := guest_key(request)):
            store.link_guest(g, owner[4:])
        store.run("DELETE FROM push_subs WHERE endpoint=?", endpoint)
        store.run("INSERT INTO push_subs (endpoint, owner, p256dh, auth, created, lang) VALUES (?,?,?,?,?,?)",
                  endpoint, owner, p256dh, auth, time.time(), lang_of(request))
        return {"ok": True}

    @app.post("/api/push/unsubscribe")
    async def push_unsubscribe(request: Request):
        owner = push_owner(request)
        body = await request.json()
        endpoint = body.get("endpoint") if isinstance(body, dict) else None
        store.run("DELETE FROM push_subs WHERE endpoint=? AND owner=?", endpoint, owner)
        return {"ok": True}


    # ------------------------------------------------------ для сисадмина (v2.3)
    # Проверки сети делает наш сервер — это «взгляд снаружи». Доступно только тем, у кого есть аккаунт
    # (владелец и добавленные им люди), не собеседникам-гостям. Подробности защиты — в app/nettools.py.

    def net_user(request: Request) -> str:
        who = tool_user(request)
        if who.startswith("guest:"):
            raise HTTPException(403, "Это доступно только пользователям с аккаунтом")
        return who

    async def net_body(request: Request) -> tuple[str, dict]:
        who = net_user(request)
        limiter.hit(f"net:{who}", 30, 60)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "Неверный запрос")
        return who, body

    def localize(obj, lang: str):
        """Ответ проверки — на языке человека (тексты проверок внутри — T-шаблоны)."""
        if isinstance(obj, T):
            return tr(obj, lang)
        if isinstance(obj, dict):
            return {k: localize(v, lang) for k, v in obj.items()}
        if isinstance(obj, list):
            return [localize(v, lang) for v in obj]
        return obj

    async def net_call(request: Request, coro):
        try:
            return localize(await coro, lang_of(request))
        except nettools.NetError as exc:
            raise HTTPException(400, exc.args[0])

    store.net_resolve = nettools.default_resolve   # тесты подменяют DNS и WHOIS
    store.net_transport = None

    @app.post("/api/net/dns")
    async def net_dns(request: Request):
        _, body = await net_body(request)
        return await net_call(request, nettools.dns_report(body.get("host"), store.net_resolve))

    @app.post("/api/net/ssl")
    async def net_ssl(request: Request):
        _, body = await net_body(request)
        return await net_call(request, nettools.ssl_report(body.get("host"), body.get("port") or 443, settings.net_allow_private))

    @app.post("/api/net/ports")
    async def net_ports(request: Request):
        who, body = await net_body(request)
        limiter.hit(f"net-ports:{who}", 60, 600)   # 60 проверок портов за 10 минут — это не сканер
        report = await net_call(request, nettools.ports_report(body.get("host"), body.get("ports"), settings.net_allow_private))
        report["from"] = await probe_origin()
        return report

    async def probe_origin() -> dict | None:
        """Откуда идут проверки: IP нашего сервера и страна (видно получателю — и важно при гео-фильтре)."""
        cached = getattr(store, "net_origin", None)
        if cached and cached[0] > time.time():
            return cached[1]
        origin = None
        host = urlsplit(settings.public_url).hostname or ""
        try:
            infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, None, family=socket.AF_INET), 5)
            ip = infos[0][4][0]
            info = await nettools.rdap(ip, store.net_transport)
            origin = {"ip": ip, "country": info.get("country")}
        except (nettools.NetError, ValueError, OSError, IndexError, asyncio.TimeoutError):
            origin = None
        store.net_origin = (time.time() + (DAY if origin else 600), origin)
        return origin

    @app.post("/api/net/whois")
    async def net_whois(request: Request):
        who, body = await net_body(request)
        limiter.hit(f"net-whois:{who}", 30, 600)
        return await net_call(request, nettools.rdap(body.get("query"), store.net_transport))

    @app.get("/api/net/me")
    async def net_me(request: Request):
        """Мой внешний IP — с какого адреса этот телефон/компьютер выходит в интернет."""
        who = net_user(request)
        limiter.hit(f"net:{who}", 30, 60)
        ip = client_ip(request)
        out = {"ip": ip, "version": 6 if ":" in ip else 4, "ptr": None, "whois": None}
        try:
            public = nettools.is_public(ip)
        except ValueError:
            public = False
        if public:
            out["ptr"] = await nettools.reverse_dns(ip)
            try:
                out["whois"] = await nettools.rdap(ip, store.net_transport)
            except nettools.NetError:
                pass
        return out

    @app.post("/api/net/wifi-qr")
    async def net_wifi_qr(request: Request):
        _, body = await net_body(request)
        try:
            text = nettools.wifi_qr_text(body.get("ssid"), body.get("password"), body.get("security"), body.get("hidden"))
        except nettools.NetError as exc:
            raise HTTPException(400, exc.args[0])
        return {"svg": make_qr_svg(text)}


    # ---------- v2.4: проверка ссылки и письма

    def vt_allowed() -> bool:
        # Бесплатный ключ VirusTotal: 4 запроса в минуту и 500 в сутки на весь сервер.
        return limiter.allow("vt:min", 4, 60) and limiter.allow("vt:day", 500, DAY)

    @app.post("/api/net/url")
    async def net_url(request: Request):
        who, body = await net_body(request)
        limiter.hit(f"net-url:{who}", 30, 600)
        return await net_call(request, nettools.url_report(
            body.get("url"), settings.net_allow_private, store.net_transport,
            settings.vt_api_key or None, store.vt_transport, vt_allowed))

    @app.post("/api/net/url/vt-submit")
    async def net_url_vt_submit(request: Request):
        """Отправить ссылку на проверку в VirusTotal (она станет видна в VirusTotal)."""
        _, body = await net_body(request)
        if not settings.vt_api_key:
            raise HTTPException(400, "VirusTotal не подключён на сервере")
        try:
            url = nettools.clean_url(body.get("url"))
        except nettools.NetError as exc:
            raise HTTPException(400, exc.args[0])
        if not vt_allowed():
            raise HTTPException(429, "VirusTotal: можно 4 проверки в минуту — попробуй через минуту")
        if not await nettools.vt_submit_url(url, settings.vt_api_key, store.vt_transport):
            raise HTTPException(502, "VirusTotal не ответил")
        return {"ok": True}

    store.vt_transport = None

    @app.post("/api/net/mail")
    async def net_mail(request: Request):
        """Проверка письма: файл .eml или .msg. Письмо нигде не сохраняется — только разбирается в памяти."""
        who = net_user(request)
        limiter.hit(f"net-mail:{who}", 20, 600)
        form = await read_form(request, settings.mail_max_mb + 1)   # лимит уже при приёме, а не после
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise HTTPException(400, "Выбери файл письма (.eml или .msg)")
        limit = settings.mail_max_mb * MB
        raw = await upload.read(limit + 1)
        await upload.close()
        if len(raw) > limit:
            raise HTTPException(413, T("Письмо больше {mb} МБ", mb=settings.mail_max_mb))
        lang = lang_of(request)
        try:
            mail = await run_in_threadpool(mailcheck.parse_mail, raw, upload.filename or "")
        except mailcheck.MailError as exc:
            raise HTTPException(400, exc.args[0])
        except Exception:  # noqa: BLE001 — повреждённый файл
            raise HTTPException(400, "Не получилось разобрать письмо — файл повреждён")
        atts = mail["attachments"]
        # Антивирус: всё письмо целиком и каждое вложение отдельно (так видно, какое именно заражено).
        av = await nettools.clamd_scan(raw, settings.clamav_host, settings.clamav_port)
        for a in atts:
            a["av"] = (await nettools.clamd_scan(a["data"], settings.clamav_host, settings.clamav_port)
                       if a["data"] and av["status"] != "unavailable" else None)
        # VirusTotal: только «отпечатки» (sha256) — сами файлы не отправляем. Сначала самые подозрительные.
        if settings.vt_api_key:
            rank = {"bad": 0, "warn": 1}
            for a in sorted(atts, key=lambda x: min([rank.get(f["status"], 2) for f in x["flags"]] or [3]))[:3]:
                if not a["data"]:
                    continue
                a["vt"] = (await nettools.vt_lookup("files", a["sha256"], settings.vt_api_key, store.vt_transport)
                           if vt_allowed() else {"error": T("VirusTotal: можно 4 проверки в минуту — попробуй через минуту")})
                a["flags"] = a["flags"] + nettools.vt_checks(a["vt"], T("этот файл"))
        for a in atts:
            a.pop("data", None)
            if a.get("av") and a["av"]["status"] == "found":
                a["flags"].insert(0, nettools._check("bad", T("Антивирус: {name}", name=a["av"]["name"])))
        return localize({"subject": mail["subject"], "from": mail["from"], "headers": mail["headers"],
                         "links": mail["links"], "attachments": atts, "av": av,
                         "vt": bool(settings.vt_api_key)}, lang)

    # ---------- одноразовая ссылка («прочитать один раз»)
    # Шифрует браузер автора (AES-256-GCM), ключ — в части ссылки после «#», которую браузер на сервер
    # не отправляет. Поэтому даже с базой сервера пароль прочитать нельзя.
    SECRET_TTLS = (3600, DAY, 7 * DAY)
    B64URL = re.compile(r"^[A-Za-z0-9_-]+$")

    def secret_public(row: sqlite3.Row) -> dict:
        return {"id": row["id"], "label": row["label"], "created": row["created"], "expires": row["expires"],
                "opened": row["opened"]}

    @app.post("/api/secrets")
    async def secret_create(request: Request):
        who, body = await net_body(request)
        limiter.hit(f"secret-new:{who}", 30, 600)
        iv, ct, ttl = body.get("iv"), body.get("ct"), body.get("ttl")
        label = body.get("label") if isinstance(body.get("label"), str) else ""
        if not (isinstance(iv, str) and len(iv) == 16 and B64URL.match(iv)
                and isinstance(ct, str) and 24 <= len(ct) <= 40_000 and B64URL.match(ct)) or ttl not in SECRET_TTLS:
            raise HTTPException(400, "Неверный запрос")
        if store.one("SELECT COUNT(*) AS n FROM secrets WHERE owner=? AND opened IS NULL", who)["n"] >= 200:
            raise HTTPException(429, "Слишком много неоткрытых ссылок — удали ненужные")
        sid = secrets.token_urlsafe(12)
        now = time.time()
        store.run("INSERT INTO secrets (id, owner, label, iv, ct, notify, created, expires) VALUES (?,?,?,?,?,?,?,?)",
                  sid, who, label.strip()[:60], iv, ct, 1 if body.get("notify", True) else 0, now, now + ttl)
        return {"id": sid, "url": f"{base_url(request)}/k/{sid}", "expires": now + ttl}

    @app.get("/api/secrets")
    async def secret_list(request: Request):
        who = net_user(request)
        rows = store.q("SELECT * FROM secrets WHERE owner=? AND expires>? ORDER BY created DESC LIMIT 50",
                       who, time.time())
        return {"items": [secret_public(r) for r in rows]}

    @app.delete("/api/secrets/{sid}")
    async def secret_delete(sid: str, request: Request):
        who = net_user(request)
        store.run("DELETE FROM secrets WHERE id=? AND owner=?", sid, who)
        return {"ok": True}

    def live_secret(sid: str) -> sqlite3.Row:
        row = store.one("SELECT * FROM secrets WHERE id=?", sid) if len(sid) <= 32 else None
        if not row or row["opened"] or row["ct"] is None or row["expires"] < time.time():
            raise HTTPException(404, "Ссылку уже открыли или срок её действия закончился")
        return row

    @app.get("/k/{sid}", include_in_schema=False)
    async def secret_page(sid: str):
        # Страница НЕ открывает секрет сама: это делает кнопка (POST). Так превью ссылок в мессенджерах
        # не «съедят» одноразовую ссылку.
        return FileResponse(STATIC_DIR / "secret.html")

    @app.get("/api/secrets/{sid}/status")
    async def secret_status(sid: str, request: Request):
        limiter.hit(f"secret-open:{client_ip(request)}", 60, 600)
        row = live_secret(sid)
        return {"ok": True, "expires": row["expires"]}

    @app.post("/api/secrets/{sid}/open")
    async def secret_open(sid: str, request: Request):
        check_origin(request.headers)   # открыть может кто угодно со ссылкой — но только с нашего сайта
        limiter.hit(f"secret-open:{client_ip(request)}", 60, 600)
        row = live_secret(sid)
        # Атомарно: два одновременных открытия не получат секрет оба.
        if store.run("UPDATE secrets SET iv=NULL, ct=NULL, opened=? WHERE id=? AND opened IS NULL",
                     time.time(), sid) != 1:
            raise HTTPException(404, "Ссылку уже открыли или срок её действия закончился")
        if row["notify"]:
            label = row["label"] or T("без названия")
            store.push(row["owner"], {"title": T("Одноразовую ссылку открыли"),
                                      "body": T("«{label}» — прочитано, ссылка больше не работает", label=label),
                                      "url": "/chat" if row["owner"].startswith("acc:") else "/",
                                      "tag": f"secret-{sid}"})
        return {"iv": row["iv"], "ct": row["ct"]}

    # ------------------------------------------------------------ звонки (v2.1)
    # Звонить можно в чатах с людьми (как в WhatsApp). Себе на свой компьютер не звонят — там чат для файлов.
    # Звук и видео идут напрямую между браузерами (WebRTC). Сервер только «знакомит» их:
    # передаёт предложение (offer) и ответ (answer), будит собеседника push-уведомлением
    # и выдаёт временный ключ к TURN-серверу — тот пересылает звонок, если напрямую не выходит.
    # Сам разговор через приложение не проходит и нигде не сохраняется.

    CALL_SDP_MAX = 64 * 1024
    TURN_TTL = 12 * 3600
    OTHER_SIDE = {"owner": "guest", "guest": "owner"}
    END_REASONS = ("hangup", "decline", "busy", "failed", "cancel")

    def phone_account(cookies) -> sqlite3.Row | None:
        acc = store.account_by_token(cookies.get(PHONE_COOKIE))
        if acc and acc["email"] and settings.google_enabled and not store.email_allowed(acc["email"]):
            return None
        return acc

    def call_chat(request: Request, chat_id) -> tuple[sqlite3.Row, str]:
        """Чат с человеком и сторона того, кто звонит или отвечает: "owner" (создатель чата) или "guest"."""
        role_of(request)
        room = store.one("SELECT * FROM rooms WHERE id=?", chat_id) if isinstance(chat_id, str) else None
        side = room_side(room, request.cookies) if room else None
        if not side:
            raise HTTPException(404, "Чат не найден")
        return room, side

    def call_of(cid: str, request: Request) -> tuple[dict, str]:
        call = store.calls.get(cid)
        if not call:
            raise HTTPException(404, "Звонок уже закончился")
        _, side = call_chat(request, call["chat_id"])
        return call, side

    def call_peer(call: dict, side: str) -> tuple[str | None, str]:
        """Как «side» видит собеседника: имя и адрес чата."""
        room = store.one("SELECT * FROM rooms WHERE id=?", call["chat_id"])
        name = (room["title"] if side == "owner" else room["owner_name"]) if room else None
        return name, f"/room/{call['chat_id']}"

    def call_public(call: dict, side: str) -> dict:
        name, url = call_peer(call, side)
        return {"id": call["id"], "chat_id": call["chat_id"], "video": call["video"],
                "state": call["state"], "incoming": call["callee"] == side, "name": name, "url": url,
                "created": call["created"]}

    async def to_call_side(call: dict, side: str, message: dict) -> None:
        room = store.one("SELECT * FROM rooms WHERE id=?", call["chat_id"])
        if not room:
            return
        await store.to_room(room["id"], message, side=side)
        if side == "owner":  # создатель может быть в списке чатов, а не в самом чате
            await store.send_ws(store.phone_sockets.get(room["account_id"], set()), message)
        elif room["guest_hash"] and (acc := store.linked_account(f"guest:{room['guest_hash']}")):
            await store.send_ws(store.phone_sockets.get(acc, set()), message)  # собеседник со своим аккаунтом

    def push_call(call: dict, missed: bool) -> None:
        name, url = call_peer(call, call["callee"])
        title = (T("📞 Пропущенный звонок") if missed else
                 T("🎥 Входящий видеозвонок") if call["video"] else T("📞 Входящий звонок"))
        payload = {"title": title, "body": name or "PhoneDrop", "url": url, "tag": f"call-{call['id']}",
                   "ring": not missed}
        # Входящий звонок через минуту уже не нужен — пусть не приходит с опозданием.
        ttl = DAY if missed else 60
        room = store.one("SELECT * FROM rooms WHERE id=?", call["chat_id"])
        if room and call["callee"] == "owner":
            push_room_owner(room, payload, ttl)
        elif room and room["guest_hash"]:
            store.push(f"guest:{room['guest_hash']}", payload, ttl)

    def callee_push_count(room: sqlite3.Row, side: str) -> int:
        if side == "owner":
            owners = [f"acc:{room['account_id']}"] + [f"dev:{d['id']}" for d in store.q(
                "SELECT id FROM devices WHERE account_id=? AND mode='remember'", room["account_id"])]
        else:
            return len(store.push_subs_of(f"guest:{room['guest_hash']}")) if room["guest_hash"] else 0
        return sum(store.one("SELECT COUNT(*) AS n FROM push_subs WHERE owner=?", o)["n"] for o in owners)

    def callee_online(room: sqlite3.Row, side: str) -> int:
        n = sum(1 for who in store.room_sockets.get(room["id"], {}).values() if who == side)
        if side == "owner":
            n += len(store.phone_sockets.get(room["account_id"], set()))
        elif room["guest_hash"] and (acc := store.linked_account(f"guest:{room['guest_hash']}")):
            n += len(store.phone_sockets.get(acc, set()))
        return n

    async def end_call(cid: str, reason: str, by: str | None = None) -> None:
        call = store.calls.pop(cid, None)
        if not call:
            return
        message = {"type": "call_end", "id": cid, "reason": reason, "by": by}
        await to_call_side(call, call["caller"], message)
        await to_call_side(call, call["callee"], message)
        if call["state"] == "ringing" and reason in ("missed", "cancel"):
            push_call(call, missed=True)

    async def ring_timeout(cid: str) -> None:
        """Пока не ответили — каждые 5 секунд повторяем уведомление (телефон снова звенит),
        через 45 секунд звонок становится пропущенным."""
        waited = 0.0
        step = settings.call_rering_sec
        while step > 0 and waited + step < settings.call_ring_sec:
            await asyncio.sleep(step)
            waited += step
            call = store.calls.get(cid)
            if not call or call["state"] != "ringing":
                return
            push_call(call, missed=False)
        await asyncio.sleep(max(0.0, settings.call_ring_sec - waited))
        call = store.calls.get(cid)
        if call and call["state"] == "ringing":
            await end_call(cid, "missed")

    async def call_body(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "Неверный запрос")
        return body

    def valid_sdp(sdp) -> str:
        if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp) > CALL_SDP_MAX:
            raise HTTPException(400, "Неверный запрос")
        return sdp

    @app.get("/api/calls/ice")
    async def call_ice(request: Request):
        """Адреса STUN/TURN и временный (12 ч) ключ к нашему TURN-серверу — только своим."""
        role_of(request)
        dev = store.device_by_token(request.cookies.get(PC_COOKIE))
        acc = phone_account(request.cookies)
        who = (f"dev:{dev['id']}" if dev and dev["account_id"] else
               f"acc:{acc['id']}" if acc else f"guest:{g}" if (g := guest_key(request)) else None)
        if not who:
            raise not_linked
        limiter.hit(f"ice:{who}", 60, 600)
        if not settings.turn_secret:
            return {"ice_servers": []}
        host = settings.turn_host or urlsplit(settings.public_url).hostname or "localhost"
        port = settings.turn_port
        # Схема «TURN REST API»: имя = срок годности + метка, пароль = HMAC от имени общим секретом.
        user = f"{int(time.time()) + TURN_TTL}:{hashlib.sha256(who.encode()).hexdigest()[:16]}"
        password = base64.b64encode(hmac.new(settings.turn_secret.encode(), user.encode(), hashlib.sha1).digest()).decode()
        return {"ice_servers": [
            {"urls": [f"stun:{host}:{port}"]},
            {"urls": [f"turn:{host}:{port}?transport=udp", f"turn:{host}:{port}?transport=tcp"],
             "username": user, "credential": password},
        ]}

    @app.post("/api/calls")
    async def call_start(request: Request):
        body = await call_body(request)
        chat_id = body.get("chat_id")
        room, side = call_chat(request, chat_id)
        limiter.hit(f"call:{chat_id}", 20, 600)
        sdp = valid_sdp(body.get("sdp"))
        if not room["guest_hash"]:
            raise HTTPException(409, "Собеседник ещё не вошёл в чат — сначала отправь ему код")
        if any(c["chat_id"] == chat_id for c in store.calls.values()):
            raise HTTPException(409, "В этом чате уже идёт звонок")
        call = {"id": uuid.uuid4().hex, "chat_id": chat_id, "video": bool(body.get("video")),
                "caller": side, "callee": OTHER_SIDE[side], "offer": sdp, "state": "ringing",
                "created": time.time()}
        store.calls[call["id"]] = call
        await to_call_side(call, call["callee"], {"type": "call_ring", "call": call_public(call, call["callee"])})
        push_call(call, missed=False)
        # Для починки «у собеседника не звонит»: сколько у него push-подписок и открытых окон.
        print(f"call ring: video={int(call['video'])} callee={call['callee']} "
              f"push={callee_push_count(room, call['callee'])} online={callee_online(room, call['callee'])}")
        task = asyncio.create_task(ring_timeout(call["id"]))
        store.call_tasks.add(task)
        task.add_done_callback(store.call_tasks.discard)
        return {"call": call_public(call, side)}

    @app.get("/api/calls/pending")
    async def calls_pending(request: Request):
        """Звонки, которые сейчас звонят мне (страница открылась по уведомлению — показать «Ответить»)."""
        role_of(request)
        found = []
        for call in list(store.calls.values()):
            if call["state"] != "ringing":
                continue
            try:
                _, side = call_chat(request, call["chat_id"])
            except HTTPException:
                continue
            if side == call["callee"]:
                found.append(call_public(call, side))
        return {"calls": found}

    @app.get("/api/calls/{cid}")
    async def call_get(cid: str, request: Request):
        call, side = call_of(cid, request)
        data = {"call": call_public(call, side)}
        if side == call["callee"] and call["state"] == "ringing":
            data["sdp"] = call["offer"]
        return data

    @app.post("/api/calls/{cid}/answer")
    async def call_answer(cid: str, request: Request):
        call, side = call_of(cid, request)
        sdp = valid_sdp((await call_body(request)).get("sdp"))
        if side != call["callee"]:
            raise HTTPException(403, "Это действие недоступно")
        if call["state"] != "ringing":
            raise HTTPException(409, "На звонок уже ответили на другом устройстве")
        call.update(state="active", answered=time.time())
        await to_call_side(call, call["caller"], {"type": "call_answer", "id": cid, "sdp": sdp})
        await to_call_side(call, call["callee"], {"type": "call_taken", "id": cid})
        return {"ok": True}

    @app.post("/api/calls/{cid}/end")
    async def call_end(cid: str, request: Request):
        call, side = call_of(cid, request)
        reason = (await call_body(request)).get("reason")
        reason = reason if reason in END_REASONS else "hangup"
        if call["state"] == "ringing" and side == call["caller"]:
            reason = "cancel"
        await end_call(cid, reason, by=side)
        return {"ok": True}

    # Отчёт телефона о звонке — одна строка в журнал сервера, чтобы понять, почему звонок
    # не соединился или нет звука. Только слова из списка и числа: без IP, имён и содержимого.
    REPORT_WORDS = {
        "stage": ("connected", "failed", "ended"),
        "role": ("caller", "callee"),
        "device": ("android", "iphone", "desktop", "other"),
        "turn": ("yes", "no", "error"),
        "state": ("new", "connecting", "connected", "disconnected", "failed", "closed"),
        "ice": ("new", "checking", "connected", "completed", "disconnected", "failed", "closed"),
        "path_local": ("host", "srflx", "prflx", "relay"),
        "path_remote": ("host", "srflx", "prflx", "relay"),
        "proto": ("udp", "tcp"),
        "relay_proto": ("udp", "tcp", "tls"),
        "sound": ("ok", "blocked"),
    }
    REPORT_NUMBERS = ("gather_ms", "secs", "rtt_ms", "audio_in", "audio_out", "local_host", "local_srflx",
                      "local_relay", "remote_host", "remote_srflx", "remote_relay")

    @app.post("/api/calls/report")
    async def call_report(request: Request):
        body = await call_body(request)
        room, _ = call_chat(request, body.get("chat_id"))
        limiter.hit(f"call-report:{room['id']}", 30, 600)
        parts = []
        for key, allowed in REPORT_WORDS.items():
            value = body.get(key)
            parts.append(f"{key}={value if value in allowed else '-'}")
        for key in REPORT_NUMBERS:
            value = body.get(key)
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e12
            parts.append(f"{key}={int(value) if ok else '-'}")
        print("call report: " + " ".join(parts))
        return {"ok": True}

    # ------------------------------------------------------------ WebSocket

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        try:
            check_origin(websocket.headers)
        except HTTPException:
            await websocket.close(code=4403)  # чужой сайт — даже не открываем соединение
            return
        role = websocket.query_params.get("role")
        if role == "room":
            await room_socket(websocket)
            return
        dev = acc = None
        if role == "pc":
            dev = store.device_by_token(websocket.cookies.get(PC_COOKIE))
        elif role == "phone":
            acc = store.account_by_token(websocket.cookies.get(PHONE_COOKIE))
        await websocket.accept()
        if not (dev or acc):
            await websocket.send_json({"type": "closed", "reason": "unauthorized"})
            await websocket.close(code=4401)
            return

        if dev:
            pool, key = store.pc_sockets, dev["id"]
        else:
            pool, key = store.phone_sockets, acc["id"]
        pool[key].add(websocket)

        async def announce():
            if dev:
                current = store.device(dev["id"])
                if current and current["account_id"]:
                    await store.presence(current)
            else:
                for d in store.q("SELECT * FROM devices WHERE account_id=?", acc["id"]):
                    await store.presence(d)

        def touch():
            if dev:
                store.run("UPDATE devices SET last_seen=? WHERE id=?", time.time(), dev["id"])
            else:
                store.run("UPDATE accounts SET last_active=? WHERE id=?", time.time(), acc["id"])

        touch()
        await announce()
        try:
            while True:
                await websocket.receive_text()  # пинги от браузера держат соединение
                touch()
        except WebSocketDisconnect:
            pass
        finally:
            pool.get(key, set()).discard(websocket)
            if not pool.get(key):
                pool.pop(key, None)
            touch()
            await announce()

    return app


app = create_app()
