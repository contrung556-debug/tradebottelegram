import base64
import hashlib
import hmac
import json
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_DOWN
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error
import urllib.parse
import urllib.request

MEXC_BASE_URL = "https://api.mexc.com"
pending_price_flow = {}


def db(table, query="", row=None, method=None, prefer=None):
    url = os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/" + table + query
    key = os.environ["SUPABASE_KEY"]
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    if prefer:
        headers["Prefer"] = prefer
    elif row is not None:
        headers["Prefer"] = "resolution=merge-duplicates,return=representation"

    req_method = method or ("POST" if row is not None else "GET")
    data = None if row is None else json.dumps(row).encode("utf-8")
    req = urllib.request.Request(url, headers=headers, data=data, method=req_method)
    with urllib.request.urlopen(req, timeout=8) as response:
        raw = response.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else []


def get_user_by_chat(chat_id):
    rows = db("users", f"?telegram_chat_id=eq.{int(chat_id)}&select=id,telegram_chat_id")
    return rows[0] if rows else None


def account(chat):
    db("users", "?on_conflict=telegram_chat_id", {"telegram_chat_id": int(chat)})
    uid = db("users", f"?telegram_chat_id=eq.{int(chat)}&select=id")[0]["id"]
    db("user_settings", "?on_conflict=user_id", {"user_id": uid})
    return uid


