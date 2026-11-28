# database.py — SQLite Database Manager (an toàn, tách biệt hoàn toàn khỏi HTML)
import os
import time
import hmac
import secrets
import hashlib
import sqlite3
from typing import Optional, Dict, List, Any

DB_PATH = os.getenv("DB_PATH", "autolc.db")


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def hash_secret(plain: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_secret(plain: str, stored: str) -> bool:
    try:
        salt, hex_hash = stored.split("$", 1)
        check = hash_secret(plain, salt)
        return hmac.compare_digest(check, stored)
    except Exception:
        return False


def init_db(default_admin_key: str):
    with _conn() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS access_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_code TEXT UNIQUE NOT NULL,
            plan_name TEXT NOT NULL,
            duration_hours INTEGER NOT NULL,
            price INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'unused', -- unused | active | revoked
            created_at INTEGER NOT NULL,
            activated_at INTEGER,
            expires_at INTEGER,
            note TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            role TEXT NOT NULL,           -- user | admin
            key_id INTEGER,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_profiles (
            key_id INTEGER PRIMARY KEY,
            game_username TEXT DEFAULT '',
            nickname TEXT DEFAULT '',
            base_amount INTEGER NOT NULL DEFAULT 1000,
            x2_enabled INTEGER NOT NULL DEFAULT 0,
            x2_max_level INTEGER NOT NULL DEFAULT 5,
            stop_loss_percent REAL NOT NULL DEFAULT 0.30,
            algo_enabled INTEGER NOT NULL DEFAULT 1,
            auto_bet_type TEXT DEFAULT 'AUTO',
            last_balance INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS bet_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_id INTEGER NOT NULL,
            session_id TEXT NOT NULL,
            bet_type TEXT NOT NULL,
            amount INTEGER NOT NULL,
            result_type TEXT DEFAULT '',
            dices TEXT DEFAULT '',
            prize INTEGER NOT NULL DEFAULT 0,
            balance_after INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL
        );
        """)

        row = c.execute("SELECT v FROM settings WHERE k='admin_key_hash'").fetchone()
        if not row:
            c.execute(
                "INSERT INTO settings (k, v) VALUES ('admin_key_hash', ?)",
                (hash_secret(default_admin_key),),
            )
        c.commit()


# ── Admin Key ───────────────────────────────────────────────────────────────

def verify_admin_key(raw_key: str) -> bool:
    with _conn() as c:
        row = c.execute("SELECT v FROM settings WHERE k='admin_key_hash'").fetchone()
        if not row:
            return False
        return verify_secret(raw_key, row["v"])


def update_admin_key(new_key: str):
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO settings (k, v) VALUES ('admin_key_hash', ?)",
            (hash_secret(new_key),),
        )
        # Thu hồi toàn bộ phiên admin cũ khi đổi key
        c.execute("DELETE FROM sessions WHERE role='admin'")
        c.commit()


# ── Access Keys ─────────────────────────────────────────────────────────────

def create_access_key(plan_name: str, duration_hours: int, price: int, custom_key: str = "") -> Dict[str, Any]:
    now = int(time.time())
    code = custom_key.strip().upper() if custom_key.strip() else f"LC79-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO access_keys (key_code, plan_name, duration_hours, price, status, created_at)
               VALUES (?, ?, ?, ?, 'unused', ?)""",
            (code, plan_name, duration_hours, price, now),
        )
        key_id = cur.lastrowid
        c.commit()
        row = c.execute("SELECT * FROM access_keys WHERE id=?", (key_id,)).fetchone()
        return dict(row)


