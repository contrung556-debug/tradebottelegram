import json
import os
import hmac
from datetime import datetime, timezone
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def telegram_send(message):
    try:
        token = os.environ["TELEGRAM_BOT_TOKEN"]
        chat = os.environ["TELEGRAM_CHAT_ID"]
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
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