def _keystream(secret: str, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(
            secret.encode("utf-8"),
            nonce + counter.to_bytes(4, "big"),
            hashlib.sha256,
        ).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_secret(plain_text: str) -> str:
    master = os.environ.get("MASTER_ENCRYPTION_KEY", "").strip()
    raw = plain_text.encode("utf-8")
    if not master:
        return "plain:" + base64.urlsafe_b64encode(raw).decode("ascii")
    nonce = os.urandom(16)
    stream = _keystream(master, nonce, len(raw))
    cipher = bytes(a ^ b for a, b in zip(raw, stream))
    mac = hmac.new(master.encode("utf-8"), nonce + cipher, hashlib.sha256).digest()
    return "enc:" + base64.urlsafe_b64encode(nonce + mac + cipher).decode("ascii")


def decrypt_secret(token_str: str) -> str:
    if not token_str:
        return ""
    if token_str.startswith("plain:"):
        return base64.urlsafe_b64decode(token_str[6:].encode("ascii")).decode("utf-8")
    if token_str.startswith("enc:"):
        master = os.environ.get("MASTER_ENCRYPTION_KEY", "").strip()
        if not master:
            raise RuntimeError("Thiếu MASTER_ENCRYPTION_KEY để giải mã MEXC secret.")
        blob = base64.urlsafe_b64decode(token_str[4:].encode("ascii"))
        nonce, mac, cipher = blob[:16], blob[16:48], blob[48:]
        expected_mac = hmac.new(master.encode("utf-8"), nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected_mac):
            raise RuntimeError("Dữ liệu MEXC secret bị lỗi hoặc sai khóa giải mã.")
        stream = _keystream(master, nonce, len(cipher))
        return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")
    return token_str


def save_user_mexc_keys(uid, api_key: str, secret_key: str):
    row = {
        "user_id": uid,
        "mexc_api_key": encrypt_secret(api_key.strip()),
        "mexc_secret_key": encrypt_secret(secret_key.strip()),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        db("user_mexc_keys", "?on_conflict=user_id", row)
    except Exception:
        db("user_settings", f"?user_id=eq.{uid}", {
            "mexc_api_key": row["mexc_api_key"],
            "mexc_secret_key": row["mexc_secret_key"],
        }, method="PATCH")


def get_user_mexc_keys(uid):
    try:
        rows = db("user_mexc_keys", f"?user_id=eq.{uid}&select=mexc_api_key,mexc_secret_key&limit=1")
        if rows:
            ak = decrypt_secret(rows[0].get("mexc_api_key") or "")
            sk = decrypt_secret(rows[0].get("mexc_secret_key") or "")
            if ak and sk:
                return ak, sk
    except Exception:
        pass

    try:
        rows = db("user_settings", f"?user_id=eq.{uid}&select=mexc_api_key,mexc_secret_key&limit=1")
        if rows:
            ak = decrypt_secret(rows[0].get("mexc_api_key") or "")
            sk = decrypt_secret(rows[0].get("mexc_secret_key") or "")
            if ak and sk:
                return ak, sk
    except Exception:
        pass

    raise RuntimeError("Tài khoản chưa gán MEXC API Key. Dùng /setmexc <API_KEY> <SECRET_KEY>.")


def is_user_allowed_to_trade(chat_id: int, uid) -> tuple[bool, str]:
    allowed_chats_raw = os.environ.get("ALLOWED_TRADE_CHAT_IDS", "").strip()
    if allowed_chats_raw:
        allowed_set = {x.strip() for x in allowed_chats_raw.split(",") if x.strip()}
        if str(chat_id) not in allowed_set:
            return False, "Tài khoản chưa được cấp quyền thực hiện lệnh giao dịch."

    try:
        rows = db("user_settings", f"?user_id=eq.{uid}&select=*&limit=1")
        if rows and "can_trade" in rows[0] and rows[0]["can_trade"] is False:
            return False, "Quyền giao dịch của tài khoản này đang bị khóa."
    except Exception:
        pass

    return True, ""


def mexc_signed_request_for_user(uid, method, path, params=None, timeout=10):
    api_key, secret_key = get_user_mexc_keys(uid)
    query_params = dict(params or {})
    query_params["recvWindow"] = query_params.get("recvWindow", 5000)
    query_params["timestamp"] = int(time.time() * 1000)

    query_string = urllib.parse.urlencode(query_params)
    signature = hmac.new(
        secret_key.encode("utf-8"),
        query_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    signed_qs = query_string + "&signature=" + signature
    url = MEXC_BASE_URL + path
    data = None
    if method.upper() == "GET":
        url = url + "?" + signed_qs
    else:
        data = signed_qs.encode("utf-8")

    headers = {
        "X-MEXC-APIKEY": api_key,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read(4096).decode("utf-8", errors="replace")
        raise RuntimeError(f"MEXC HTTP {exc.code}: {err_body}") from exc


def mexc_get_account_for_user(uid):
    return mexc_signed_request_for_user(uid, "GET", "/api/v3/account")


def mexc_format_qty(symbol, raw_qty):
    with urllib.request.urlopen(
        f"{MEXC_BASE_URL}/api/v3/exchangeInfo?symbol={urllib.parse.quote(symbol.upper())}",
        timeout=8,
    ) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    symbols = info.get("symbols") or []
    step = Decimal("0.000001")
    if symbols:
        s_info = symbols[0]
        if s_info.get("baseSizePrecision"):
            step = Decimal(str(s_info["baseSizePrecision"]))
        for f in s_info.get("filters") or []:
            if f.get("filterType") == "LOT_SIZE" and f.get("stepSize"):
                step = Decimal(str(f["stepSize"]))
    qty_dec = Decimal(str(raw_qty))
    if step > 0:
        qty_dec = (qty_dec / step).to_integral_value(rounding=ROUND_DOWN) * step
    return format(qty_dec.normalize(), "f") if qty_dec > 0 else "0"


def mexc_place_order_for_user(chat_id, uid, symbol, side, order_type="MARKET", quantity=None, quote_order_qty=None, price=None):
    allowed, reason = is_user_allowed_to_trade(chat_id, uid)
    if not allowed:
        return {"blocked": True, "reason": reason}

    enabled = os.environ.get("MEXC_TRADE_ENABLED", "false").strip().lower() in ("1", "true", "yes")
    if not enabled:
        return {"blocked": True, "reason": "MEXC_TRADE_ENABLED đang tắt trên hệ thống."}

    params = {
        "symbol": symbol.upper(),
        "side": side.upper(),
        "type": order_type.upper(),
    }
    if quantity is not None:
        params["quantity"] = str(quantity)
    if quote_order_qty is not None:
        params["quoteOrderQty"] = str(quote_order_qty)
    if order_type.upper() == "LIMIT":
        if price is None:
            raise ValueError("Lệnh LIMIT cần truyền price.")
        params["price"] = str(price)
        params["timeInForce"] = "GTC"

    return mexc_signed_request_for_user(uid, "POST", "/api/v3/order", params=params)


# ================= QUẢN LÝ BẢNG trade_price_settings =================
def list_trade_price_settings(uid):
    return db(
        "trade_price_settings",
        f"?user_id=eq.{uid}&select=id,symbol,buy_price,sell_price,trade_qty,is_active&order=symbol.asc&limit=50",
    )


def upsert_trade_price_setting(uid, symbol: str, buy_price: Decimal, sell_price: Decimal, trade_qty: Decimal):
    sym = symbol.strip().upper().replace("/", "")
    row = {
        "user_id": uid,
        "symbol": sym,
        "buy_price": str(buy_price.normalize()),
        "sell_price": str(sell_price.normalize()),
        "trade_qty": str(trade_qty.normalize()),
        "is_active": True,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    existing = db("trade_price_settings", f"?user_id=eq.{uid}&symbol=eq.{urllib.parse.quote(sym)}&select=id&limit=1")
    if existing:
        db("trade_price_settings", f"?user_id=eq.{uid}&symbol=eq.{urllib.parse.quote(sym)}", row, method="PATCH")
        return "updated", sym
    db("trade_price_settings", "?on_conflict=user_id,symbol", row)
    return "created", sym


def delete_trade_price_setting(uid, symbol: str) -> bool:
    sym = symbol.strip().upper().replace("/", "")
    existing = db("trade_price_settings", f"?user_id=eq.{uid}&symbol=eq.{urllib.parse.quote(sym)}&select=id&limit=1")
    if not existing:
        return False
    db("trade_price_settings", f"?user_id=eq.{uid}&symbol=eq.{urllib.parse.quote(sym)}", method="DELETE")
    return True


def format_trade_price_settings_text(rows):
    if not rows:
        return "Chưa có cấu hình giao dịch nào. Bấm '➕ Thêm / Sửa giá' để tạo."
    lines = []
    for r in rows:
        status_txt = "Bật" if r.get("is_active", True) else "Tắt"
        lines.append(
            f"• {r['symbol']} | Mua: {r['buy_price']} | Bán: {r['sell_price']} | SL: {r['trade_qty']} ({status_txt})"
        )
    return "Cấu hình giao dịch MEXC của bạn:\n" + "\n".join(lines)


def send_trade_price_menu(chat_id, uid, message_id=None):
    rows = list_trade_price_settings(uid)
    text = format_trade_price_settings_text(rows)
    inline = [[{"text": "➕ Thêm / Sửa giá", "callback_data": "pset:add"}]]
    del_row = []
    for r in rows[:10]:
        sym = r["symbol"]
        if len(("pset:del:" + sym).encode()) <= 64:
            del_row.append({"text": "🗑️ " + sym, "callback_data": "pset:del:" + sym})
            if len(del_row) == 2:
                inline.append(del_row)
                del_row = []
    if del_row:
        inline.append(del_row)
    telegram_send(text, chat_id, inline=inline, message_id=message_id)


def telegram_send(message, chat=None, menu=False, inline=None, message_id=None):
    try:
        token = os.environ["TELEGRAM_BOT_TOKEN"]
        if chat is None:
            return False
        payload = {"chat_id": chat, "text": message}
        if menu:
            payload["reply_markup"] = {
                "keyboard": [
                    ["👤 Tài khoản", "💰 Số dư MEXC"],
                    ["🎯 Cài giá", "🟢 Trạng thái"],
                    ["⚙️ Cài đặt", "🔔 Đổi thông báo"],
                    ["📈 Thị trường"],
                ],
                "resize_keyboard": True,
            }
        if inline is not None:
            payload["reply_markup"] = {"inline_keyboard": inline}
        if message_id is not None:
            payload["message_id"] = message_id
        method = "editMessageText" if message_id is not None else "sendMessage"
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/" + method,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as response:
            return json.load(response).get("ok") is True
    except Exception as exc:
        print("Telegram send failed:", type(exc).__name__, flush=True)
        return False


def market_catalog(chat_id, argument, message_id=None):
    parts = argument.split()
    page = int(parts[-1]) if parts and parts[-1].isdigit() else 1
    page = max(1, page)
    term = " ".join(parts[:-1] if parts and parts[-1].isdigit() else parts).upper()
    try:
        with urllib.request.urlopen("https://api.mexc.com/api/v3/exchangeInfo", timeout=10) as response:
            data = json.load(response)
        pairs = sorted(
            s["baseAsset"] + "/" + s["quoteAsset"]
            for s in data["symbols"]
            if str(s["status"]) in ("1", "TRADING", "ENABLED")
            and s.get("isSpotTradingAllowed")
            and term in (s["baseAsset"] + "/" + s["quoteAsset"])
        )
        pages = max(1, (len(pairs) + 9) // 10)
        page = min(page, pages)
        lines = pairs[(page - 1) * 10 : page * 10]
        buttons = [[{"text": p, "callback_data": "price:" + p.replace("/", "")} for p in lines[i : i + 2]] for i in range(0, len(lines), 2)]
        nav = []
        for label, target in (("⬅️ Trước", page - 1), ("Tiếp ➡️", page + 1)):
            value = "market:" + term + " " + str(target)
            if 1 <= target <= pages and len(value.encode()) <= 64:
                nav.append({"text": label, "callback_data": value})
        if nav:
            buttons.append(nav)
        buttons.append([{"text": "🔍 Tìm Token", "callback_data": "search:token"}, {"text": "⭐ Yêu thích", "callback_data": "fav:list"}])
        telegram_send(
            f"Thị trường MEXC Spot — trang {page}/{pages}\n"
            + ("Chọn cặp để xem giá." if lines else "Không tìm thấy.")
            + "\nTìm kiếm: /market BTC",
            chat_id,
            inline=buttons,
            message_id=message_id,
        )
    except urllib.error.HTTPError as exc:
        telegram_send("Không truy cập được danh mục MEXC (HTTP " + str(exc.code) + ").", chat_id)
    except Exception:
        telegram_send("Không tải được danh mục thị trường.", chat_id)


def telegram_poll():
    offset = 0
    pending_search = set()
    while True:
        try:
            token = os.environ["TELEGRAM_BOT_TOKEN"]
            req = urllib.request.Request(
                "https://api.telegram.org/bot" + token + "/getUpdates",
                data=json.dumps({"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=35) as response:
                updates = json.load(response).get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                callback = update.get("callback_query")
                if callback:
                    msg = callback.get("message", {})
                    chat = msg.get("chat", {})
                    if chat.get("type") != "private" or callback.get("from", {}).get("id") != chat.get("id"):
                        continue
                    req = urllib.request.Request(
                        "https://api.telegram.org/bot" + token + "/answerCallbackQuery",
                        data=json.dumps({"callback_query_id": callback["id"]}).encode(),
                        headers={"Content-Type": "application/json"},
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5):
                            pass
                    except Exception:
                        pass
                    action = callback.get("data", "")
                    if action.startswith("fav:"):
                        try:
                            uid = account(chat["id"])
                            query = "?user_id=eq." + str(uid)
                            if action == "fav:list":
                                rows = db("favorite_symbols", query + "&select=symbol&order=symbol&limit=100")
                                buttons = [[{"text": x["symbol"], "callback_data": "price:" + x["symbol"]}] for x in rows]
                                telegram_send("⭐ Token yêu thích (tối đa 100 hiển thị)" if rows else "Chưa có Token yêu thích.", chat["id"], inline=buttons)
                            else:
                                op, symbol = action[4:].split(":", 1)
                                if not (symbol.isascii() and symbol.isalnum() and len(symbol) <= 40):
                                    continue
                                if op == "add":
                                    db("favorite_symbols", "?on_conflict=user_id,symbol", {"user_id": uid, "symbol": symbol})
                                    telegram_send("Đã lưu " + symbol, chat["id"])
                                elif op == "remove":
                                    db("favorite_symbols", f"{query}&symbol=eq.{symbol}", method="DELETE")
                                    telegram_send("Đã bỏ lưu " + symbol, chat["id"])
                        except Exception:
                            telegram_send("Không truy cập được danh sách yêu thích. Kiểm tra bảng favorite_symbols.", chat["id"])
                    elif action.startswith("pset:"):
                        uid = account(chat["id"])
                        if action == "pset:add":
                            pending_price_flow[chat["id"]] = {"step": "symbol", "data": {}}
                            telegram_send("Nhập cặp coin cần cài giá (VD: BTCUSDT). Gửi /cancel để hủy.", chat["id"])
                        elif action.startswith("pset:quick:"):
                            sym = action[11:]
                            pending_price_flow[chat["id"]] = {"step": "buy", "data": {"symbol": sym}}
                            telegram_send(f"Đang set giá cho {sym}. Nhập giá mua:", chat["id"])
                        elif action.startswith("pset:del:"):
                            sym = action[9:]
                            deleted = delete_trade_price_setting(uid, sym)
                            telegram_send("Đã xóa cấu hình " + sym if deleted else "Không tìm thấy cấu hình " + sym, chat["id"])
                            send_trade_price_menu(chat["id"], uid)
                    elif action == "search:token":
                        pending_search.add(chat["id"])
                        telegram_send("Nhập tên Token cần tìm (ví dụ BTC, ETH). Gửi /cancel để hủy.", chat["id"])
                    elif action.startswith("market:"):
                        market_catalog(chat["id"], action[7:], msg["message_id"])
                    elif action.startswith("history:"):
                        symbol = action[8:]
                        if symbol.isascii() and symbol.isalnum() and len(symbol) <= 40:
                            try:
                                url = "https://api.mexc.com/api/v3/klines?" + urllib.parse.urlencode({"symbol": symbol, "interval": "1d", "limit": 7})
                                with urllib.request.urlopen(url, timeout=8) as response:
                                    candles = json.load(response)
                                values = [Decimal(str(x[4])) for x in candles]
                                low, high = min(values), max(values)
                                bars = "▁▂▃▄▅▆▇█"
                                chart = "".join(bars[int((v - low) * 7 / (high - low)) if high != low else 3] for v in values)
                                lines = [datetime.fromtimestamp(x[0] / 1000, timezone.utc).strftime("%d/%m") + ": " + str(x[4]) for x in candles]
                                telegram_send("MEXC — " + symbol + " — giá đóng cửa ngày (UTC; ngày hiện tại có thể chưa đóng)\n" + chart + "\n" + "\n".join(lines), chat["id"])
                            except Exception:
                                telegram_send("Không tải được lịch sử giá.", chat["id"])
                    elif action.startswith("price:"):
                        symbol = action[6:]
                        if symbol.isascii() and symbol.isalnum() and len(symbol) <= 40:
                            try:
                                url = "https://api.mexc.com/api/v3/ticker/24hr?" + urllib.parse.urlencode({"symbol": symbol})
                                with urllib.request.urlopen(url, timeout=8) as response:
                                    quote = json.load(response)
                                fields = [
                                    ("Giá", "lastPrice"),
                                    ("Biến động 24h (%)", "priceChangePercent"),
                                    ("Cao nhất", "highPrice"),
                                    ("Thấp nhất", "lowPrice"),
                                    ("Khối lượng", "volume"),
                                ]
                                telegram_send(
                                    "MEXC Spot — " + symbol + "\n" + "\n".join(label + ": " + str(quote.get(key, "N/A")) for label, key in fields),
                                    chat["id"],
                                    inline=[
                                        [{"text": "⭐ Lưu", "callback_data": "fav:add:" + symbol}, {"text": "Bỏ lưu", "callback_data": "fav:remove:" + symbol}],
                                        [{"text": "⭐ Yêu thích", "callback_data": "fav:list"}],
                                        [{"text": "🔄 Cập nhật giá", "callback_data": "price:" + symbol}, {"text": "📊 Lịch sử 7 ngày", "callback_data": "history:" + symbol}],
                                        [{"text": "🎯 Set giá " + symbol, "callback_data": "pset:quick:" + symbol}],
                                    ],
                                )
                            except Exception:
                                telegram_send("Không lấy được giá MEXC.", chat["id"])
                    continue

                msg = update.get("message", {})
                chat = msg.get("chat", {})
                if chat.get("type") != "private" or msg.get("from", {}).get("id") != chat.get("id"):
                    continue
                chat_id = chat["id"]
                raw_text = msg.get("text", "")
                parts = raw_text.split(maxsplit=1)
                if not parts:
                    continue

                command = {
                    "👤 Tài khoản": "/account",
                    "💰 Số dư MEXC": "/mexc_bal",
                    "🎯 Cài giá": "/prices",
                    "🟢 Trạng thái": "/status",
                    "⚙️ Cài đặt": "/settings",
                    "🔔 Đổi thông báo": "/notifications",
                    "📈 Thị trường": "/market",
                }.get(raw_text, parts[0])

                if chat_id in pending_price_flow:
                    if command == "/cancel":
                        pending_price_flow.pop(chat_id, None)
                        telegram_send("Đã hủy cài đặt giá.", chat_id)
                        continue
                    if command.startswith("/"):
                        # Bấm nút menu hoặc gửi lệnh khác sẽ thoát luồng cài giá để chạy lệnh mới
                        pending_price_flow.pop(chat_id, None)
                    else:
                        flow = pending_price_flow[chat_id]
                        step = flow["step"]
                        val = raw_text.strip()
                        user_row = get_user_by_chat(chat_id)
                        if not user_row:
                            pending_price_flow.pop(chat_id, None)
                            telegram_send("Nhấn /start để đăng ký.", chat_id)
                            continue
                        uid = user_row["id"]

                        if step == "symbol":
                            sym = val.upper().replace("/", "")
                            if not (sym.isascii() and sym.isalnum() and 3 <= len(sym) <= 25):
                                telegram_send("Cặp không hợp lệ. Nhập lại (VD: BTCUSDT) hoặc /cancel:", chat_id)
                                continue
                            flow["data"]["symbol"] = sym
                            flow["step"] = "buy"
                            telegram_send(f"Cặp {sym}. Nhập giá mua:", chat_id)
                            continue
                        if step == "buy":
                            try:
                                buy_p = Decimal(val)
                                if not (buy_p.is_finite() and buy_p > 0):
                                    raise ValueError()
                            except Exception:
                                telegram_send("Giá mua phải là số dương. Nhập lại hoặc /cancel:", chat_id)
                                continue
                            flow["data"]["buy_price"] = buy_p
                            flow["step"] = "sell"
                            telegram_send("Nhập giá bán:", chat_id)
                            continue
                        if step == "sell":
                            try:
                                sell_p = Decimal(val)
                                if not (sell_p.is_finite() and sell_p > 0):
                                    raise ValueError()
                            except Exception:
                                telegram_send("Giá bán phải là số dương. Nhập lại hoặc /cancel:", chat_id)
                                continue
                            flow["data"]["sell_price"] = sell_p
                            flow["step"] = "qty"
                            telegram_send("Nhập số lượng giao dịch (VD: 0.001):", chat_id)
                            continue
                        if step == "qty":
                            try:
                                qty_d = Decimal(val)
                                if not (qty_d.is_finite() and qty_d > 0):
                                    raise ValueError()
                            except Exception:
                                telegram_send("Số lượng phải là số dương. Nhập lại hoặc /cancel:", chat_id)
                                continue
                            pending_price_flow.pop(chat_id, None)
                            mode_str, norm_sym = upsert_trade_price_setting(
                                uid, flow["data"]["symbol"], flow["data"]["buy_price"], flow["data"]["sell_price"], qty_d
                            )
                            telegram_send(
                                f"{'Đã cập nhật' if mode_str == 'updated' else 'Đã lưu'} {norm_sym}\nMua: {flow['data']['buy_price'].normalize()} | Bán: {flow['data']['sell_price'].normalize()} | SL: {qty_d.normalize()}",
                                chat_id,
                            )
                            send_trade_price_menu(chat_id, uid)
                            continue

                if chat_id in pending_search:
                    pending_search.discard(chat_id)
                    if command == "/cancel":
                        telegram_send("Đã hủy tìm kiếm.", chat_id)
                        continue
                    if not command.startswith("/"):
                        term = raw_text.strip().upper()
                        if 1 <= len(term) <= 24 and term.isascii() and all(ch.isalnum() or ch == "/" for ch in term):
                            market_catalog(chat_id, term)
                            continue
                        if command == parts[0]:
                            telegram_send("Tên Token không hợp lệ. Bấm Tìm Token để thử lại.", chat_id)
                            continue

                if command in ("/market", "📈 Thị trường"):
                    market_catalog(chat_id, parts[1] if command == "/market" and len(parts) > 1 else "")
                elif command == "/start":
                    account(chat_id)
                    telegram_send(
                        "Bot giao dịch MEXC đã sẵn sàng.\n"
                        "/setmexc <API_KEY> <SECRET_KEY> - Gán API MEXC riêng\n"
                        "/mexc_bal - Số dư MEXC cá nhân\n"
                        "/buy <PAIR> <USDT> | /sell <PAIR> <QTY>\n"
                        "/prices - Cài đặt giá mua/bán & số lượng",
                        chat_id,
                        menu=True,
                    )
                    continue

                user_row = get_user_by_chat(chat_id)
                if not user_row:
                    telegram_send("Nhấn /start để đăng ký trước khi sử dụng.", chat_id)
                    continue
                uid = user_row["id"]

                if command == "/setmexc":
                    try:
                        args = parts[1].split()
                        if len(args) != 2:
                            raise ValueError()
                        save_user_mexc_keys(uid, args[0], args[1])
                        telegram_send("Đã lưu MEXC API Key riêng. Hãy xóa tin nhắn chứa key để bảo mật.", chat_id)
                    except Exception as exc:
                        telegram_send(f"Cú pháp: /setmexc <API_KEY> <SECRET_KEY>\nLỗi: {exc}", chat_id)
                elif command == "/mexc_bal":
                    try:
                        acc = mexc_get_account_for_user(uid)
                        nonzero = []
                        for b in acc.get("balances") or []:
                            free_v = Decimal(str(b.get("free", "0")))
                            lock_v = Decimal(str(b.get("locked", "0")))
                            if free_v > 0 or lock_v > 0:
                                nonzero.append(f"{b['asset']}: free={free_v.normalize()} | locked={lock_v.normalize()}")
                        telegram_send("Số dư MEXC của bạn:\n" + ("\n".join(nonzero[:25]) if nonzero else "Không có số dư > 0."), chat_id)
                    except Exception as exc:
                        telegram_send(f"Lỗi đọc số dư MEXC: {exc}", chat_id)
                elif command == "/buy":
                    try:
                        args = parts[1].split()
                        if len(args) != 2:
                            raise ValueError()
                        sym = args[0].upper().replace("/", "")
                        usdt_amt = Decimal(args[1])
                        if not (usdt_amt.is_finite() and usdt_amt > 0):
                            raise ValueError()
                        res = mexc_place_order_for_user(chat_id, uid, sym, "BUY", "MARKET", quote_order_qty=format(usdt_amt.normalize(), "f"))
                        telegram_send("Kết quả /buy:\n" + json.dumps(res, ensure_ascii=False)[:1500], chat_id)
                    except Exception as exc:
                        telegram_send(f"Cú pháp: /buy BTCUSDT 15\nChi tiết: {exc}", chat_id)
                elif command == "/sell":
                    try:
                        args = parts[1].split()
                        if len(args) != 2:
                            raise ValueError()
                        sym = args[0].upper().replace("/", "")
                        qty = mexc_format_qty(sym, args[1])
                        if Decimal(qty) <= 0:
                            raise ValueError("Số lượng sau làm tròn <= 0")
                        res = mexc_place_order_for_user(chat_id, uid, sym, "SELL", "MARKET", quantity=qty)
                        telegram_send("Kết quả /sell:\n" + json.dumps(res, ensure_ascii=False)[:1500], chat_id)
                    except Exception as exc:
                        telegram_send(f"Cú pháp: /sell BTCUSDT 0.001\nChi tiết: {exc}", chat_id)
                elif command == "/prices":
                    send_trade_price_menu(chat_id, uid)
                elif command == "/setprice":
                    try:
                        args = parts[1].split()
                        if len(args) not in (3, 4):
                            raise ValueError()
                        sym = args[0].upper().replace("/", "")
                        buy_p = Decimal(args[1])
                        sell_p = Decimal(args[2])
                        qty_d = Decimal(args[3]) if len(args) == 4 else Decimal("0.001")
                        if not all(x.is_finite() and x > 0 for x in (buy_p, sell_p, qty_d)):
                            raise ValueError("Giá và số lượng phải là số dương.")
                        mode_str, norm_sym = upsert_trade_price_setting(uid, sym, buy_p, sell_p, qty_d)
                        telegram_send(
                            f"{'Đã cập nhật' if mode_str == 'updated' else 'Đã lưu'} {norm_sym}: Mua={buy_p.normalize()} | Bán={sell_p.normalize()} | SL={qty_d.normalize()}",
                            chat_id,
                        )
                    except Exception as exc:
                        telegram_send(f"Cú pháp: /setprice BTCUSDT 60000 65000 0.001\nChi tiết: {exc}", chat_id)
                elif command == "/delprice":
                    try:
                        if len(parts) < 2 or not parts[1].strip():
                            raise ValueError()
                        deleted = delete_trade_price_setting(uid, parts[1].strip())
                        telegram_send("Đã xóa cấu hình giá." if deleted else "Không tìm thấy cấu hình giá cho cặp này.", chat_id)
                    except Exception:
                        telegram_send("Cú pháp: /delprice BTCUSDT", chat_id)
                elif command in ("/settings", "/notifications"):
                    query = f"?user_id=eq.{uid}"
                    settings = db("user_settings", query + "&select=notifications,language")[0]
                    if command == "/notifications":
                        value = not settings["notifications"]
                        db("user_settings", query, {"notifications": value}, method="PATCH")
                        settings["notifications"] = value
                    telegram_send("Ngôn ngữ: " + settings["language"] + "\nThông báo: " + ("Bật" if settings["notifications"] else "Tắt"), chat_id)
                elif command == "/account":
                    telegram_send("Mã tài khoản: " + str(uid), chat_id)
                elif command == "/status":
                    allowed, _ = is_user_allowed_to_trade(chat_id, uid)
                    global_on = os.environ.get("MEXC_TRADE_ENABLED", "false").strip().lower() in ("1", "true", "yes")
                    has_personal_key = False
                    try:
                        get_user_mexc_keys(uid)
                        has_personal_key = True
                    except Exception:
                        pass
                    telegram_send(
                        f"Chế độ: THẬT\nKey MEXC cá nhân: {'Đã gắn' if has_personal_key else 'Chưa gắn'}\nQuyền trade: {'Có' if allowed else 'Không'}\nTrade hệ thống: {'BẬT' if global_on else 'TẮT'}",
                        chat_id,
                    )
        except Exception as exc:
            print("Telegram polling failed:", type(exc).__name__, flush=True)
            time.sleep(10)


class Handler(BaseHTTPRequestHandler):
    def _authorized_user(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None, False
        token = auth[7:].strip()
        if not token:
            return None, False

        admin_tok = os.environ.get("ADMIN_API_TOKEN", "").strip()
        if admin_tok and hmac.compare_digest(token.encode(), admin_tok.encode()):
            q_uid = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("user_id", [None])[0]
            return q_uid, True

        tok_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        try:
            rows = db("user_api_tokens", f"?token_hash=eq.{tok_hash}&select=user_id&limit=1")
            if rows:
                return rows[0]["user_id"], False
        except Exception:
            pass
        return None, False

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
            data, status = {"ok": True, "mode": "live", "platform": "railway"}, 200
        elif path == "/api/db_status":
            try:
                url = os.environ["SUPABASE_URL"].rstrip("/")
                key = os.environ["SUPABASE_KEY"]
                headers = {"apikey": key}
                if key.startswith("eyJ"):
                    headers["Authorization"] = "Bearer " + key
                req = urllib.request.Request(url + "/rest/v1/user_settings?select=*&limit=1", headers=headers)
                with urllib.request.urlopen(req, timeout=8) as response:
                    data = {"ok": True, "database_connected": response.status == 200}
                status = 200
            except Exception as exc:
                print("Database check failed:", type(exc).__name__, flush=True)
                data, status = {"ok": False, "database_connected": False}, 502
        elif path == "/api/mexc_status":
            try:
                with urllib.request.urlopen("https://api.mexc.com/api/v3/ping", timeout=8) as response:
                    data = {"ok": True, "upstream_http_status": response.status, "response": json.load(response)}
                status = 200
            except urllib.error.HTTPError as exc:
                data = {"ok": False, "upstream_http_status": exc.code, "response": exc.read(4096).decode("utf-8", errors="replace")}
                status = 502
            except Exception as exc:
                data = {"ok": False, "error": type(exc).__name__}
                status = 502
        elif path == "/api/mexc_account":
            uid, is_admin = self._authorized_user()
            if not uid and not is_admin:
                self.reply(401, {"ok": False, "error": "Unauthorized"})
                return
            if not uid:
                self.reply(400, {"ok": False, "error": "Missing user_id"})
                return
            try:
                acc = mexc_get_account_for_user(uid)
                balances = [
                    b for b in (acc.get("balances") or [])
                    if Decimal(str(b.get("free", "0"))) > 0 or Decimal(str(b.get("locked", "0"))) > 0
                ]
                data = {"ok": True, "canTrade": acc.get("canTrade"), "balances": balances}
                status = 200
            except Exception as exc:
                data = {"ok": False, "error": str(exc)}
                status = 502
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