def list_access_keys() -> List[Dict[str, Any]]:
    now = int(time.time())
    with _conn() as c:
        rows = c.execute("SELECT * FROM access_keys ORDER BY id DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if d["status"] == "active" and d["expires_at"] and d["expires_at"] < now:
                d["status"] = "expired"
            out.append(d)
        return out


def delete_access_key(key_id: int) -> bool:
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE key_id=?", (key_id,))
        cur = c.execute("DELETE FROM access_keys WHERE id=?", (key_id,))
        c.commit()
        return cur.rowcount > 0


def revoke_access_key(key_id: int) -> bool:
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE key_id=?", (key_id,))
        cur = c.execute("UPDATE access_keys SET status='revoked' WHERE id=?", (key_id,))
        c.commit()
        return cur.rowcount > 0


def activate_or_validate_key(key_code: str) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    now = int(time.time())
    code = key_code.strip().upper()
    with _conn() as c:
        row = c.execute("SELECT * FROM access_keys WHERE key_code=?", (code,)).fetchone()
        if not row:
            return None, "Key không tồn tại hoặc không hợp lệ."
        k = dict(row)
        if k["status"] == "revoked":
            return None, "Key đã bị thu hồi."
        if k["status"] == "unused":
            exp = 0 if k["duration_hours"] <= 0 else now + k["duration_hours"] * 3600
            c.execute(
                "UPDATE access_keys SET status='active', activated_at=?, expires_at=? WHERE id=?",
                (now, exp, k["id"]),
            )
            c.execute(
                "INSERT OR IGNORE INTO user_profiles (key_id, updated_at) VALUES (?, ?)",
                (k["id"], now),
            )
            c.commit()
            k["status"] = "active"
            k["activated_at"] = now
            k["expires_at"] = exp
        elif k["expires_at"] and k["expires_at"] > 0 and k["expires_at"] < now:
            return None, "Key đã hết hạn sử dụng."
        return k, None


def get_key_by_id(key_id: int) -> Optional[Dict[str, Any]]:
    with _conn() as c:
        row = c.execute("SELECT * FROM access_keys WHERE id=?", (key_id,)).fetchone()
        return dict(row) if row else None


def get_total_revenue() -> int:
    with _conn() as c:
        row = c.execute("SELECT COALESCE(SUM(price), 0) AS total FROM access_keys WHERE status!='revoked'").fetchone()
        return int(row["total"])


# ── Sessions ────────────────────────────────────────────────────────────────

def create_session(role: str, key_id: Optional[int] = None, ttl_seconds: int = 86400 * 7) -> str:
    now = int(time.time())
    token = secrets.token_urlsafe(36)
    with _conn() as c:
        c.execute(
            "INSERT INTO sessions (token, role, key_id, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (token, role, key_id, now, now + ttl_seconds),
        )
        c.commit()
    return token


def get_session(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    now = int(time.time())
    with _conn() as c:
        row = c.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
        if not row:
            return None
        s = dict(row)
        if s["expires_at"] < now:
            c.execute("DELETE FROM sessions WHERE token=?", (token,))
            c.commit()
            return None
        if s["role"] == "user" and s["key_id"]:
            k = c.execute("SELECT status, expires_at FROM access_keys WHERE id=?", (s["key_id"],)).fetchone()
            if not k or k["status"] != "active" or (k["expires_at"] and k["expires_at"] > 0 and k["expires_at"] < now):
                c.execute("DELETE FROM sessions WHERE token=?", (token,))
                c.commit()
                return None
        return s


def delete_session(token: str):
    with _conn() as c:
        c.execute("DELETE FROM sessions WHERE token=?", (token,))
        c.commit()


# ── Profiles & Bet History ──────────────────────────────────────────────────

def get_profile(key_id: int) -> Dict[str, Any]:
    now = int(time.time())
    with _conn() as c:
        c.execute("INSERT OR IGNORE INTO user_profiles (key_id, updated_at) VALUES (?, ?)", (key_id, now))
        c.commit()
        row = c.execute("SELECT * FROM user_profiles WHERE key_id=?", (key_id,)).fetchone()
        return dict(row)


def save_profile(key_id: int, **kwargs):
    allowed = {
        "game_username", "nickname", "base_amount", "x2_enabled",
        "x2_max_level", "stop_loss_percent", "algo_enabled",
        "auto_bet_type", "last_balance",
    }
    fields = {k: v for k, v in kwargs.items() if k in allowed}
    if not fields:
        return
    fields["updated_at"] = int(time.time())
    cols = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [key_id]
    with _conn() as c:
        c.execute("INSERT OR IGNORE INTO user_profiles (key_id, updated_at) VALUES (?, ?)", (key_id, int(time.time())))
        c.execute(f"UPDATE user_profiles SET {cols} WHERE key_id=?", vals)
        c.commit()


def add_bet_history(key_id: int, session_id: str, bet_type: str, amount: int,
                    result_type: str, dices: str, prize: int, balance_after: int):
    with _conn() as c:
        c.execute(
            """INSERT INTO bet_history
               (key_id, session_id, bet_type, amount, result_type, dices, prize, balance_after, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (key_id, str(session_id), bet_type, int(amount), result_type, dices, int(prize), int(balance_after), int(time.time())),
        )
        c.commit()


def get_bet_history(key_id: int, limit: int = 40) -> List[Dict[str, Any]]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM bet_history WHERE key_id=? ORDER BY id DESC LIMIT ?",
            (key_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]
