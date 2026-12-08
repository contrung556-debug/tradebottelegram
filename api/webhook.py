import os, json, hmac, hashlib, urllib.request, urllib.parse
from decimal import Decimal
from http.server import BaseHTTPRequestHandler

def secret():
    return hmac.new(os.environ["TELEGRAM_BOT_TOKEN"].encode(), b"vercel-webhook-v1", hashlib.sha256).hexdigest()

def send(chat, message):
    url = "https://api.telegram.org/bot" + os.environ["TELEGRAM_BOT_TOKEN"] + "/sendMessage"
    req = urllib.request.Request(url, data=json.dumps({"chat_id":chat,"text":message,"reply_markup":{"keyboard":[["/account","/balance"],["/pnl","/history"],["/favorites","/settings"],["/help","/status"]],"resize_keyboard":True}}).encode(), headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        r.read()


def db(table, params=None, row=None):
    key = os.environ["SUPABASE_KEY"]
    url = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/" + table + "?" + urllib.parse.urlencode(params or {})
    headers = {"apikey":key,"Authorization":"Bearer "+key,"Content-Type":"application/json","Prefer":"resolution=ignore-duplicates,return=representation"}
    req = urllib.request.Request(url, headers=headers, data=None if row is None else json.dumps(row).encode())
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read() or b"[]")

def account(chat):
    db("users", row={"telegram_chat_id":chat})
    uid = db("users", {"telegram_chat_id":"eq."+str(chat),"select":"id"})[0]["id"]
    db("user_wallets", row={"user_id":uid})
    return uid

def command(chat, text):
    parts = text.split()
    cmd = parts[0].split("@")[0]
    if cmd in ("/start","/help"):
        account(chat)
        return "Bot mô phỏng Vercel\n/account - Tài khoản\n/balance - Số dư ảo\n/pnl - Kết quả mô phỏng\n/history - Lịch sử mô phỏng\n/calc 100 105 1 - Bài toán giả định\n/status - Trạng thái"
    if cmd == "/status":
        return "Vercel Webhook hoạt động. Chế độ mô phỏng."
    if cmd == "/calc":
        try:
            b,s,q = map(Decimal,parts[1:])
            if not all(x.is_finite() and 0 < x <= 10**9 for x in (b,s,q)):
                raise ValueError()
            return "Bài toán giả định, trước phí: "+str((s-b)*q)
        except Exception:
            return "Cú pháp: /calc 100 105 1"
    if cmd in ("/account","/balance","/pnl","/history"):
        uid = account(chat)
        if cmd == "/account":
            return "ID tài khoản: "+str(uid)
        if cmd == "/balance":
            rows = db("user_wallets",{"user_id":"eq."+str(uid),"select":"virtual_balance"})
            return "Số dư ảo: "+str(rows[0]["virtual_balance"])
        rows = db("simulation_sessions",{"user_id":"eq."+str(uid),"select":"id,net_pnl,started_at","order":"id.desc","limit":"10"})
        if not rows:
            return "Chưa có phiên mô phỏng cá nhân."
        return "10 phiên gần nhất:\n"+"\n".join(str(x["id"])+": "+str(x["net_pnl"]) for x in rows)
    if cmd in ("/favorites","/settings"):
        uid = account(chat)
        if cmd == "/favorites":
            rows = db("favorite_symbols",{"user_id":"eq."+str(uid),"select":"symbol","limit":"100"})
            return "Danh sách yêu thích:\n"+"\n".join(x["symbol"] for x in rows) if rows else "Chưa có mục yêu thích."
        db("user_settings",row={"user_id":uid})
        rows = db("user_settings",{"user_id":"eq."+str(uid),"select":"language,notifications"})
        return "Cài đặt cá nhân: "+str(rows[0]["language"])+" | Thông báo: "+str(rows[0]["notifications"])
    return "Dùng /help để xem chức năng mô phỏng."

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
                send(chat["id"], command(chat["id"], msg["text"]))
            self.send_response(200)
            self.end_headers()
        except Exception:
            self.send_error(500)
