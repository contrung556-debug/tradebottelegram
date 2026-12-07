import json
import os
import hmac
import hashlib
import threading
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_DOWN
import urllib.request
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MEXC_BASE_URL = "https://api.mexc.com"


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


def mexc_creds():
    api_key = os.environ.get("MEXC_API_KEY", "").strip()
    secret_key = os.environ.get("MEXC_SECRET_KEY", "").strip()
    if not api_key or not secret_key:
        raise RuntimeError("Chưa cấu hình MEXC_API_KEY hoặc MEXC_SECRET_KEY trên Railway.")
    return api_key, secret_key


def mexc_signed_request(method, path, params=None, timeout=10):
    """Gửi request ký HMAC-SHA256 tới MEXC Spot REST API."""
    api_key, secret_key = mexc_creds()
    query_params = dict(params or {})
    query_params["recvWindow"] = query_params.get("recvWindow", 5000)
    query_params["timestamp"] = int(time.time() * 1000)

    # Giữ thứ tự tham số ổn định khi ký và gửi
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


def mexc_get_account():
    return mexc_signed_request("GET", "/api/v3/account")


def mexc_get_my_trades(symbol, limit=10):
    return mexc_signed_request("GET", "/api/v3/myTrades", {"symbol": symbol.upper(), "limit": limit})


def mexc_format_qty(symbol, raw_qty):
    """Làm tròn số lượng theo stepSize/baseSizePrecision của cặp giao dịch trên MEXC."""
    with urllib.request.urlopen(f"{MEXC_BASE_URL}/api/v3/exchangeInfo?symbol={urllib.parse.quote(symbol.upper())}", timeout=8) as resp:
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


