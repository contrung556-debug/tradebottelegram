import json
import os
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Handler(BaseHTTPRequestHandler):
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
