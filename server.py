# server.py — Backend API + Realtime WebSocket (aiohttp)
import os
import time
import json
import logging
from pathlib import Path
from collections import defaultdict
from typing import Dict, Set

from aiohttp import web
from dotenv import load_dotenv

import database as db
from ai_engine import predict_next, get_global_history
from lc79_client import (
    AsyncLc79WebClient,
    login_api,
    update_global_history_from_api,
    MIN_AMOUNT,
    MAX_AMOUNT,
    MAX_X2_LEVEL,
)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("AutoLCServer")

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8080"))
DEFAULT_ADMIN_KEY = os.getenv("ADMIN_LOGIN_KEY", "LC79-ADM-9X7K-2026-VIP")

# Trạng thái runtime trên Server
ACTIVE_CLIENTS: Dict[int, AsyncLc79WebClient] = {}
WS_SUBSCRIBERS: Dict[int, Set[web.WebSocketResponse]] = defaultdict(set)
LOGIN_ATTEMPTS: Dict[str, list] = defaultdict(list)


def check_rate_limit(ip: str, limit: int = 8, window: int = 300) -> bool:
    now = time.time()
    LOGIN_ATTEMPTS[ip] = [t for t in LOGIN_ATTEMPTS[ip] if now - t < window]
    if len(LOGIN_ATTEMPTS[ip]) >= limit:
        return False
    LOGIN_ATTEMPTS[ip].append(now)
    return True


async def emit_to_key(key_id: int, payload: dict):
    dead = []
    for ws in list(WS_SUBSCRIBERS.get(key_id, [])):
        if ws.closed:
            dead.append(ws)
            continue
        try:
            await ws.send_str(json.dumps(payload, ensure_ascii=False))
        except Exception:
            dead.append(ws)
    for ws in dead:
        WS_SUBSCRIBERS[key_id].discard(ws)


def extract_token(req: web.Request) -> str:
    auth = req.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    return req.query.get("token", "").strip()


def require_user(req: web.Request):
    sess = db.get_session(extract_token(req))
    if not sess or sess["role"] != "user" or not sess["key_id"]:
        raise web.HTTPUnauthorized(
            text=json.dumps({"error": "Phiên không hợp lệ hoặc đã hết hạn."}),
            content_type="application/json",
        )
    return sess


def require_admin(req: web.Request):
    sess = db.get_session(extract_token(req))
    if not sess or sess["role"] != "admin":
        raise web.HTTPForbidden(
            text=json.dumps({"error": "Không có quyền Admin."}),
            content_type="application/json",
        )
    return sess


# ── Static Frontend ─────────────────────────────────────────────────────────

async def handle_index(req: web.Request):
    return web.FileResponse(BASE_DIR / "index.html")

# ── Auth Endpoints ──────────────────────────────────────────────────────────

async def api_key_login(req: web.Request):
    ip = req.remote or "unknown"
    if not check_rate_limit(ip, limit=10, window=300):
        return web.json_response({"error": "Thử quá nhiều lần. Đợi 5 phút."}, status=429)

    body = await req.json()
    key_code = str(body.get("key", "")).strip()
    if not key_code:
        return web.json_response({"error": "Vui lòng nhập Key kích hoạt."}, status=400)

    key_info, err = db.activate_or_validate_key(key_code)
    if err or not key_info:
        return web.json_response({"error": err or "Key không hợp lệ."}, status=401)

    token = db.create_session("user", key_id=key_info["id"])
    profile = db.get_profile(key_info["id"])
    return web.json_response({"token": token, "role": "user", "key": key_info, "profile": profile})


async def api_admin_login(req: web.Request):
    ip = req.remote or "unknown"
    if not check_rate_limit(f"adm:{ip}", limit=5, window=300):
        return web.json_response({"error": "Quá số lần thử Admin Key. Đợi 5 phút."}, status=429)

    body = await req.json()
    raw_key = str(body.get("admin_key", "")).strip()
    if not raw_key or not db.verify_admin_key(raw_key):
        return web.json_response({"error": "Sai Key đăng nhập Admin."}, status=401)

    token = db.create_session("admin", key_id=None, ttl_seconds=86400)
    return web.json_response({"token": token, "role": "admin"})


async def api_logout(req: web.Request):
    token = extract_token(req)
    if token:
        db.delete_session(token)
    return web.json_response({"ok": True})


# ── User Game & Auto-Bet Endpoints ──────────────────────────────────────────

