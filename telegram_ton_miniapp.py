#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Backend: API Flask + SQLite. Sirve el front en index.html (mismo directorio).
Requiere: pip install flask
Variables de entorno:
  BOT_TOKEN      — token del bot (@BotFather)
  BOT_USERNAME   — usuario del bot sin @ (para enlaces de afiliado)
  PUBLIC_URL     — URL HTTPS pública donde corre esta app (ej. https://tu-dominio.com)
Opcional:
  PORT              — puerto (default 5000)
  BONUS_HOURLY_TON  — TON del reclamo cada hora (default 0.01)
  BONUS_TON         — alias legado de BONUS_HOURLY_TON si no defines BONUS_HOURLY_TON
  BONUS_REFERRAL_TON — TON que gana el invitador cuando un referido se registra (default 0)
  Tareas / anuncios / juegos (recompensas en TON, ajustables):
  REWARD_AD_TON, AD_COOLDOWN_SEC, AD_MAX_PER_DAY
  REWARD_COINFLIP_TON, COINFLIP_COOLDOWN_SEC
  REWARD_GUESS_TON, GUESS_COOLDOWN_SEC
  REWARD_DICE_TON, DICE_MIN_WIN (1–6, gana si el dado >= este valor), DICE_COOLDOWN_SEC
  REWARD_TAP_TON, TAP_REQUIRED, TAP_MAX_MS, TAP_COOLDOWN_SEC
  Minería pasiva:
  MINING_RATE_TON_PER_HOUR, MINING_MAX_PENDING_TON, MINING_CLAIM_COOLDOWN_SEC, MIN_MIN_CLAIM_TON
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import string
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote

from flask import Flask, jsonify, request, send_file

# --- Config ---
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "faucetminingbot").lstrip("@")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://127.0.0.1:5000").rstrip("/")
PORT = int(os.environ.get("PORT", "5000"))


def _env_nonempty(key: str) -> bool:
    return bool(os.environ.get(key, "").strip())


def _bonus_hourly_ton() -> float:
    """Prioridad: BONUS_HOURLY_TON > BONUS_TON (legado) > 0.01."""
    if _env_nonempty("BONUS_HOURLY_TON"):
        return float(os.environ["BONUS_HOURLY_TON"])
    if _env_nonempty("BONUS_TON"):
        return float(os.environ["BONUS_TON"])
    return 0.01


def _bonus_referral_ton() -> float:
    if not _env_nonempty("BONUS_REFERRAL_TON"):
        return 0.0
    return float(os.environ["BONUS_REFERRAL_TON"])


BONUS_HOURLY_TON = _bonus_hourly_ton()
BONUS_REFERRAL_TON = _bonus_referral_ton()


def _float_env(key: str, default: float) -> float:
    if _env_nonempty(key):
        return float(os.environ[key])
    return default


def _int_env(key: str, default: int) -> int:
    if _env_nonempty(key):
        return int(os.environ[key])
    return default


REWARD_AD_TON = _float_env("REWARD_AD_TON", 0.005)
AD_COOLDOWN_SEC = _int_env("AD_COOLDOWN_SEC", 3600)
AD_MAX_PER_DAY = _int_env("AD_MAX_PER_DAY", 12)

REWARD_COINFLIP_TON = _float_env("REWARD_COINFLIP_TON", 0.002)
COINFLIP_COOLDOWN_SEC = _int_env("COINFLIP_COOLDOWN_SEC", 45)

REWARD_GUESS_TON = _float_env("REWARD_GUESS_TON", 0.008)
GUESS_COOLDOWN_SEC = _int_env("GUESS_COOLDOWN_SEC", 90)

REWARD_DICE_TON = _float_env("REWARD_DICE_TON", 0.004)
DICE_MIN_WIN = max(1, min(6, _int_env("DICE_MIN_WIN", 5)))
DICE_COOLDOWN_SEC = _int_env("DICE_COOLDOWN_SEC", 120)

REWARD_TAP_TON = _float_env("REWARD_TAP_TON", 0.003)
TAP_REQUIRED = max(3, _int_env("TAP_REQUIRED", 12))
TAP_MAX_MS = max(500, _int_env("TAP_MAX_MS", 3500))
TAP_COOLDOWN_SEC = _int_env("TAP_COOLDOWN_SEC", 60)

