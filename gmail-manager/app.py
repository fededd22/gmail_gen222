#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gmail Manager — web panel (Flask) for creating Gmail accounts, reading and sending mail."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import Flask, jsonify, request, send_file, session

from browser_engine import Engine, EngineError, Job, make_candidate

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", BASE / "data"))
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / "app.db"
WEB = BASE / "web"

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
app.permanent_session_lifetime = 60 * 60 * 24 * 14

_db_lock = threading.Lock()
JOBS: Dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def db_init() -> None:
    with _db_lock, _conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                first TEXT DEFAULT '',
                last TEXT DEFAULT '',
                status TEXT DEFAULT 'ready',
                note TEXT DEFAULT '',
                created REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                k TEXT PRIMARY KEY,
                v TEXT
            )
            """
        )
        row = conn.execute("SELECT v FROM settings WHERE k='secret_key'").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO settings (k, v) VALUES ('secret_key', ?)",
                (secrets.token_hex(32),),
            )
        conn.commit()


def setting_get(key: str, default: str = "") -> str:
    with _db_lock, _conn() as conn:
        row = conn.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
        return row["v"] if row and row["v"] is not None else default


def setting_set(key: str, value: str) -> None:
    with _db_lock, _conn() as conn:
        conn.execute(
            "INSERT INTO settings (k, v) VALUES (?, ?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, value),
        )
        conn.commit()


def settings_all() -> Dict[str, str]:
    with _db_lock, _conn() as conn:
        rows = conn.execute("SELECT k, v FROM settings").fetchall()
    return {r["k"]: (r["v"] or "") for r in rows}


def accounts_all() -> List[Dict[str, Any]]:
    with _db_lock, _conn() as conn:
        rows = conn.execute(
            "SELECT id, email, password, first, last, status, note, created "
            "FROM accounts ORDER BY id DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def account_by_id(acc_id: int) -> Optional[Dict[str, Any]]:
    with _db_lock, _conn() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id=?", (acc_id,)).fetchone()
    return dict(row) if row else None


def account_save(email: str, password: str, first: str, last: str, status: str = "ready") -> int:
    with _db_lock, _conn() as conn:
        cur = conn.execute(
            "INSERT INTO accounts (email, password, first, last, status, created) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET password=excluded.password, "
            "first=excluded.first, last=excluded.last, status=excluded.status",
            (email, password, first, last, status, time.time()),
        )
        conn.commit()
        row = conn.execute("SELECT id FROM accounts WHERE email=?", (email,)).fetchone()
    return int(row["id"])


def account_delete(acc_id: int) -> None:
    with _db_lock, _conn() as conn:
        conn.execute("DELETE FROM accounts WHERE id=?", (acc_id,))
        conn.commit()


# --------------------------------------------------------------------------
# engine
# --------------------------------------------------------------------------

engine = Engine(DATA, settings=settings_all)


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------

def panel_password() -> str:
    return os.environ.get("PANEL_PASSWORD") or setting_get("panel_password", "") or "admin123"


def require_login(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("auth"):
            return jsonify({"error": "unauthorized"}), 401
        return fn(*args, **kwargs)

    return wrapper


@app.before_request
def _bootstrap():
    if request.endpoint in (None, "static"):
        return
    setting = setting_get("secret_key", "")
    if setting and app.config.get("SECRET_KEY") != setting:
        app.config["SECRET_KEY"] = setting


@app.route("/")
def index():
    return send_file(WEB / "index.html")


@app.route("/api/health")
def health():
    return jsonify({"ok": True, "service": "gmail-manager"})


@app.route("/api/login", methods=["POST"])
def api_login():
    body = request.get_json(silent=True) or {}
    pwd = str(body.get("password", ""))
    if pwd and secrets.compare_digest(pwd, panel_password()):
        session["auth"] = True
        session.permanent = True
        return jsonify({"ok": True})
    return jsonify({"error": "كلمة المرور غير صحيحة"}), 401


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
def api_me():
    return jsonify({"auth": bool(session.get("auth"))})


# --------------------------------------------------------------------------
# accounts
# --------------------------------------------------------------------------

@app.route("/api/accounts")
@require_login
def api_accounts():
    return jsonify({"accounts": accounts_all()})


@app.route("/api/accounts/<int:acc_id>", methods=["DELETE"])
@require_login
def api_account_delete(acc_id: int):
    account_delete(acc_id)
    return jsonify({"ok": True})


def _acc_or_404(acc_id: int):
    acc = account_by_id(acc_id)
    if not acc:
        return None, (jsonify({"error": "الحساب غير موجود"}), 404)
    return acc, None


@app.route("/api/accounts/<int:acc_id>/inbox", methods=["POST"])
@require_login
def api_inbox(acc_id: int):
    acc, err = _acc_or_404(acc_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    limit = min(int(body.get("limit", 25) or 25), 50)
    try:
        messages = engine.call(engine.inbox(acc, limit), timeout=180)
    except EngineError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"تعذر جلب البريد: {type(e).__name__}"}), 500
    return jsonify({"messages": messages})


@app.route("/api/accounts/<int:acc_id>/message", methods=["POST"])
@require_login
def api_message(acc_id: int):
    acc, err = _acc_or_404(acc_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    try:
        idx = int(body.get("index", 0))
    except Exception:
        return jsonify({"error": "رقم الرسالة غير صحيح"}), 400
    try:
        msg = engine.call(engine.read_message(acc, idx), timeout=180)
    except EngineError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"تعذر فتح الرسالة: {type(e).__name__}"}), 500
    return jsonify(msg)


@app.route("/api/accounts/<int:acc_id>/send", methods=["POST"])
@require_login
def api_send(acc_id: int):
    acc, err = _acc_or_404(acc_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    to = str(body.get("to", "")).strip()
    subject = str(body.get("subject", "")).strip()
    text = str(body.get("body", ""))
    if not to or "@" not in to:
        return jsonify({"error": "اكتب بريد المستلم بشكل صحيح"}), 400
    try:
        res = engine.call(engine.send(acc, to, subject, text), timeout=240)
    except EngineError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"تعذر الإرسال: {type(e).__name__}"}), 500
    if not res.get("ok"):
        return jsonify({"error": "الإرسال لم يتأكد — راجع صورة الشاشة في مجلد screens"}), 400
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# signup jobs
# --------------------------------------------------------------------------

def _job_save_account(job: Job) -> None:
    if job.state != "done":
        return
    res = job.result or {}
    email = res.get("email") or job.cfg.get("email")
    password = res.get("password") or job.cfg.get("password")
    if not email or not password:
        return
    account_save(
        email,
        password,
        res.get("first", job.cfg.get("first", "")),
        res.get("last", job.cfg.get("last", "")),
        "ready",
    )


@app.route("/api/jobs", methods=["POST"])
@require_login
def api_job_create():
    body = request.get_json(silent=True) or {}
    cfg: Dict[str, Any] = {
        "first": str(body.get("first", "")).strip(),
        "last": str(body.get("last", "")).strip(),
        "username": str(body.get("username", "")).strip().lower(),
        "password": str(body.get("password", "")).strip(),
        "phone_mode": str(body.get("phone_mode", "manual") or "manual"),
        "phone": str(body.get("phone", "")).strip(),
        "sms_key": str(body.get("sms_key", "")).strip() or setting_get("sms_key", ""),
        "sms_country": str(body.get("sms_country", "")).strip() or setting_get("sms_country", "usa"),
        "sms_operator": str(body.get("sms_operator", "")).strip() or setting_get("sms_operator", "any"),
    }
    cand = make_candidate(cfg)
    cfg.update(cand)

    job = Job(id=uuid.uuid4().hex[:12], cfg=cfg, state="queued", step="في الانتظار")
    with JOBS_LOCK:
        JOBS[job.id] = job
        # keep the job table small
        if len(JOBS) > 60:
            for key in list(JOBS.keys())[: len(JOBS) - 60]:
                if JOBS[key].done_event.is_set():
                    JOBS.pop(key, None)

    engine.start_signup(job, _job_save_account)
    return jsonify(job.to_dict())


@app.route("/api/jobs/<job_id>")
@require_login
def api_job_get(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "المهمة غير موجودة"}), 404
    return jsonify(job.to_dict())


@app.route("/api/jobs/<job_id>/input", methods=["POST"])
@require_login
def api_job_input(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "المهمة غير موجودة"}), 404
    body = request.get_json(silent=True) or {}
    for key in ("phone", "code"):
        if body.get(key):
            job.input_data[key] = str(body[key]).strip()
    job.input_event.set()
    return jsonify({"ok": True})


@app.route("/api/jobs/<job_id>/shot")
@require_login
def api_job_shot(job_id: str):
    job = JOBS.get(job_id)
    if not job or not job.shot:
        return jsonify({"error": "لا توجد صورة"}), 404
    path = (DATA / "screens" / job.shot).resolve()
    if not str(path).startswith(str((DATA / "screens").resolve())) or not path.exists():
        return jsonify({"error": "لا توجد صورة"}), 404
    return send_file(path, mimetype="image/png")


# --------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------

SETTING_KEYS = ["headless", "sms_key", "sms_country", "sms_operator", "proxy"]


@app.route("/api/settings", methods=["GET"])
@require_login
def api_settings_get():
    s = settings_all()
    out = {k: s.get(k, "") for k in SETTING_KEYS}
    if not out.get("headless"):
        out["headless"] = "1"
    if not out.get("sms_country"):
        out["sms_country"] = "usa"
    if not out.get("sms_operator"):
        out["sms_operator"] = "any"
    return jsonify(out)


@app.route("/api/settings", methods=["POST"])
@require_login
def api_settings_set():
    body = request.get_json(silent=True) or {}
    for key in SETTING_KEYS:
        if key in body:
            val = body[key]
            if isinstance(val, bool):
                val = "1" if val else "0"
            setting_set(key, str(val))
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# boot
# --------------------------------------------------------------------------

def boot() -> None:
    db_init()
    app.config["SECRET_KEY"] = setting_get("secret_key", "") or secrets.token_hex(32)
    if not setting_get("panel_password"):
        env_pwd = os.environ.get("PANEL_PASSWORD")
        if env_pwd:
            setting_set("panel_password", env_pwd)


boot()


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    print(f"[*] Gmail Manager on http://{host}:{port}")
    app.run(host=host, port=port, threaded=True, debug=False)
