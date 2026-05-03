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
            """
        )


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
                (telegram_id, username, first_name, last_name, photo_url, balance_ton, ref_code, invited_by, last_bonus_at, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, NULL, ?)""",
                (tid, username, first_name, last_name, photo_url, ref_code, invited_by, now),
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
    return jsonify({"ok": True, "profile": row_to_profile(row)})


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
    return jsonify({"ok": True, "profile": row_to_profile(row)})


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
    return jsonify({"ok": True, "message": "Solicitud de retiro registrada", "profile": row_to_profile(row)})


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
