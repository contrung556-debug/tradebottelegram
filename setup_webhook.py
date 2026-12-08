import os
import hmac
import hashlib
import json
import urllib.request
import getpass

def main():
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or getpass.getpass("Telegram bot token: ")
    secret = hmac.new(token.encode(), b"vercel-webhook-v1", hashlib.sha256).hexdigest()
    payload = {"url":"https://tradebottelegram.vercel.app/api/webhook","secret_token":secret,"allowed_updates":["message"]}
    req = urllib.request.Request("https://api.telegram.org/bot"+token+"/setWebhook",data=json.dumps(payload).encode(),headers={"Content-Type":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.load(resp)
        print("Webhook registered." if result.get("ok") else "Registration failed.")
    except Exception:
        print("Registration failed. Check token and network.")

if __name__ == "__main__":
    main()
