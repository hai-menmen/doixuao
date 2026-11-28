# lc79_client.py — Async LC79 Client chạy thuần trên Backend
import json
import base64
import random
import hashlib
import asyncio
import logging
from typing import Optional, Callable, Awaitable

import aiohttp
import websockets

import database as db
from ai_engine import add_global_result, set_global_history, get_global_history, predict_next

logger = logging.getLogger("LC79WebClient")

MIN_AMOUNT = 1_000
MAX_AMOUNT = 99_999_999_999
MAX_X2_LEVEL = 10
BET_TIMEOUT = 8


def md5_hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def format_dices(dices: list) -> str:
    return " - ".join(str(d) for d in dices if 1 <= d <= 6)


async def fetch_lite_sessions(token: str) -> list:
    url = "https://wtxmd52.tele68.com/v1/txmd5/lite-sessions"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=10) as r:
                if r.status != 200:
                    return []
                data = json.loads(await r.text())
                if isinstance(data, list):
                    return data
                if isinstance(data, dict) and "data" in data:
                    return data["data"]
        return []
    except Exception as e:
        logger.error(f"API history error: {e}")
        return []


async def update_global_history_from_api(token: str):
    sessions_data = await fetch_lite_sessions(token)
    if not sessions_data:
        return
    ordered = [
        s.get("resultTruyenThong")
        for s in sorted(sessions_data, key=lambda x: x.get("id", 0))
        if s.get("resultTruyenThong") in ("TAI", "XIU")
    ]
    set_global_history(ordered)
    logger.info(f"API History Synced: {len(ordered)} sessions.")


async def login_api(username: str, password: str) -> dict:
    pw_md5 = md5_hash(password)
    login_url = f"https://apifo88daigia.tele68.com/api?c=3&un={username}&pw={pw_md5}&cp=R&cl=R&pf=web&at="
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://tele68.com/",
        "Origin": "https://tele68.com",
    }

    async with aiohttp.ClientSession() as session:
        try:
            async with session.get(login_url, headers=headers, timeout=10) as resp:
                if resp.status != 200:
                    return {"_error": f"Server trả về HTTP {resp.status}"}
                raw = await resp.text()
        except Exception as e:
            return {"_error": f"Lỗi kết nối: {e}"}

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {"_error": "Phản hồi đăng nhập không hợp lệ."}

        if not data.get("success"):
            return {"_error": data.get("message", "Sai tài khoản hoặc mật khẩu")}

        session_key_b64 = data.get("sessionKey")
        access_token = data.get("accessToken")
        if not session_key_b64 or not access_token:
            return {"_error": "Thiếu sessionKey hoặc accessToken"}

        try:
            session_data = json.loads(base64.b64decode(session_key_b64).decode())
            nickname = session_data.get("nickname")
            if not nickname:
                return {"_error": "Không đọc được nickname"}
        except Exception as e:
            return {"_error": f"Lỗi giải mã sessionKey: {e}"}

        lobby_url = "https://wlb.tele68.com/v1/lobby/auth/login?cp=R&cl=R&pf=web&at="
        lobby_headers = {
            "Content-Type": "application/json",
            "User-Agent": headers["User-Agent"],
            "Accept": "application/json, text/plain, */*",
        }
        try:
            async with session.post(
                lobby_url,
                headers=lobby_headers,
                json={"nickName": nickname, "accessToken": access_token},
                timeout=10,
            ) as resp2:
                lobby = json.loads(await resp2.text())
                token = lobby.get("token")
                if not token:
                    return {"_error": "Lobby không trả về token"}
                return {
                    "token": token,
                    "nickname": nickname,
                    "username": lobby.get("username") or username,
                }
        except Exception as e:
            return {"_error": f"Lỗi đồng bộ Lobby: {e}"}


