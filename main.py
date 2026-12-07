import json
import os
import hmac
import threading
import time
from datetime import datetime, timezone
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def subscriber(row=None):
    url = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/telegram_subscriber"
    key = os.environ["SUPABASE_KEY"]
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    if row is not None:
        headers["Prefer"] = "resolution=merge-duplicates,return=minimal"
        req = urllib.request.Request(url, data=json.dumps(row).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=8):
            return row["chat_id"]
    req = urllib.request.Request(url + "?id=eq.1&select=chat_id", headers=headers)
    with urllib.request.urlopen(req, timeout=8) as response:
        rows = json.load(response)
    return rows[0]["chat_id"] if rows else None

def telegram_send(message, chat=None):
    try:
        token = os.environ["TELEGRAM_BOT_TOKEN"]
        if chat is None:
            chat = subscriber()
        if chat is None:
            return False
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/sendMessage",
            data=json.dumps({"chat_id": chat, "text": message}).encode(),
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
            secret = os.environ["TELEGRAM_PAIR_CODE"]
            if len(secret) < 16:
                raise ValueError("Pair code too short")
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
                if not parts or parts[0] != "/start":
                    continue
                if subscriber() == chat_id:
                    telegram_send("Bot da ket noi. Bao cao chi dung so lieu gia lap.", chat_id)
                elif len(parts) == 2 and hmac.compare_digest(parts[1].encode(), secret.encode()):
                    subscriber({"id": 1, "chat_id": chat_id})
                    telegram_send("Ket noi thanh cong. Bao cao mo phong se gui tai day.", chat_id)
                else:
                    telegram_send("Nhap /start kem ma ket noi rieng.", chat_id)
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
            sent = telegram_send("Railway: Telegram connection test. Offline demo only.")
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
            sent = telegram_send("PHIEN KIEM THU - SO LIEU GIA LAP\nVon ao: 100 -> 106\nLai: 12 | Lo: 5 | Phi: 1\nPNL: +6\nDa luu Supabase.")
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