TASK_AD = "ad"
TASK_COINFLIP = "coinflip"
TASK_GUESS = "guess"
TASK_DICE = "dice"
TASK_TAP = "tap"
TASK_MINING = "mining_claim"

MINING_RATE_TON_PER_HOUR = _float_env("MINING_RATE_TON_PER_HOUR", 0.004)
MINING_MAX_PENDING_TON = _float_env("MINING_MAX_PENDING_TON", 0.12)
MINING_CLAIM_COOLDOWN_SEC = _int_env("MINING_CLAIM_COOLDOWN_SEC", 120)
MIN_MIN_CLAIM_TON = _float_env("MIN_MIN_CLAIM_TON", 0.00005)

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "miniapp.db"
INDEX_HTML = BASE_DIR / "index.html"

app = Flask(__name__)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def validate_telegram_init_data(init_data: str) -> dict | None:
    """Valida initData de Telegram Web App. Devuelve dict parseado o None."""
    if not BOT_TOKEN or not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None
    incoming_hash = parsed.pop("hash", None)
    if not incoming_hash:
        return None
    pairs = []
    for k in sorted(parsed.keys()):
        pairs.append(f"{k}={parsed[k]}")
    data_check_string = "\n".join(pairs)
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calc_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc_hash, incoming_hash):
        return None
    return parsed


