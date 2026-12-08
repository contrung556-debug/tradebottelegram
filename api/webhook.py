import os, json, hmac, hashlib, urllib.request
from http.server import BaseHTTPRequestHandler

def secret():
    return hmac.new(os.environ["TELEGRAM_BOT_TOKEN"].encode(), b"vercel-webhook-v1", hashlib.sha256).hexdigest()

def send(chat, message):
    url = "https://api.telegram.org/bot" + os.environ["TELEGRAM_BOT_TOKEN"] + "/sendMessage"
    req = urllib.request.Request(url, data=json.dumps({"chat_id":chat,"text":message}).encode(), headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        r.read()

class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if not hmac.compare_digest(self.headers.get("X-Telegram-Bot-Api-Secret-Token",""), secret()):
            self.send_error(403)
            return
        try:
            n = int(self.headers.get("Content-Length","0"))
            if not 0 < n <= 1000000:
                self.send_error(400)
                return
            update = json.loads(self.rfile.read(n))
            msg = update.get("message", {})
            chat = msg.get("chat", {})
            if chat.get("type") == "private" and msg.get("text"):
                cmd = msg["text"].split()[0]
                if cmd in ("/start", "/help"):
                    send(chat["id"], "Bot mô phỏng Vercel. /status - kiểm tra hoạt động.")
                elif cmd == "/status":
                    send(chat["id"], "Vercel Webhook hoạt động. Chế độ mô phỏng.")
            self.send_response(200)
            self.end_headers()
        except Exception:
            self.send_error(500)