def mexc_place_order(symbol, side, order_type="MARKET", quantity=None, quote_order_qty=None, price=None):
    """
    Đặt lệnh trên MEXC Spot (/api/v3/order).
    Chỉ thực thi khi MEXC_TRADE_ENABLED == 'true' để tránh bấm nhầm khi mới test.
    """
    enabled = os.environ.get("MEXC_TRADE_ENABLED", "false").strip().lower() in ("1", "true", "yes")
    if not enabled:
        return {"blocked": True, "reason": "MEXC_TRADE_ENABLED đang tắt (đặt 'true' trên Railway để bật trade thật)."}

    params = {
        "symbol": symbol.upper(),
        "side": side.upper(),          # BUY hoặc SELL
        "type": order_type.upper(),    # MARKET hoặc LIMIT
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

    return mexc_signed_request("POST", "/api/v3/order", params=params)


def telegram_send(message, chat=None, menu=False, inline=None, message_id=None):
    try:
        token = os.environ["TELEGRAM_BOT_TOKEN"]
        if chat is None:
            return False
        payload = {"chat_id": chat, "text": message}
        if menu:
            payload["reply_markup"] = {
                "keyboard": [
                    ["👤 Tài khoản", "💰 Số dư ảo"],
                    ["📊 PNL mô phỏng", "🟢 Trạng thái"],
                    ["📜 Lịch sử", "🧪 Phiên kiểm thử"],
                    ["📅 Báo cáo", "⚙️ Cài đặt"],
                    ["📈 Biểu đồ", "🔔 Đổi thông báo"],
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
                                    key = os.environ["SUPABASE_KEY"]
                                    headers = {"apikey": key}
                                    if key.startswith("eyJ"):
                                        headers["Authorization"] = "Bearer " + key
                                    req = urllib.request.Request(
                                        os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/favorite_symbols" + query + "&symbol=eq." + symbol,
                                        headers=headers,
                                        method="DELETE",
                                    )
                                    with urllib.request.urlopen(req, timeout=8):
                                        pass
                                    telegram_send("Đã bỏ lưu " + symbol, chat["id"])
                        except Exception:
                            telegram_send("Không truy cập được danh sách yêu thích. Kiểm tra bảng favorite_symbols.", chat["id"])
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
                                        [{"text": "🧮 Tính PNL mô phỏng", "web_app": {"url": "https://tradebottelegram-production.up.railway.app/calculator"}}],
                                    ],
                                )
                            except Exception:
                                telegram_send("Không lấy được giá MEXC.", chat["id"])
                    continue

                msg = update.get("message", {})
                chat = msg.get("chat", {})
                if chat.get("type") != "private":
                    continue
                chat_id = chat["id"]
                parts = msg.get("text", "").split(maxsplit=1)
                if not parts:
                    continue
                command = {
                    "👤 Tài khoản": "/account",
                    "💰 Số dư ảo": "/balance",
                    "📊 PNL mô phỏng": "/pnl",
                    "🟢 Trạng thái": "/status",
                    "📜 Lịch sử": "/history",
                    "🧪 Phiên kiểm thử": "/demo",
                    "📅 Báo cáo": "/report",
                    "⚙️ Cài đặt": "/settings",
                    "📈 Biểu đồ": "/chart",
                    "🔔 Đổi thông báo": "/notifications",
                    "📈 Thị trường": "/market",
                }.get(msg.get("text", ""), parts[0])

                if chat_id in pending_search:
                    pending_search.discard(chat_id)
                    if command == "/cancel":
                        telegram_send("Đã hủy tìm kiếm.", chat_id)
                        continue
                    if not command.startswith("/"):
                        term = msg.get("text", "").strip().upper()
                        if 1 <= len(term) <= 24 and term.isascii() and all(ch.isalnum() or ch == "/" for ch in term):
                            market_catalog(chat_id, term)
                            continue
                        if command == parts[0]:
                            telegram_send("Tên Token không hợp lệ. Bấm Tìm Token để thử lại.", chat_id)
                            continue

                if command in ("/market", "📈 Thị trường"):
                    market_catalog(chat_id, parts[1] if command == "/market" and len(parts) > 1 else "")
                elif command == "/mexc_bal":
                    # Kiểm tra số dư thật trên MEXC (chỉ các coin có free/locked > 0)
                    try:
                        acc = mexc_get_account()
                        nonzero = []
                        for b in acc.get("balances") or []:
                            free_v = Decimal(str(b.get("free", "0")))
                            lock_v = Decimal(str(b.get("locked", "0")))
                            if free_v > 0 or lock_v > 0:
                                nonzero.append(f"{b['asset']}: free={free_v.normalize()} | locked={lock_v.normalize()}")
                        telegram_send("Số dư MEXC Spot:\n" + ("\n".join(nonzero[:25]) if nonzero else "Không có số dư > 0."), chat_id)
                    except Exception as exc:
                        telegram_send(f"Lỗi đọc số dư MEXC: {exc}", chat_id)
                elif command == "/buy":
                    # Cú pháp: /buy BTCUSDT 15   (mua bằng 15 USDT qua quoteOrderQty)
                    try:
                        args = parts[1].split()
                        if len(args) != 2:
                            raise ValueError()
                        sym = args[0].upper()
                        usdt_amt = Decimal(args[1])
                        if not (usdt_amt.is_finite() and usdt_amt > 0):
                            raise ValueError()
                        res = mexc_place_order(sym, "BUY", "MARKET", quote_order_qty=format(usdt_amt.normalize(), "f"))
                        telegram_send("Kết quả /buy:\n" + json.dumps(res, ensure_ascii=False)[:1500], chat_id)
                    except Exception as exc:
                        telegram_send(f"Cú pháp: /buy BTCUSDT 15\nChi tiết: {exc}", chat_id)
                elif command == "/sell":
                    # Cú pháp: /sell BTCUSDT 0.001  (bán số lượng coin cụ thể)
                    try:
                        args = parts[1].split()
                        if len(args) != 2:
                            raise ValueError()
                        sym = args[0].upper()
                        qty = mexc_format_qty(sym, args[1])
                        if Decimal(qty) <= 0:
                            raise ValueError("Số lượng sau làm tròn <= 0")
                        res = mexc_place_order(sym, "SELL", "MARKET", quantity=qty)
                        telegram_send("Kết quả /sell:\n" + json.dumps(res, ensure_ascii=False)[:1500], chat_id)
                    except Exception as exc:
                        telegram_send(f"Cú pháp: /sell BTCUSDT 0.001\nChi tiết: {exc}", chat_id)
                elif command == "/calc":
                    try:
                        args = parts[1].split()
                        if len(args) != 3 or any(len(x) > 30 for x in args):
                            raise ValueError()
                        buy, sell, qty = map(Decimal, args)
                        if not all(x.is_finite() and Decimal("0") < x <= Decimal("1000000000") for x in (buy, sell, qty)):
                            raise ValueError()
                        telegram_send("Bài toán giả lập, không đặt lệnh.\nPNL trước phí: " + str((sell - buy) * qty), chat_id)
                    except Exception:
                        telegram_send("Cú pháp: /calc 100 105 1 (giá mua giả định, giá bán giả định, số lượng ảo)", chat_id)
                elif command == "/start":
                    account(chat_id)
                    telegram_send(
                        "Chào mừng! Tài khoản mô phỏng riêng đã sẵn sàng.\n"
                        "/account - Tài khoản\n/balance - Số dư ảo\n/status - Trạng thái\n/pnl - Báo cáo mô phỏng\n"
                        "/mexc_bal - Số dư MEXC thật\n/buy <PAIR> <USDT>\n/sell <PAIR> <QTY>",
                        chat_id,
                        menu=True,
                    )
                elif command in ("/account", "/balance", "/status", "/pnl", "/history", "/demo", "/report", "/settings", "/chart", "/notifications"):
                    rows = db("users", "?telegram_chat_id=eq." + str(chat_id) + "&select=id")
                    if not rows:
                        telegram_send("Nhấn /start để đăng ký.", chat_id)
                        continue
                    uid = rows[0]["id"]
                    if command == "/demo":
                        now = datetime.now(timezone.utc).isoformat()
                        db("simulation_sessions", "", {"user_id": uid, "started_at": now, "ended_at": now, "initial_balance": 100, "final_balance": 106, "total_trades": 10, "winning_trades": 6, "losing_trades": 4, "gross_profit": 12, "gross_loss": 5, "fees": 1, "status": "completed"})
                        telegram_send("Đã lưu ví dụ kế toán giả lập: 100 → 106; PNL +6. Không thay đổi số dư ví ảo.", chat_id)
                    elif command in ("/history", "/chart", "/report"):
                        base = "?user_id=eq." + str(uid)
                        if command == "/report":
                            lines = []
                            for days in (1, 7, 30):
                                since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+", "%2B")
                                rows = db("simulation_sessions", base + "&started_at=gte." + since + "&select=net_pnl&limit=1000")
                                total = sum((Decimal(str(x["net_pnl"])) for x in rows), Decimal(0))
                                lines.append(f"{days} ngày gần nhất: {total} ({len(rows)} phiên)")
                            telegram_send("Báo cáo giả lập (tối đa 1000 phiên mỗi kỳ):\n" + "\n".join(lines), chat_id)
                        else:
                            rows = db("simulation_sessions", base + "&select=id,net_pnl,final_balance&order=id.desc&limit=10")
                            lines = [f"#{x['id']}: PNL {x['net_pnl']}" if command == "/history" else f"#{x['id']}: {x['final_balance']}" for x in rows]
                            telegram_send(("Lịch sử giả lập" if command == "/history" else "Số dư cuối từng ví dụ (không phải số dư ví)") + "\n" + ("\n".join(lines) or "Chưa có dữ liệu."), chat_id)
                    elif command in ("/settings", "/notifications"):
                        query = "?user_id=eq." + str(uid)
                        settings = db("user_settings", query + "&select=notifications,language")[0]
                        if command == "/notifications":
                            key = os.environ["SUPABASE_KEY"]
                            headers = {"apikey": key, "Content-Type": "application/json"}
                            if key.startswith("eyJ"):
                                headers["Authorization"] = "Bearer " + key
                            value = not settings["notifications"]
                            req = urllib.request.Request(os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/user_settings" + query, headers=headers, data=json.dumps({"notifications": value}).encode(), method="PATCH")
                            with urllib.request.urlopen(req, timeout=8):
                                pass
                            settings["notifications"] = value
                        telegram_send("Ngôn ngữ: " + settings["language"] + "\nThông báo: " + ("Bật" if settings["notifications"] else "Tắt"), chat_id)
                    elif command == "/balance":
                        wallet = db("user_wallets", "?user_id=eq." + str(uid) + "&select=virtual_balance")
                        telegram_send("Số dư ảo: " + str(wallet[0]["virtual_balance"]), chat_id)
                    elif command == "/pnl":
                        sessions = db("simulation_sessions", "?user_id=eq." + str(uid) + "&select=net_pnl&order=id.desc&limit=10")
                        telegram_send("PNL mô phỏng 10 phiên gần nhất: " + str([s["net_pnl"] for s in sessions]) if sessions else "Chưa có phiên mô phỏng cá nhân.", chat_id)
                    elif command == "/account":
                        telegram_send("Mã tài khoản: " + str(uid), chat_id)
                    else:
                        has_key = bool(os.environ.get("MEXC_API_KEY") and os.environ.get("MEXC_SECRET_KEY"))
                        trade_on = os.environ.get("MEXC_TRADE_ENABLED", "false").strip().lower() in ("1", "true", "yes")
                        telegram_send(f"Bot đang hoạt động.\nMEXC Key: {'Đã gắn' if has_key else 'Chưa gắn'}\nTrade thật: {'BẬT' if trade_on else 'TẮT'}", chat_id)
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
            history = {"symbol": "DEMO", "price": prices[-1], "ma7": sum(prices[-7:]) / 7, "ma25": sum(prices[-25:]) / 25, "source": "synthetic"}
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
        if path == "/calculator":
            body = "<!doctype html><html lang=\"vi\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>PNL mô phỏng</title><style>body{font:17px system-ui;margin:24px;max-width:480px}label{display:block;margin-top:18px}input{box-sizing:border-box;width:100%;padding:12px;font:inherit;border:1px solid #888;border-radius:8px}output{display:block;font-size:30px;margin-top:12px}</style><h2>Tính PNL mô phỏng</h2><p>Bài toán giả định, không đặt lệnh.</p><label>Giá mua giả định<input id=\"b\" type=\"number\" min=\"0\" step=\"any\" value=\"100\"></label><label>Giá bán giả định<input id=\"s\" type=\"number\" min=\"0\" step=\"any\" value=\"105\"></label><label>Số lượng ảo<input id=\"q\" type=\"number\" min=\"0\" step=\"any\" value=\"1\"></label><p>PNL trước phí</p><output id=\"o\"></output><script>function calc(){const v=['b','s','q'].map(id=>document.getElementById(id).valueAsNumber);document.getElementById('o').textContent=v.every(x=>Number.isFinite(x)&&x>0)?((v[1]-v[0])*v[2]).toFixed(4):'Nhập số dương hợp lệ';}document.addEventListener('input',calc);calc();</script></html>".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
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
            try:
                acc = mexc_get_account()
                balances = [
                    b for b in (acc.get("balances") or [])
                    if Decimal(str(b.get("free", "0"))) > 0 or Decimal(str(b.get("locked", "0"))) > 0
                ]
                data = {"ok": True, "canTrade": acc.get("canTrade"), "balances": balances}
                status = 200
            except Exception as exc:
                data = {"ok": False, "error": str(exc)}
                status = 502
        elif path == "/api/market":
            prices = [100 + i * 0.2 + (i % 5) * 0.1 for i in range(50)]
            data = {"ok": True, "mode": "offline_simulation", "source": "synthetic", "price": prices[-1], "ma7": sum(prices[-7:]) / 7, "ma25": sum(prices[-25:]) / 25}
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