async def api_me(req: web.Request):
    sess = require_user(req)
    key_id = sess["key_id"]
    key_info = db.get_key_by_id(key_id)
    profile = db.get_profile(key_id)
    client = ACTIVE_CLIENTS.get(key_id)
    history = db.get_bet_history(key_id, limit=40)
    return web.json_response({
        "key": key_info,
        "profile": profile,
        "state": client.snapshot() if client else {
            "connected": False,
            "username": profile["game_username"],
            "nickname": profile["nickname"],
            "balance": profile["last_balance"],
            "session_id": None,
            "auto_running": False,
            "auto_bet_type": profile["auto_bet_type"],
            "base_amount": profile["base_amount"],
            "current_amount": profile["base_amount"],
            "x2_enabled": bool(profile["x2_enabled"]),
            "x2_level": 0,
            "x2_max_level": profile["x2_max_level"],
            "stop_loss_percent": round(profile["stop_loss_percent"] * 100, 1),
            "algo_enabled": bool(profile["algo_enabled"]),
            "stat_win": 0,
            "stat_lose": 0,
            "stat_profit": 0,
            "last_pred": predict_next(),
            "last_result": None,
            "recent_history": get_global_history()[-20:],
        },
        "bet_history": history,
    })


async def api_game_login(req: web.Request):
    sess = require_user(req)
    key_id = sess["key_id"]
    body = await req.json()
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", "")).strip()
    if not username or not password:
        return web.json_response({"error": "Nhập đủ tài khoản và mật khẩu cổng game."}, status=400)

    old = ACTIVE_CLIENTS.pop(key_id, None)
    if old:
        await old.stop()

    res = await login_api(username, password)
    if res.get("_error"):
        return web.json_response({"error": res["_error"]}, status=400)

    await update_global_history_from_api(res["token"])
    prof = db.get_profile(key_id)

    client = AsyncLc79WebClient(key_id, res["token"], emit_to_key)
    client.username = res["username"]
    client.nickname = res["nickname"]
    client.base_amount = prof["base_amount"]
    client.current_amount = prof["base_amount"]
    client.x2_enabled = bool(prof["x2_enabled"])
    client.x2_max_level = prof["x2_max_level"]
    client.stop_loss_percent = prof["stop_loss_percent"]
    client.algo_enabled = bool(prof["algo_enabled"])
    client.auto_bet_type = prof["auto_bet_type"]

    db.save_profile(key_id, game_username=res["username"], nickname=res["nickname"])
    ACTIVE_CLIENTS[key_id] = client
    client.start()

    return web.json_response({"ok": True, "state": client.snapshot()})


async def api_game_logout(req: web.Request):
    sess = require_user(req)
    old = ACTIVE_CLIENTS.pop(sess["key_id"], None)
    if old:
        await old.stop()
    return web.json_response({"ok": True})


async def api_auto_config(req: web.Request):
    sess = require_user(req)
    key_id = sess["key_id"]
    body = await req.json()

    base_amount = int(body.get("base_amount", 1000))
    if base_amount < MIN_AMOUNT or base_amount > MAX_AMOUNT:
        return web.json_response({"error": f"Tiền cược phải từ {MIN_AMOUNT:,}đ."}, status=400)

    x2_enabled = bool(body.get("x2_enabled", False))
    x2_max_level = max(1, min(MAX_X2_LEVEL, int(body.get("x2_max_level", 5))))
    stop_pct = max(1.0, min(100.0, float(body.get("stop_loss_percent", 30)))) / 100.0
    algo_enabled = bool(body.get("algo_enabled", True))
    auto_bet_type = str(body.get("auto_bet_type", "AUTO")).upper()
    if auto_bet_type not in ("AUTO", "TAI", "XIU"):
        auto_bet_type = "AUTO"

    db.save_profile(
        key_id,
        base_amount=base_amount,
        x2_enabled=int(x2_enabled),
        x2_max_level=x2_max_level,
        stop_loss_percent=stop_pct,
        algo_enabled=int(algo_enabled),
        auto_bet_type=auto_bet_type,
    )

    c = ACTIVE_CLIENTS.get(key_id)
    if c:
        c.base_amount = base_amount
        if not c.auto_running:
            c.current_amount = base_amount
            c.x2_level = 0
            c._x2_pending = False
        c.x2_enabled = x2_enabled
        c.x2_max_level = x2_max_level
        c.stop_loss_percent = stop_pct
        c.algo_enabled = algo_enabled
        c.auto_bet_type = auto_bet_type
        await c.push_state("state")

    return web.json_response({"ok": True, "state": c.snapshot() if c else None})


async def api_auto_toggle(req: web.Request):
    sess = require_user(req)
    c = ACTIVE_CLIENTS.get(sess["key_id"])
    if not c or not c.running:
        return web.json_response({"error": "Chưa liên kết tài khoản cổng game."}, status=400)

    body = await req.json()
    want_run = bool(body.get("running", False))
    if want_run:
        if c.base_amount > c.balance:
            return web.json_response({"error": f"Số dư không đủ ({c.balance:,}đ)."}, status=400)
        c.auto_running = True
        c.x2_level = 0
        c._x2_pending = False
        c.current_amount = c.base_amount
        c.session_placed = False
        c.stat_win = c.stat_lose = c.stat_profit = 0
        c.initial_balance = c.balance
    else:
        c.auto_running = False
        c.x2_level = 0
        c._x2_pending = False
        c.current_amount = c.base_amount

    await c.push_state("state")
    return web.json_response({"ok": True, "state": c.snapshot()})


