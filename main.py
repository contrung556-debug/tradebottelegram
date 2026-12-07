import json
import os
import hmac
import threading
import time
from datetime import datetime, timezone
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def db(table, query="", row=None):
    url = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/" + table + query
    key = os.environ["SUPABASE_KEY"]
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    if row is not None:
        headers["Prefer"] = "resolution=ignore-duplicates,return=representation"
    req = urllib.request.Request(url, headers=headers, data=None if row is None else json.dumps(row).encode())
    with urllib.request.urlopen(req, timeout=8) as response:
        return json.load(response)

def account(chat):
    db("users", "?on_conflict=telegram_chat_id", {"telegram_chat_id": chat})
    uid = db("users", "?telegram_chat_id=eq." + str(chat) + "&select=id")[0]["id"]
    db("user_wallets", "?on_conflict=user_id", {"user_id": uid})
    db("user_settings", "?on_conflict=user_id", {"user_id": uid})
    return uid

def telegram_send(message, chat=None, menu=False):
    try:
        token = os.environ["TELEGRAM_BOT_TOKEN"]
        if chat is None:
            return False
        payload = {"chat_id": chat, "text": message}
        if menu:
            payload["reply_markup"] = {"keyboard": [["👤 Tài khoản", "💰 Số dư ảo"], ["📊 PNL mô phỏng", "🟢 Trạng thái"]], "resize_keyboard": True}
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/sendMessage",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=8) as response:
            return json.load(response).get("ok") is True
    except Exception as exc:
        print("Telegram send failed:", type(exc).__name__, flush=True)
        return False

def telegram_poll():
    offset = 0
    while True:
        try:
            token = os.environ["TELEGRAM_BOT_TOKEN"]
            req = urllib.request.Request(
                "https://api.telegram.org/bot" + token + "/getUpdates",
                data=json.dumps({"offset": offset, "timeout": 25, "allowed_updates": ["message"]}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=35) as response:
                updates = json.load(response).get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                msg = update.get("message", {})
                chat = msg.get("chat", {})
                if chat.get("type") != "private":
                    continue
                chat_id = chat["id"]
                parts = msg.get("text", "").split(maxsplit=1)
                if not parts:
                    continue
                command = {"👤 Tài khoản": "/account", "💰 Số dư ảo": "/balance", "📊 PNL mô phỏng": "/pnl", "🟢 Trạng thái": "/status"}.get(msg.get("text", ""), parts[0])
                if command == "/start":
                    account(chat_id)
                    telegram_send("Chào mừng! Tài khoản mô phỏng riêng đã sẵn sàng.\n/account - Tài khoản\n/balance - Số dư ảo\n/status - Trạng thái\n/pnl - Báo cáo mô phỏng", chat_id, menu=True)
                elif command in ("/account", "/balance", "/status", "/pnl"):
                    rows = db("users", "?telegram_chat_id=eq." + str(chat_id) + "&select=id")
                    if not rows:
                        telegram_send("Nhấn /start để đăng ký.", chat_id)
                        continue
                    uid = rows[0]["id"]
                    if command == "/balance":
                        wallet = db("user_wallets", "?user_id=eq." + str(uid) + "&select=virtual_balance")
                        telegram_send("Số dư ảo: " + str(wallet[0]["virtual_balance"]), chat_id)
                    elif command == "/pnl":
                        sessions = db("simulation_sessions", "?user_id=eq." + str(uid) + "&select=net_pnl&order=id.desc&limit=10")
                        telegram_send("PNL mô phỏng 10 phiên gần nhất: " + str([s["net_pnl"] for s in sessions]) if sessions else "Chưa có phiên mô phỏng cá nhân.", chat_id)
                    elif command == "/account":
                        telegram_send("Mã tài khoản: " + str(uid), chat_id)
                    else:
                        telegram_send("Bot đang hoạt động ở chế độ mô phỏng.", chat_id)
        except Exception as exc:
            print("Telegram polling failed:", type(exc).__name__, flush=True)
            time.sleep(10)

class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path not in ("/api/simulation/run", "/api/telegram/test"):
            self.reply(404, {"ok": False})
            return
        token = os.environ.get("SIMULATION_TOKEN", "")
        if not token or not hmac.compare_digest(self.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()):
            self.reply(401, {"ok": False, "error": "Unauthorized"})
            return
        if self.path == "/api/telegram/test":
            sent = False
            self.reply(200 if sent else 502, {"ok": sent, "telegram_sent": sent})
            return
        try:
            url = os.environ["SUPABASE_URL"].rstrip("/")
            key = os.environ["SUPABASE_KEY"]
            headers = {"apikey": key, "Content-Type": "application/json", "Prefer": "return=minimal"}
            if key.startswith("eyJ"):
                headers["Authorization"] = "Bearer " + key
            def insert(table, row):
                req = urllib.request.Request(url + "/rest/v1/" + table, data=json.dumps(row).encode(), headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=8):
                    pass
            prices = [100 + i * 0.2 + (i % 5) * 0.1 for i in range(50)]
            now = datetime.now(timezone.utc).isoformat()
            history = {"symbol": "DEMO", "price": prices[-1], "ma7": sum(prices[-7:])/7, "ma25": sum(prices[-25:])/25, "source": "synthetic"}
            # Fixed educational accounting example, not a trading strategy.
            session = {"started_at": now, "ended_at": now, "initial_balance": 100, "final_balance": 106, "total_trades": 10, "winning_trades": 6, "losing_trades": 4, "gross_profit": 12, "gross_loss": 5, "fees": 1, "status": "completed"}
            insert("simulation_history", history)
            insert("simulation_sessions", session)
            sent = False
            self.reply(200, {"ok": True, "mode": "offline_simulation", "history": history, "session": session, "net_pnl": 6, "telegram_sent": sent})
        except Exception as exc:
            print("Simulation save failed:", type(exc).__name__, flush=True)
            self.reply(502, {"ok": False, "error": "Save failed; partial write possible"})

    def reply(self, status, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/api/status"):
            data = {"ok": True, "mode": "offline_simulation", "platform": "railway"}
            status = 200
        elif path == "/api/db_status":
            try:
                url = os.environ["SUPABASE_URL"].rstrip("/")
                key = os.environ["SUPABASE_KEY"]
                headers = {"apikey": key}
                if key.startswith("eyJ"):
                    headers["Authorization"] = "Bearer " + key
                req = urllib.request.Request(url + "/rest/v1/bot_logs?select=*&limit=1", headers=headers)
                with urllib.request.urlopen(req, timeout=8) as response:
                    data = {"ok": True, "database_connected": response.status == 200}
                status = 200
            except Exception as exc:
                print("Database check failed:", type(exc).__name__, flush=True)
                data, status = {"ok": False, "database_connected": False}, 502
        elif path == "/api/market":
            prices = [100 + i * 0.2 + (i % 5) * 0.1 for i in range(50)]
            data = {"ok": True, "mode": "offline_simulation", "source": "synthetic", "price": prices[-1], "ma7": sum(prices[-7:])/7, "ma25": sum(prices[-25:])/25}
            status = 200
        else:
            data, status = {"ok": False, "error": "Not found"}, 404
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

if __name__ == "__main__":
    threading.Thread(target=telegram_poll, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