def get_user_from_validated(parsed: dict) -> dict | None:
    raw = parsed.get("user")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def random_ref_code() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(8))


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                photo_url TEXT,
                balance_ton REAL NOT NULL DEFAULT 0,
                ref_code TEXT UNIQUE NOT NULL,
                invited_by INTEGER REFERENCES users(telegram_id),
                last_bonus_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL REFERENCES users(telegram_id),
                amount_ton REAL NOT NULL,
                ton_address TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_users_ref ON users(ref_code);
            CREATE TABLE IF NOT EXISTS task_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                task_type TEXT NOT NULL,
                reward_ton REAL NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_task_claims_user_type ON task_claims(telegram_id, task_type);
            """
        )
        try:
            conn.execute("ALTER TABLE users ADD COLUMN mining_checkpoint_at TEXT")
        except sqlite3.OperationalError:
            pass
        conn.execute(
            "UPDATE users SET mining_checkpoint_at = COALESCE(mining_checkpoint_at, created_at)"
        )


def _parse_dt(iso: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _cooldown_state(
    conn: sqlite3.Connection, tid: int, task_type: str, cooldown_sec: int
) -> tuple[bool, int]:
    r = conn.execute(
        """SELECT created_at FROM task_claims
           WHERE telegram_id=? AND task_type=? ORDER BY id DESC LIMIT 1""",
        (tid, task_type),
    ).fetchone()
    if not r:
        return True, 0
    last = _parse_dt(r["created_at"])
    if last is None:
        return True, 0
    elapsed = (utc_now() - last).total_seconds()
    if elapsed >= cooldown_sec:
        return True, 0
    return False, int(cooldown_sec - elapsed)


def _ad_count_today(conn: sqlite3.Connection, tid: int) -> int:
    start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    start_s = start.isoformat()
    r = conn.execute(
        """SELECT COUNT(*) AS c FROM task_claims
           WHERE telegram_id=? AND task_type=? AND created_at >= ?""",
        (tid, TASK_AD, start_s),
    ).fetchone()
    return int(r["c"] if r else 0)


def _record_task(conn: sqlite3.Connection, tid: int, task_type: str, reward_ton: float) -> None:
    conn.execute(
        """INSERT INTO task_claims (telegram_id, task_type, reward_ton, created_at)
           VALUES (?,?,?,?)""",
        (tid, task_type, reward_ton, utc_now().isoformat()),
    )
    if reward_ton > 0:
        conn.execute(
            "UPDATE users SET balance_ton = balance_ton + ? WHERE telegram_id = ?",
            (reward_ton, tid),
        )


def build_tasks_state(conn: sqlite3.Connection, tid: int) -> dict:
    ad_can_cd, ad_next = _cooldown_state(conn, tid, TASK_AD, AD_COOLDOWN_SEC)
    ad_today = _ad_count_today(conn, tid)
    ad_can = ad_can_cd and ad_today < AD_MAX_PER_DAY

    def pack(task: str, cd: int, reward: float) -> dict:
        can, nxt = _cooldown_state(conn, tid, task, cd)
        return {"reward_ton": reward, "can": can, "next_seconds": nxt}

    return {
        "ad": {
            "reward_ton": REWARD_AD_TON,
            "can": ad_can,
            "next_seconds": ad_next if not ad_can_cd else 0,
            "watched_today": ad_today,
            "max_per_day": AD_MAX_PER_DAY,
        },
        "coinflip": pack(TASK_COINFLIP, COINFLIP_COOLDOWN_SEC, REWARD_COINFLIP_TON),
        "guess": pack(TASK_GUESS, GUESS_COOLDOWN_SEC, REWARD_GUESS_TON),
        "dice": {
            **pack(TASK_DICE, DICE_COOLDOWN_SEC, REWARD_DICE_TON),
            "min_win": DICE_MIN_WIN,
        },
        "tap": {
            **pack(TASK_TAP, TAP_COOLDOWN_SEC, REWARD_TAP_TON),
            "required_taps": TAP_REQUIRED,
            "max_ms": TAP_MAX_MS,
        },
    }


def compute_mining_pending(row: sqlite3.Row) -> float:
    ck = row["mining_checkpoint_at"] if row["mining_checkpoint_at"] else row["created_at"]
    dt = _parse_dt(str(ck))
    if dt is None:
        return 0.0
    hours = (utc_now() - dt).total_seconds() / 3600.0
    raw = hours * MINING_RATE_TON_PER_HOUR
    return round(min(max(raw, 0.0), MINING_MAX_PENDING_TON), 9)


def build_mining_state(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    tid = int(row["telegram_id"])
    pending = compute_mining_pending(row)
    can_cd, next_s = _cooldown_state(conn, tid, TASK_MINING, MINING_CLAIM_COOLDOWN_SEC)
    can_claim = pending >= MIN_MIN_CLAIM_TON and can_cd
    ck = row["mining_checkpoint_at"] or row["created_at"]
    return {
        "pending_ton": pending,
        "checkpoint_at": str(ck),
        "rate_ton_per_hour": MINING_RATE_TON_PER_HOUR,
        "max_pending_ton": MINING_MAX_PENDING_TON,
        "min_claim_ton": MIN_MIN_CLAIM_TON,
        "can_claim": can_claim,
        "next_claim_seconds": 0 if can_cd else next_s,
    }


def _profile_with_tasks(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    p = row_to_profile(row)
    p["tasks"] = build_tasks_state(conn, tid)
    p["mining"] = build_mining_state(conn, row)
    return p


def _auth_tid() -> int | None:
    if not request.is_json:
        return None
    init_data = request.json.get("initData")
    parsed = validate_telegram_init_data(init_data or "")
    if not parsed:
        return None
    tg_user = get_user_from_validated(parsed)
    if not tg_user:
        return None
    ensure_user(tg_user, None)
    return int(tg_user["id"])


def ensure_user(tg_user: dict, invited_by: int | None) -> sqlite3.Row:
    tid = int(tg_user["id"])
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        username = tg_user.get("username") or ""
        first_name = tg_user.get("first_name") or ""
        last_name = tg_user.get("last_name") or ""
        photo_url = tg_user.get("photo_url") or ""

        if row is None:
            ref_code = random_ref_code()
            while conn.execute("SELECT 1 FROM users WHERE ref_code = ?", (ref_code,)).fetchone():
                ref_code = random_ref_code()
            now = utc_now().isoformat()
            conn.execute(
                """INSERT INTO users
                (telegram_id, username, first_name, last_name, photo_url, balance_ton, ref_code, invited_by, last_bonus_at, created_at, mining_checkpoint_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, NULL, ?, ?)""",
                (tid, username, first_name, last_name, photo_url, ref_code, invited_by, now, now),
            )
            if invited_by is not None and BONUS_REFERRAL_TON > 0:
                inv = conn.execute(
                    "SELECT telegram_id, balance_ton FROM users WHERE telegram_id = ?",
                    (invited_by,),
                ).fetchone()
                if inv is not None:
                    conn.execute(
                        "UPDATE users SET balance_ton = ? WHERE telegram_id = ?",
                        (float(inv["balance_ton"]) + BONUS_REFERRAL_TON, invited_by),
                    )
            row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        else:
            conn.execute(
                """UPDATE users SET username=?, first_name=?, last_name=?, photo_url=? WHERE telegram_id=?""",
                (username, first_name, last_name, photo_url, tid),
            )
            row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        return row


def parse_start_param(parsed: dict) -> int | None:
    """Afiliado: ?startapp=ref_CODIGO (o start_param desde el menú)."""
    sp = parsed.get("start_param") or parsed.get("startattach")
    if not sp or not isinstance(sp, str):
        return None
    code = sp[4:] if sp.startswith("ref_") else sp
    code = code.strip().upper()
    if not code:
        return None
    with db() as conn:
        r = conn.execute(
            "SELECT telegram_id FROM users WHERE ref_code = ?", (code,)
        ).fetchone()
        if r:
            return int(r["telegram_id"])
    return None


def row_to_profile(row: sqlite3.Row) -> dict:
    code = row["ref_code"]
    # startapp pasa el valor en initData.start_param al abrir la Mini App
    ref_link = f"https://t.me/{quote(BOT_USERNAME)}?startapp=ref_{code}"
    last_bonus = row["last_bonus_at"]
    next_bonus_sec = 0
    can_bonus = True
    if last_bonus:
        try:
            last_dt = datetime.fromisoformat(last_bonus.replace("Z", "+00:00"))
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            elapsed = (utc_now() - last_dt).total_seconds()
            if elapsed < 3600:
                can_bonus = False
                next_bonus_sec = int(3600 - elapsed)
        except Exception:
            pass
    return {
        "telegram_id": row["telegram_id"],
        "username": row["username"],
        "first_name": row["first_name"],
        "last_name": row["last_name"] or "",
        "photo_url": row["photo_url"],
        "balance_ton": round(row["balance_ton"], 9),
        "ref_code": code,
        "referral_startapp_param": f"ref_{code}",
        "referral_bot_username": BOT_USERNAME,
        "affiliate_link": ref_link,
        "can_claim_bonus": can_bonus,
        "next_bonus_seconds": next_bonus_sec,
        "bonus_amount_ton": BONUS_HOURLY_TON,
        "referral_reward_ton": BONUS_REFERRAL_TON,
    }


@app.route("/api/me", methods=["POST"])
def api_me():
    init_data = request.json.get("initData") if request.is_json else None
    if not init_data:
        return jsonify({"ok": False, "error": "initData requerido"}), 400
    parsed = validate_telegram_init_data(init_data)
    if not parsed:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    tg_user = get_user_from_validated(parsed)
    if not tg_user:
        return jsonify({"ok": False, "error": "Sin usuario"}), 400
    inviter_id = parse_start_param(parsed)
    if inviter_id is not None and inviter_id == int(tg_user["id"]):
        inviter_id = None
    row = ensure_user(tg_user, inviter_id)
    with db() as conn:
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "profile": profile})


@app.route("/api/bonus", methods=["POST"])
def api_bonus():
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON requerido"}), 400
    init_data = request.json.get("initData")
    parsed = validate_telegram_init_data(init_data or "")
    if not parsed:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    tg_user = get_user_from_validated(parsed)
    if not tg_user:
        return jsonify({"ok": False, "error": "Sin usuario"}), 400
    ensure_user(tg_user, None)
    tid = int(tg_user["id"])
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Usuario no existe"}), 404
        last_bonus = row["last_bonus_at"]
        if last_bonus:
            try:
                last_dt = datetime.fromisoformat(last_bonus.replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                if (utc_now() - last_dt).total_seconds() < 3600:
                    left = 3600 - (utc_now() - last_dt).total_seconds()
                    return jsonify(
                        {
                            "ok": False,
                            "error": "Bonus en cooldown",
                            "next_bonus_seconds": int(left),
                        }
                    ), 429
            except Exception:
                pass
        new_bal = float(row["balance_ton"]) + BONUS_HOURLY_TON
        now = utc_now().isoformat()
        conn.execute(
            "UPDATE users SET balance_ton = ?, last_bonus_at = ? WHERE telegram_id = ?",
            (new_bal, now, tid),
        )
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "profile": profile})


@app.route("/api/task/ad", methods=["POST"])
def api_task_ad():
    tid = _auth_tid()
    if tid is None:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON requerido"}), 400
    try:
        watched_sec = int(request.json.get("watched_sec", 0))
    except (TypeError, ValueError):
        watched_sec = 0
    if watched_sec < 10:
        return jsonify({"ok": False, "error": "Debes ver al menos 10 s (simulación de anuncio)."}), 400
    with db() as conn:
        if _ad_count_today(conn, tid) >= AD_MAX_PER_DAY:
            return jsonify({"ok": False, "error": "Límite diario de anuncios alcanzado."}), 429
        can_cd, next_s = _cooldown_state(conn, tid, TASK_AD, AD_COOLDOWN_SEC)
        if not can_cd:
            return jsonify(
                {"ok": False, "error": "Espera antes del próximo anuncio.", "next_seconds": next_s}
            ), 429
        _record_task(conn, tid, TASK_AD, REWARD_AD_TON)
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "profile": profile})


@app.route("/api/game/coinflip", methods=["POST"])
def api_game_coinflip():
    tid = _auth_tid()
    if tid is None:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON requerido"}), 400
    side = (request.json.get("side") or "").strip().lower()
    if side not in ("cara", "cruz"):
        return jsonify({"ok": False, "error": "Elige cara o cruz."}), 400
    choice = "heads" if side == "cara" else "tails"
    flip = secrets.choice(["heads", "tails"])
    win = flip == choice
    result_es = "cara" if flip == "heads" else "cruz"
    with db() as conn:
        can, next_s = _cooldown_state(conn, tid, TASK_COINFLIP, COINFLIP_COOLDOWN_SEC)
        if not can:
            return jsonify({"ok": False, "error": "En cooldown.", "next_seconds": next_s}), 429
        reward = REWARD_COINFLIP_TON if win else 0.0
        _record_task(conn, tid, TASK_COINFLIP, reward)
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "win": win, "result": result_es, "profile": profile})


@app.route("/api/game/guess", methods=["POST"])
def api_game_guess():
    tid = _auth_tid()
    if tid is None:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON requerido"}), 400
    try:
        n = int(request.json.get("n"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Número inválido."}), 400
    if n < 1 or n > 10:
        return jsonify({"ok": False, "error": "Elige un número del 1 al 10."}), 400
    secret = secrets.randbelow(10) + 1
    win = secret == n
    with db() as conn:
        can, next_s = _cooldown_state(conn, tid, TASK_GUESS, GUESS_COOLDOWN_SEC)
        if not can:
            return jsonify({"ok": False, "error": "En cooldown.", "next_seconds": next_s}), 429
        reward = REWARD_GUESS_TON if win else 0.0
        _record_task(conn, tid, TASK_GUESS, reward)
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "win": win, "secret": secret, "profile": profile})


@app.route("/api/game/dice", methods=["POST"])
def api_game_dice():
    tid = _auth_tid()
    if tid is None:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    roll = secrets.randbelow(6) + 1
    win = roll >= DICE_MIN_WIN
    with db() as conn:
        can, next_s = _cooldown_state(conn, tid, TASK_DICE, DICE_COOLDOWN_SEC)
        if not can:
            return jsonify({"ok": False, "error": "En cooldown.", "next_seconds": next_s}), 429
        reward = REWARD_DICE_TON if win else 0.0
        _record_task(conn, tid, TASK_DICE, reward)
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "win": win, "roll": roll, "profile": profile})


@app.route("/api/game/tap", methods=["POST"])
def api_game_tap():
    tid = _auth_tid()
    if tid is None:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON requerido"}), 400
    try:
        taps = int(request.json.get("taps", 0))
        elapsed_ms = int(request.json.get("elapsed_ms", 999999))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Datos inválidos."}), 400
    if taps < TAP_REQUIRED or elapsed_ms > TAP_MAX_MS:
        return jsonify({"ok": False, "error": "Completa la ráfaga: toques suficientes a tiempo."}), 400
    with db() as conn:
        can, next_s = _cooldown_state(conn, tid, TASK_TAP, TAP_COOLDOWN_SEC)
        if not can:
            return jsonify({"ok": False, "error": "En cooldown.", "next_seconds": next_s}), 429
        _record_task(conn, tid, TASK_TAP, REWARD_TAP_TON)
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "profile": profile})


@app.route("/api/mining/claim", methods=["POST"])
def api_mining_claim():
    tid = _auth_tid()
    if tid is None:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Usuario no existe"}), 404
        pending = compute_mining_pending(row)
        can_cd, next_s = _cooldown_state(conn, tid, TASK_MINING, MINING_CLAIM_COOLDOWN_SEC)
        if pending < MIN_MIN_CLAIM_TON:
            return jsonify({"ok": False, "error": "Acumula más minería antes de cobrar."}), 400
        if not can_cd:
            return jsonify(
                {"ok": False, "error": "Espera antes de cobrar la minería de nuevo.", "next_seconds": next_s}
            ), 429
        now = utc_now().isoformat()
        conn.execute(
            """UPDATE users SET balance_ton = balance_ton + ?, mining_checkpoint_at = ?
               WHERE telegram_id = ?""",
            (pending, now, tid),
        )
        conn.execute(
            """INSERT INTO task_claims (telegram_id, task_type, reward_ton, created_at)
               VALUES (?,?,?,?)""",
            (tid, TASK_MINING, pending, utc_now().isoformat()),
        )
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "claimed_ton": pending, "profile": profile})


@app.route("/api/withdraw", methods=["POST"])
def api_withdraw():
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON requerido"}), 400
    init_data = request.json.get("initData")
    amount = request.json.get("amount_ton")
    address = (request.json.get("ton_address") or "").strip()
    parsed = validate_telegram_init_data(init_data or "")
    if not parsed:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    tg_user = get_user_from_validated(parsed)
    if not tg_user:
        return jsonify({"ok": False, "error": "Sin usuario"}), 400
    ensure_user(tg_user, None)
    tid = int(tg_user["id"])
    try:
        amt = float(amount)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Cantidad inválida"}), 400
    if amt <= 0:
        return jsonify({"ok": False, "error": "La cantidad debe ser mayor que 0"}), 400
    if amt < 0.01:
        return jsonify({"ok": False, "error": "Mínimo 0.01 TON"}), 400
    with db() as conn:
        row = conn.execute("SELECT balance_ton FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        if not row:
            return jsonify({"ok": False, "error": "Usuario no existe"}), 404
        bal = float(row["balance_ton"])
        if amt > bal:
            return jsonify({"ok": False, "error": "Saldo insuficiente"}), 400
        new_bal = bal - amt
        conn.execute("UPDATE users SET balance_ton = ? WHERE telegram_id = ?", (new_bal, tid))
        conn.execute(
            """INSERT INTO withdrawals (telegram_id, amount_ton, ton_address, status, created_at)
               VALUES (?, ?, ?, 'pending', ?)""",
            (tid, amt, address or None, utc_now().isoformat()),
        )
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (tid,)).fetchone()
        profile = _profile_with_tasks(conn, row)
    return jsonify({"ok": True, "message": "Solicitud de retiro registrada", "profile": profile})


@app.route("/api/withdrawals", methods=["POST"])
def api_withdrawals_list():
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON requerido"}), 400
    init_data = request.json.get("initData")
    parsed = validate_telegram_init_data(init_data or "")
    if not parsed:
        return jsonify({"ok": False, "error": "initData inválido"}), 401
    tg_user = get_user_from_validated(parsed)
    if not tg_user:
        return jsonify({"ok": False, "error": "Sin usuario"}), 400
    tid = int(tg_user["id"])
    with db() as conn:
        rows = conn.execute(
            """SELECT id, amount_ton, ton_address, status, created_at FROM withdrawals
               WHERE telegram_id = ? ORDER BY id DESC LIMIT 20""",
            (tid,),
        ).fetchall()
    return jsonify(
        {
            "ok": True,
            "items": [
                {
                    "id": r["id"],
                    "amount_ton": r["amount_ton"],
                    "ton_address": r["ton_address"],
                    "status": r["status"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ],
        }
    )


@app.route("/")
def index():
    if not INDEX_HTML.is_file():
        return (
            jsonify({"ok": False, "error": f"No se encuentra {INDEX_HTML.name} junto al backend."}),
            500,
        )
    return send_file(INDEX_HTML, mimetype="text/html; charset=utf-8")


def main():
    init_db()
    if not BOT_TOKEN:
        print("AVISO: Define BOT_TOKEN en el entorno para validar usuarios en producción.")
    print("Bonus horario:", BONUS_HOURLY_TON, "TON | Bonus por referido:", BONUS_REFERRAL_TON, "TON")
    print("Mini App URL para BotFather / Menu Button:", PUBLIC_URL + "/")
    app.run(host="0.0.0.0", port=PORT, debug=os.environ.get("DEBUG") == "1")


if __name__ == "__main__":
    main()
else:
    # WSGI (p. ej. gunicorn en Railpack/Railway): no llama main(); inicializa BD igualmente.
    init_db()
