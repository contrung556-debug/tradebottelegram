from http.server import BaseHTTPRequestHandler
import json
import os
import urllib.request

class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = False
        url = os.getenv("SUPABASE_URL", "").rstrip("/")
        key = os.getenv("SUPABASE_KEY", "")
        if url.startswith("https://") and key:
            try:
                req = urllib.request.Request(url + "/rest/v1/bot_logs?select=id&limit=0", headers={"apikey": key})
                with urllib.request.urlopen(req, timeout=5) as response:
                    ok = response.status == 200
            except Exception:
                pass
        body = json.dumps({"database_connected": ok}).encode()
        self.send_response(200 if ok else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