async def api_ai_predict(req: web.Request):
    require_user(req)
    return web.json_response({"prediction": predict_next(), "recent_history": get_global_history()[-20:]})


# ── Realtime WebSocket cho Frontend ─────────────────────────────────────────

async def ws_handler(req: web.Request):
    sess = db.get_session(extract_token(req))
    if not sess or sess["role"] != "user" or not sess["key_id"]:
        return web.Response(status=401, text="Unauthorized")

    key_id = sess["key_id"]
    ws = web.WebSocketResponse(heartbeat=25)
    await ws.prepare(req)
    WS_SUBSCRIBERS[key_id].add(ws)

    c = ACTIVE_CLIENTS.get(key_id)
    if c:
        await ws.send_str(json.dumps({"type": "state", "state": c.snapshot()}, ensure_ascii=False))

    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT and msg.data == "ping":
                await ws.send_str("pong")
    finally:
        WS_SUBSCRIBERS[key_id].discard(ws)
    return ws


# ── Admin Endpoints ─────────────────────────────────────────────────────────

async def api_admin_overview(req: web.Request):
    require_admin(req)
    keys = db.list_access_keys()
    return web.json_response({
        "revenue": db.get_total_revenue(),
        "total_keys": len(keys),
        "active_clients": sum(1 for c in ACTIVE_CLIENTS.values() if c.running),
        "keys": keys,
    })


async def api_admin_create_key(req: web.Request):
    require_admin(req)
    body = await req.json()
    plan_name = str(body.get("plan_name", "VIP 1 Ngày")).strip()
    duration_hours = int(body.get("duration_hours", 24))
    price = max(0, int(body.get("price", 0)))
    custom_key = str(body.get("custom_key", "")).strip()
    try:
        item = db.create_access_key(plan_name, duration_hours, price, custom_key)
    except Exception:
        return web.json_response({"error": "Key đã tồn tại."}, status=400)
    return web.json_response({"ok": True, "key": item})


async def api_admin_delete_key(req: web.Request):
    require_admin(req)
    key_id = int(req.match_info["id"])
    old = ACTIVE_CLIENTS.pop(key_id, None)
    if old:
        await old.stop()
    db.delete_access_key(key_id)
    return web.json_response({"ok": True})


async def api_admin_revoke_key(req: web.Request):
    require_admin(req)
    key_id = int(req.match_info["id"])
    old = ACTIVE_CLIENTS.pop(key_id, None)
    if old:
        await old.stop()
    db.revoke_access_key(key_id)
    return web.json_response({"ok": True})


async def api_admin_change_key(req: web.Request):
    require_admin(req)
    body = await req.json()
    old_key = str(body.get("old_key", "")).strip()
    new_key = str(body.get("new_key", "")).strip()
    if len(new_key) < 8:
        return web.json_response({"error": "Key Admin mới tối thiểu 8 ký tự."}, status=400)
    if not db.verify_admin_key(old_key):
        return web.json_response({"error": "Key Admin hiện tại không đúng."}, status=400)
    db.update_admin_key(new_key)
    new_token = db.create_session("admin", key_id=None, ttl_seconds=86400)
    return web.json_response({"ok": True, "token": new_token})


# ── App Init ────────────────────────────────────────────────────────────────

async def on_shutdown(app):
    for c in list(ACTIVE_CLIENTS.values()):
        await c.stop()


def create_app() -> web.Application:
    db.init_db(DEFAULT_ADMIN_KEY)
    app = web.Application()
    app.on_shutdown.append(on_shutdown)

    app.router.add_get("/", handle_index)
    app.router.add_get("/ws", ws_handler)

    # Auth
    app.router.add_post("/api/auth/key-login", api_key_login)
    app.router.add_post("/api/auth/admin-login", api_admin_login)
    app.router.add_post("/api/auth/logout", api_logout)

    # User
    app.router.add_get("/api/me", api_me)
    app.router.add_post("/api/game/login", api_game_login)
    app.router.add_post("/api/game/logout", api_game_logout)
    app.router.add_post("/api/auto/config", api_auto_config)
    app.router.add_post("/api/auto/toggle", api_auto_toggle)
    app.router.add_get("/api/ai/predict", api_ai_predict)

    # Admin
    app.router.add_get("/api/admin/overview", api_admin_overview)
    app.router.add_post("/api/admin/keys", api_admin_create_key)
    app.router.add_post("/api/admin/keys/{id}/revoke", api_admin_revoke_key)
    app.router.add_delete("/api/admin/keys/{id}", api_admin_delete_key)
    app.router.add_post("/api/admin/change-key", api_admin_change_key)

    return app


if __name__ == "__main__":
    print("=" * 60)
    print(f"LC79VIP WEB SERVER RUNNING: http://{HOST}:{PORT}")
    print("Database SQLite + AI V10 + Admin Auth đã sẵn sàng.")
    print("=" * 60)
    web.run_app(create_app(), host=HOST, port=PORT)