class AsyncLc79WebClient:
    def __init__(self, key_id: int, token: str, emit: Callable[[int, dict], Awaitable[None]]):
        self.key_id = key_id
        self.token = token
        self.emit = emit
        self.ws: Optional[websockets.WebSocketClientProtocol] = None

        self.balance = 0
        self.nickname = ""
        self.username = ""
        self.vip_level = "0"
        self.session_id = None
        self.betting_open = False
        self.running = False

        # Auto Bet
        self.auto_running = False
        self.auto_bet_type: str = "AUTO"  # AUTO | TAI | XIU
        self.base_amount = 1000
        self.current_amount = 1000
        self.x2_enabled = False
        self.x2_level = 0
        self.x2_max_level = 5
        self._x2_pending = False
        self.last_loss_amount = 0

        self.stop_loss_percent = 0.30
        self.initial_balance = 0

        self.algo_enabled = True
        self.last_pred: dict = predict_next()
        self.last_result_info: Optional[dict] = None
        self.last_bet_placed_type: str = ""
        self.last_bet_placed_amount: int = 0

        self.stat_win = 0
        self.stat_lose = 0
        self.stat_profit = 0
        self.session_placed = False
        self._bet_pending = False
        self._bet_timer: Optional[asyncio.Task] = None
        self._task: Optional[asyncio.Task] = None

    def snapshot(self) -> dict:
        return {
            "connected": self.running,
            "username": self.username,
            "nickname": self.nickname,
            "vip_level": self.vip_level,
            "balance": self.balance,
            "session_id": self.session_id,
            "auto_running": self.auto_running,
            "auto_bet_type": self.auto_bet_type,
            "base_amount": self.base_amount,
            "current_amount": self.current_amount,
            "x2_enabled": self.x2_enabled,
            "x2_level": self.x2_level,
            "x2_max_level": self.x2_max_level,
            "stop_loss_percent": round(self.stop_loss_percent * 100, 1),
            "algo_enabled": self.algo_enabled,
            "stat_win": self.stat_win,
            "stat_lose": self.stat_lose,
            "stat_profit": self.stat_profit,
            "last_pred": self.last_pred,
            "last_result": self.last_result_info,
            "recent_history": get_global_history()[-20:],
        }

    async def push_state(self, event_type: str = "state", extra: Optional[dict] = None):
        payload = {"type": event_type, "state": self.snapshot()}
        if extra:
            payload.update(extra)
        await self.emit(self.key_id, payload)

    async def connect(self):
        self.running = True
        ws_url = "wss://wtxmd52.tele68.com/txmd5/?EIO=4&transport=websocket"
        try:
            async with websockets.connect(ws_url, ping_interval=20, ping_timeout=20) as ws:
                self.ws = ws
                await ws.send(f'40/txmd5,{{"token":"{self.token}"}}')
                await asyncio.sleep(0.3)
                await ws.send('42/txmd5,["get-current-my-info",null]')
                await ws.send('42/txmd5,["join-room",null]')
                await ws.send('42/txmd5,["get-current-session",null]')
                await self.push_state("toast", {"level": "success", "message": "Đã kết nối máy chủ LC79!"})

                async for message in ws:
                    if not self.running:
                        break
                    try:
                        await self._handle_raw_message(message)
                    except Exception as e:
                        logger.warning(f"[Key {self.key_id}] msg error: {e}")
        except Exception as e:
            logger.error(f"[Key {self.key_id}] WS error: {e}")
            await self.push_state("toast", {"level": "error", "message": "Mất kết nối WebSocket máy chủ game."})
        finally:
            self.running = False
            self.auto_running = False
            if self._bet_timer:
                self._bet_timer.cancel()
            await self.push_state("state")

    async def _handle_raw_message(self, message: str):
        if message == "2":
            if self.ws:
                await self.ws.send("3")
            return
        if message.startswith("2") and not message.startswith("42"):
            if self.ws:
                await self.ws.send("3" + message[1:])
            return
        if not message.startswith("42") or "[" not in message:
            return
        try:
            arr = json.loads(message[message.index("["):])
        except json.JSONDecodeError:
            return
        if isinstance(arr, list) and len(arr) >= 2:
            event = arr[0]
            payload = arr[1] if isinstance(arr[1], dict) else {}
            await self._process_event(event, payload)

    async def _process_event(self, event: str, data: dict):
        if event in ("tick-update", "summary-winner", "ping", "pong", "heartbeat"):
            return
        if event == "your-info":
            self.balance = int(data.get("balance", self.balance))
            self.nickname = data.get("nickname", self.nickname)
            self.vip_level = str(data.get("vipLevel") or data.get("vip") or "0")
            if self.initial_balance == 0:
                self.initial_balance = self.balance
            db.save_profile(self.key_id, last_balance=self.balance, nickname=self.nickname)
            await self.push_state("balance")

        elif event in ("session-info", "new-session", "open-bet", "bet-open", "start-session"):
            await self._on_new_session(data)

        elif event in ("session-result", "result", "game-result", "bet-result", "end-session"):
            await self._on_result(data)

        elif event == "won-session":
            await self._on_won_session(data)

        elif event == "bet":
            if data.get("type") and data.get("amount") is not None:
                if self._bet_timer:
                    self._bet_timer.cancel()
                    self._bet_timer = None
                self._bet_pending = False
                self.session_placed = True
                if "postBalance" in data:
                    self.balance = int(data["postBalance"])
                await self.push_state("toast", {
                    "level": "gold",
                    "message": f"Đã khớp lệnh {data.get('type')} — {int(data.get('amount')):,.0f}đ",
                })
            else:
                self.session_placed = False
                self._bet_pending = False
                if self.auto_running:
                    self.auto_running = False
                    await self.push_state("toast", {"level": "error", "message": "Nhà cái từ chối lệnh, đã dừng Auto."})

        elif event in ("bet-error", "error"):
            self.session_placed = False
            self._bet_pending = False
            if self.auto_running:
                self.auto_running = False
                await self.push_state("toast", {"level": "error", "message": "Lỗi khớp lệnh, đã tắt Auto-Bet."})

    async def _on_new_session(self, data: dict):
        self.session_id = data.get("id")
        self.betting_open = True
        self.session_placed = False
        self._bet_pending = False

        if self.algo_enabled:
            self.last_pred = predict_next()
        else:
            self.last_pred = {"pred": random.choice(["TAI", "XIU"]), "conf": 50, "regime": "OFF", "n_active": 0, "consensus": 0.5, "signals": []}

        await self.push_state("new_session")

        if self.auto_running and self.base_amount > 0 and not self.session_placed:
            if (self.initial_balance > 0
                    and self.stat_profit < 0
                    and abs(self.stat_profit) > self.initial_balance * self.stop_loss_percent):
                self.auto_running = False
                await self.push_state("toast", {
                    "level": "error",
                    "message": f"Dừng Auto-Bet: Chạm ngưỡng Stop-Loss {self.stop_loss_percent * 100:.0f}%.",
                })
                return

            if self.x2_enabled and self._x2_pending:
                loss = self.last_loss_amount or self.current_amount
                new_amount = loss * 2
                if self.x2_level >= self.x2_max_level:
                    self.auto_running = False
                    await self.push_state("toast", {
                        "level": "error",
                        "message": f"Dừng Auto: Đạt tối đa gấp thếp X2 (Lv.{self.x2_max_level}).",
                    })
                    return
                if new_amount > self.balance:
                    self.current_amount = self.base_amount
                    self.x2_level = 0
                    self._x2_pending = False
                else:
                    self.x2_level += 1
                    self.current_amount = new_amount
                    self._x2_pending = False
            else:
                self.current_amount = self.base_amount

            bet_side = self.auto_bet_type if self.auto_bet_type in ("TAI", "XIU") else self.last_pred["pred"]
            await self._place_bet(bet_side)

    async def _on_result(self, data: dict):
        dices = data.get("dices", [])
        result = data.get("resultTruyenThong", "")
        if result in ("TAI", "XIU"):
            add_global_result(result)
        self.last_result_info = {
            "session_id": self.session_id,
            "dices": format_dices(dices),
            "total": sum(dices) if dices else 0,
            "result": result,
        }
        await self.push_state("result")

    async def _on_won_session(self, data: dict):
        prize = int(data.get("prize", 0))
        self.balance = int(data.get("balance", self.balance))
        won = prize > 0

        if won:
            self.stat_win += 1
            self.stat_profit += prize
            delta = prize
            if self.x2_enabled:
                self._x2_pending = False
                self.x2_level = 0
                self.current_amount = self.base_amount
                self.last_loss_amount = 0
            toast = {"level": "success", "message": f"THẮNG +{prize:,.0f}đ | Số dư: {self.balance:,.0f}đ"}
        else:
            self.stat_lose += 1
            loss_amount = abs(prize) if prize != 0 else self.current_amount
            self.stat_profit -= loss_amount
            delta = -loss_amount
            if self.x2_enabled and self.auto_running:
                self.last_loss_amount = loss_amount
                self._x2_pending = True
            else:
                self.current_amount = self.base_amount
                self.x2_level = 0
            toast = {"level": "error", "message": f"THUA -{loss_amount:,.0f}đ | Số dư: {self.balance:,.0f}đ"}

        if self.last_bet_placed_type:
            db.add_bet_history(
                key_id=self.key_id,
                session_id=str(self.session_id or ""),
                bet_type=self.last_bet_placed_type,
                amount=self.last_bet_placed_amount or self.current_amount,
                result_type=(self.last_result_info or {}).get("result", ""),
                dices=(self.last_result_info or {}).get("dices", ""),
                prize=delta,
                balance_after=self.balance,
            )
            self.last_bet_placed_type = ""
            self.last_bet_placed_amount = 0

        db.save_profile(self.key_id, last_balance=self.balance)
        self.session_placed = False
        await self.push_state("won_session", {"toast": toast, "delta": delta})

    async def _place_bet(self, bet_type: str):
        if self.session_placed or not self.betting_open or self._bet_pending:
            return
        if bet_type not in ("TAI", "XIU"):
            return
        amount = int(self.current_amount)
        if amount < MIN_AMOUNT or amount > self.balance:
            self.auto_running = False
            await self.push_state("toast", {"level": "error", "message": f"Số dư không đủ ({self.balance:,.0f}đ)."})
            return
        if not self.ws or not self.running:
            self.auto_running = False
            return

        payload = {"type": bet_type, "amount": amount, "referenceId": int(self.session_id)}
        try:
            await self.ws.send(f'42/txmd5,["bet",{json.dumps(payload)}]')
            self.last_bet_placed_type = bet_type
            self.last_bet_placed_amount = amount
        except Exception:
            self.auto_running = False
            return

        self._bet_pending = True
        if self._bet_timer:
            self._bet_timer.cancel()
        self._bet_timer = asyncio.create_task(self._bet_timeout())

    async def _bet_timeout(self):
        try:
            await asyncio.sleep(BET_TIMEOUT)
        except asyncio.CancelledError:
            return
        self._bet_pending = False
        self.session_placed = True
        if self.ws and self.running:
            try:
                await self.ws.send('42/txmd5,["get-current-my-info",null]')
            except Exception:
                pass

    def start(self):
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self.connect())

    async def stop(self):
        self.running = False
        self.auto_running = False
        self._bet_pending = False
        if self._bet_timer:
            self._bet_timer.cancel()
        if self.ws:
            try:
                await asyncio.wait_for(self.ws.close(), timeout=3)
            except Exception:
                pass
            self.ws = None
