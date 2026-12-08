import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# Cấu hình log
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)

# =====================================================================
# 1. CẤU HÌNH RỦI RO, SUPABASE & DỮ LIỆU GIẢ LẬP
# =====================================================================
ENGINE_INTERVAL_SEC = 5         # Chu kỳ quét giá (giây)
MAX_CONSECUTIVE_SL = 3          # Circuit Breaker: thua liên tiếp N lệnh thì tạm dừng auto
DEFAULT_SLIPPAGE_PCT = 0.5      # Chống trượt giá tối đa (%)
DEFAULT_COOLDOWN_MIN = 30       # Thời gian nghỉ sau khi chạm SL (phút)
DEFAULT_BE_TRIGGER_PCT = 3.5    # Lãi đạt bao nhiêu % thì dời SL về hòa vốn
DEFAULT_PARTIAL_TP_PCT = 3.5    # Mốc chốt lời từng phần (%)
DEFAULT_PARTIAL_RATIO = 50.0    # Tỷ lệ chốt lời từng phần (%)
FEE_BUFFER_PCT = 0.2            # Buffer phí giao dịch (%)

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = (
    os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    or os.getenv("SUPABASE_ANON_KEY")
    or os.getenv("SUPABASE_KEY")
    or ""
)

USER_CONFIGS = {
    # user_id: { "BTCUSDT": {...} }
}

USER_RISK_STATE = {
    # user_id: { "consecutive_sl": 0, "circuit_breaker": False }
}

MOCK_PRICES = {
    "BTCUSDT": 66240.5,
    "ETHUSDT": 3250.0,
    "SOLUSDT": 148.2,
}

SYMBOL_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


# =====================================================================
# 2. SUPABASE SESSION & PNL TRACKER
# =====================================================================
def _supabase_request(
    method: str,
    table: str,
    data: dict | list,
    params: str = "",
    prefer: str = "return=minimal",
):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return
    url = f"{SUPABASE_URL}/rest/v1/{table}"
    if params:
        url = f"{url}?{params}"
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=body,
        method=method,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": prefer,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        logging.error(
            f"Supabase HTTP {e.code} ({table}): {e.read().decode('utf-8', 'ignore')}"
        )
    except Exception as e:
        logging.error(f"Supabase error ({table}): {e}")


class SessionPnLTracker:
    """Theo dõi PnL từng phiên & từng cặp giao dịch, đồng bộ tự động lên Supabase."""

    def __init__(self, mode: str = "MOCK"):
        self.session_id = str(uuid.uuid4())
        self.started_at = datetime.now(timezone.utc)
        self.mode = mode
        self._enabled = bool(SUPABASE_URL and SUPABASE_KEY)
        # pair_stats[(user_id, symbol)] = {...}
        self.pair_stats: dict[tuple[int, str], dict] = {}
        # recent_trades[user_id] = [ {...}, ... ]
        self.recent_trades: dict[int, list[dict]] = {}

    def _get_pair_stat(self, user_id: int, symbol: str) -> dict:
        key = (user_id, symbol.upper())
        if key not in self.pair_stats:
            self.pair_stats[key] = {
                "user_id": user_id,
                "symbol": symbol.upper(),
                "trades_count": 0,
                "win_count": 0,
                "loss_count": 0,
                "buy_volume_usdt": 0.0,
                "sell_volume_usdt": 0.0,
                "realized_pnl_usdt": 0.0,
                "realized_pnl_pct": 0.0,
                "best_trade_usdt": 0.0,
                "worst_trade_usdt": 0.0,
            }
        return self.pair_stats[key]

    def record_buy_volume(self, user_id: int, symbol: str, usdt_amount: float):
        st = self._get_pair_stat(user_id, symbol)
        st["buy_volume_usdt"] = round(st["buy_volume_usdt"] + usdt_amount, 6)

    def record_closed_trade(
        self,
        user_id: int,
        symbol: str,
        trade_type: str,
        entry_price: float,
        exit_price: float,
        qty: float,
        pnl_usdt: float,
        pnl_pct: float,
        is_final_close: bool = True,
    ) -> dict:
        st = self._get_pair_stat(user_id, symbol)
        sell_val = qty * exit_price
        st["sell_volume_usdt"] = round(st["sell_volume_usdt"] + sell_val, 6)
        st["realized_pnl_usdt"] = round(st["realized_pnl_usdt"] + pnl_usdt, 6)

        if st["buy_volume_usdt"] > 0:
            st["realized_pnl_pct"] = round(
                (st["realized_pnl_usdt"] / st["buy_volume_usdt"]) * 100, 4
            )

        if is_final_close:
            st["trades_count"] += 1
            if pnl_usdt >= 0:
                st["win_count"] += 1
            else:
                st["loss_count"] += 1

        if st["trades_count"] == 1 and is_final_close:
            st["best_trade_usdt"] = round(pnl_usdt, 6)
            st["worst_trade_usdt"] = round(pnl_usdt, 6)
        else:
            st["best_trade_usdt"] = round(max(st["best_trade_usdt"], pnl_usdt), 6)
            st["worst_trade_usdt"] = round(min(st["worst_trade_usdt"], pnl_usdt), 6)

        trade_item = {
            "time": datetime.now(timezone.utc).strftime("%H:%M:%S"),
            "symbol": symbol.upper(),
            "type": trade_type,
            "entry": round(entry_price, 6),
            "exit": round(exit_price, 6),
            "qty": round(qty, 6),
            "pnl_usdt": round(pnl_usdt, 4),
            "pnl_pct": round(pnl_pct, 2),
        }
        user_logs = self.recent_trades.setdefault(user_id, [])
        user_logs.insert(0, trade_item)
        if len(user_logs) > 15:
            user_logs.pop()

        return st

    def get_user_summary(self, user_id: int) -> dict:
        items = [
            v for (uid, _), v in self.pair_stats.items() if uid == user_id
        ]
        total_pnl = sum(i["realized_pnl_usdt"] for i in items)
        total_trades = sum(i["trades_count"] for i in items)
        win_trades = sum(i["win_count"] for i in items)
        loss_trades = sum(i["loss_count"] for i in items)
        total_buy_vol = sum(i["buy_volume_usdt"] for i in items)
        win_rate = (win_trades / total_trades * 100) if total_trades > 0 else 0.0
        roi_pct = (total_pnl / total_buy_vol * 100) if total_buy_vol > 0 else 0.0
        return {
            "session_id": self.session_id,
            "started_at": self.started_at,
            "total_pnl_usdt": round(total_pnl, 4),
            "roi_pct": round(roi_pct, 2),
            "total_trades": total_trades,
            "win_trades": win_trades,
            "loss_trades": loss_trades,
            "win_rate": round(win_rate, 1),
            "total_buy_vol": round(total_buy_vol, 2),
            "pairs": sorted(items, key=lambda x: x["realized_pnl_usdt"], reverse=True),
            "recent_trades": self.recent_trades.get(user_id, [])[:5],
        }

    def _build_global_session_payload(self) -> dict:
        all_items = list(self.pair_stats.values())
        total_pnl = round(sum(i["realized_pnl_usdt"] for i in all_items), 6)
        total_trades = sum(i["trades_count"] for i in all_items)
        win_trades = sum(i["win_count"] for i in all_items)
        loss_trades = sum(i["loss_count"] for i in all_items)
        pairs_summary = {}
        for i in all_items:
            key = f"{i['user_id']}:{i['symbol']}"
            pairs_summary[key] = i
        return {
            "total_pnl_usdt": total_pnl,
            "total_trades": total_trades,
            "win_trades": win_trades,
            "loss_trades": loss_trades,
            "pairs_summary": pairs_summary,
        }

    async def start_session(self):
        if not self._enabled:
            logging.warning("Chưa cấu hình SUPABASE_URL / SUPABASE_KEY — chạy thống kê PnL trên RAM.")
            return
        row = {
            "session_id": self.session_id,
            "started_at": self.started_at.isoformat(),
            "status": "RUNNING",
            "mode": self.mode,
            "meta": {
                "interval_sec": ENGINE_INTERVAL_SEC,
                "max_consecutive_sl": MAX_CONSECUTIVE_SL,
            },
        }
        await asyncio.to_thread(_supabase_request, "POST", "bot_sessions", row)

    async def sync_pair_and_session(self, user_id: int, symbol: str):
        if not self._enabled:
            return
        st = self._get_pair_stat(user_id, symbol)
        pair_row = {
            "session_id": self.session_id,
            "user_id": st["user_id"],
            "symbol": st["symbol"],
            "trades_count": st["trades_count"],
            "win_count": st["win_count"],
            "loss_count": st["loss_count"],
            "buy_volume_usdt": st["buy_volume_usdt"],
            "sell_volume_usdt": st["sell_volume_usdt"],
            "realized_pnl_usdt": st["realized_pnl_usdt"],
            "realized_pnl_pct": st["realized_pnl_pct"],
            "best_trade_usdt": st["best_trade_usdt"],
            "worst_trade_usdt": st["worst_trade_usdt"],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await asyncio.to_thread(
            _supabase_request,
            "POST",
            "bot_session_pair_stats",
            pair_row,
            "on_conflict=session_id,user_id,symbol",
            "resolution=merge-duplicates,return=minimal",
        )
        session_patch = self._build_global_session_payload()
        await asyncio.to_thread(
            _supabase_request,
            "PATCH",
            "bot_sessions",
            session_patch,
            f"session_id=eq.{self.session_id}",
        )

    async def log_event(
        self,
        event_type: str,
        user_id: int | None = None,
        symbol: str | None = None,
        market_price: float | None = None,
        qty: float | None = None,
        pnl_usdt: float | None = None,
        pnl_pct: float | None = None,
        payload: dict | None = None,
    ):
        if not self._enabled:
            return
        row = {
            "session_id": self.session_id,
            "user_id": user_id,
            "symbol": symbol.upper() if symbol else None,
            "event_type": event_type,
            "market_price": market_price,
            "qty": qty,
            "pnl_usdt": pnl_usdt,
            "pnl_pct": pnl_pct,
            "payload": payload or {},
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        await asyncio.to_thread(_supabase_request, "POST", "bot_run_events", row)

    async def end_session(self, status: str = "STOPPED"):
        if not self._enabled:
            return
        patch = self._build_global_session_payload()
        patch["ended_at"] = datetime.now(timezone.utc).isoformat()
        patch["status"] = status
        await asyncio.to_thread(
            _supabase_request,
            "PATCH",
            "bot_sessions",
            patch,
            f"session_id=eq.{self.session_id}",
        )


SESSION_TRACKER = SessionPnLTracker(mode="MOCK")


def get_symbol_lock(user_id: int, symbol: str) -> asyncio.Lock:
    key = (user_id, symbol.upper())
    if key not in SYMBOL_LOCKS:
        SYMBOL_LOCKS[key] = asyncio.Lock()
    return SYMBOL_LOCKS[key]


def get_risk_state(user_id: int) -> dict:
    return USER_RISK_STATE.setdefault(
        user_id, {"consecutive_sl": 0, "circuit_breaker": False}
    )


def get_market_price(symbol: str) -> float:
    return MOCK_PRICES.get(symbol.upper(), 100.0)


def is_in_cooldown(draft: dict) -> tuple[bool, int]:
    until_ts = draft.get("cooldown_until", 0)
    now = time.time()
    if until_ts > now:
        rem_min = max(1, int((until_ts - now + 59) // 60))
        return True, rem_min
    return False, 0


def validate_draft_risk(draft: dict, mkt_price: float) -> list[str]:
    warnings = []
    buy_p = draft["buy_price"]
    sell_p = draft["sell_price"]
    amount = draft["amount"]
    sl_pct = draft["sl_percent"]

    if amount < 5:
        warnings.append("Số vốn tối thiểu nên >= 5 USDT để tránh lỗi kích thước lệnh sàn.")
    if sl_pct <= 0 or sl_pct > 50:
        warnings.append("SL (%) nên nằm trong khoảng (0%, 50%].")
    if sell_p <= buy_p:
        warnings.append("Giá Bán (TP) đang thấp hơn hoặc bằng Giá Mua (Entry).")

    if mkt_price > 0:
        entry_drift_pct = abs((buy_p - mkt_price) / mkt_price) * 100
        if entry_drift_pct > 15.0:
            warnings.append(
                f"Giá Mua lệch {entry_drift_pct:.1f}% so với giá thị trường ({mkt_price})."
            )

    return warnings


def default_draft(symbol: str = "BTCUSDT") -> dict:
    sym = symbol.upper()
    mkt = get_market_price(sym)
    return {
        "symbol": sym,
        "buy_price": round(mkt * 0.98, 4),
        "sell_price": round(mkt * 1.05, 4),
        "sl_percent": 5.0,
        "amount": 100.0,
        "active": True,
        "order_state": "IDLE",
        "filled_qty": 0.0,
        "avg_entry_price": 0.0,
        "cost_basis_usdt": 0.0,         # Tổng vốn USDT đã bỏ ra cho vị thế hiện tại
        "max_slippage_pct": DEFAULT_SLIPPAGE_PCT,
        "cooldown_minutes": DEFAULT_COOLDOWN_MIN,
        "cooldown_until": 0,
        "breakeven_trigger_pct": DEFAULT_BE_TRIGGER_PCT,
        "breakeven_moved": False,
        "partial_tp_pct": DEFAULT_PARTIAL_TP_PCT,
        "partial_tp_ratio": DEFAULT_PARTIAL_RATIO,
        "partial_tp_done": False,
    }


def get_effective_sl_price(cfg: dict) -> float:
    ref_price = cfg["avg_entry_price"] if cfg["avg_entry_price"] > 0 else cfg["buy_price"]
    base_sl = ref_price * (1 - cfg["sl_percent"] / 100)
    if cfg.get("breakeven_moved") and cfg["avg_entry_price"] > 0:
        be_price = cfg["avg_entry_price"] * (1 + FEE_BUFFER_PCT / 100)
        return round(max(base_sl, be_price), 6)
    return round(base_sl, 6)


# =====================================================================
# 3. ENGINE QUÉT GIÁ & TÍNH PNL TỪNG LỆNH
# =====================================================================
async def process_symbol_tick(user_id: int, symbol: str, cfg: dict, bot):
    lock = get_symbol_lock(user_id, symbol)
    async with lock:
        if not cfg.get("active", False):
            return

        in_cd, _ = is_in_cooldown(cfg)
        if in_cd:
            return

        risk = get_risk_state(user_id)
        if risk["circuit_breaker"]:
            cfg["active"] = False
            return

        mkt = get_market_price(symbol)
        state = cfg.get("order_state", "IDLE")

        # --- TRẠNG THÁI 1: CHỜ VÀO LỆNH MUA ---
        if state == "IDLE":
            entry = cfg["buy_price"]
            if mkt <= entry:
                slippage_pct = ((entry - mkt) / entry) * 100 if entry > 0 else 0.0
                max_slip = cfg.get("max_slippage_pct", DEFAULT_SLIPPAGE_PCT)
                if slippage_pct > max_slip:
                    logging.info(
                        f"[{symbol}] Bỏ qua mua do trượt giá {slippage_pct:.2f}% > {max_slip}%"
                    )
                    return

                total_target_qty = cfg["amount"] / mkt if mkt > 0 else 0.0
                if total_target_qty <= 0:
                    return

                if cfg.get("filled_qty", 0.0) <= 0:
                    fill_ratio = 0.7 if cfg["amount"] >= 20 else 1.0
                    added_qty = total_target_qty * fill_ratio
                    spent_usdt = added_qty * mkt
                    cfg["filled_qty"] = added_qty
                    cfg["avg_entry_price"] = mkt
                    cfg["cost_basis_usdt"] = spent_usdt
                    cfg["breakeven_moved"] = False
                    cfg["partial_tp_done"] = False

                    SESSION_TRACKER.record_buy_volume(user_id, symbol, spent_usdt)
                    await SESSION_TRACKER.sync_pair_and_session(user_id, symbol)

                    if fill_ratio < 1.0:
                        await SESSION_TRACKER.log_event(
                            "PARTIAL_FILL",
                            user_id=user_id,
                            symbol=symbol,
                            market_price=mkt,
                            qty=added_qty,
                            payload={"fill_ratio": fill_ratio, "spent_usdt": round(spent_usdt, 4)},
                        )
                        await bot.send_message(
                            chat_id=user_id,
                            text=(
                                f"⏳ <b>KHỚP LỆNH TỪNG PHẦN: <code>{symbol}</code></b>\n"
                                f"• Giá khớp: <code>{mkt}</code> | Đã khớp: <code>{fill_ratio*100:.0f}%</code>\n"
                                f"• Khối lượng hiện tại: <code>{cfg['filled_qty']:.6f}</code>"
                            ),
                            parse_mode="HTML",
                        )
                    else:
                        cfg["order_state"] = "IN_POSITION"
                        await SESSION_TRACKER.log_event(
                            "BUY_FILLED",
                            user_id=user_id,
                            symbol=symbol,
                            market_price=mkt,
                            qty=added_qty,
                            payload={"spent_usdt": round(spent_usdt, 4)},
                        )
                        await bot.send_message(
                            chat_id=user_id,
                            text=(
                                f"🟢 <b>ĐÃ VÀO LỆNH MUA: <code>{symbol}</code></b>\n"
                                f"• Giá khớp (Entry): <code>{mkt}</code>\n"
                                f"• Khối lượng: <code>{cfg['filled_qty']:.6f}</code> (~<code>{spent_usdt:.2f} USDT</code>)\n"
                                f"• TP: <code>{cfg['sell_price']}</code> | SL: <code>{get_effective_sl_price(cfg)}</code>"
                            ),
                            parse_mode="HTML",
                        )
                else:
                    remaining_qty = max(0.0, total_target_qty - cfg["filled_qty"])
                    spent_usdt = remaining_qty * mkt
                    prev_qty = cfg["filled_qty"]
                    prev_avg = cfg["avg_entry_price"] or mkt
                    new_total_qty = prev_qty + remaining_qty
                    cfg["avg_entry_price"] = (
                        (prev_qty * prev_avg) + (remaining_qty * mkt)
                    ) / new_total_qty
                    cfg["filled_qty"] = new_total_qty
                    cfg["cost_basis_usdt"] = round(cfg.get("cost_basis_usdt", 0.0) + spent_usdt, 6)
                    cfg["order_state"] = "IN_POSITION"

                    SESSION_TRACKER.record_buy_volume(user_id, symbol, spent_usdt)
                    await SESSION_TRACKER.sync_pair_and_session(user_id, symbol)
                    await SESSION_TRACKER.log_event(
                        "BUY_FILLED_COMPLETE",
                        user_id=user_id,
                        symbol=symbol,
                        market_price=mkt,
                        qty=new_total_qty,
                        payload={"avg_entry": round(cfg["avg_entry_price"], 6)},
                    )
                    await bot.send_message(
                        chat_id=user_id,
                        text=(
                            f"🟢 <b>ĐÃ KHỚP ĐỦ LỆNH MUA: <code>{symbol}</code></b>\n"
                            f"• Giá TB (Avg Entry): <code>{cfg['avg_entry_price']:.4f}</code>\n"
                            f"• Tổng khối lượng: <code>{cfg['filled_qty']:.6f}</code>"
                        ),
                        parse_mode="HTML",
                    )

        # --- TRẠNG THÁI 2: ĐANG GIỮ VỊ THẾ (IN_POSITION) ---
        elif state == "IN_POSITION":
            avg_entry = cfg["avg_entry_price"] or cfg["buy_price"]
            qty = cfg.get("filled_qty", 0.0)
            if qty <= 0 or avg_entry <= 0:
                cfg["order_state"] = "IDLE"
                return

            pnl_pct = ((mkt - avg_entry) / avg_entry) * 100
            sl_price = get_effective_sl_price(cfg)
            tp_price = cfg["sell_price"]

            # 2a. Kiểm tra Cắt lỗ (SL)
            if mkt <= sl_price:
                sold_value = qty * mkt
                cost_basis = qty * avg_entry
                pnl_usdt = sold_value - cost_basis

                pair_stat = SESSION_TRACKER.record_closed_trade(
                    user_id=user_id,
                    symbol=symbol,
                    trade_type="SL",
                    entry_price=avg_entry,
                    exit_price=mkt,
                    qty=qty,
                    pnl_usdt=pnl_usdt,
                    pnl_pct=pnl_pct,
                    is_final_close=True,
                )
                await SESSION_TRACKER.sync_pair_and_session(user_id, symbol)
                await SESSION_TRACKER.log_event(
                    "SL_HIT",
                    user_id=user_id,
                    symbol=symbol,
                    market_price=mkt,
                    qty=qty,
                    pnl_usdt=round(pnl_usdt, 6),
                    pnl_pct=round(pnl_pct, 4),
                    payload={"sl_price": sl_price, "pair_pnl_usdt": pair_stat["realized_pnl_usdt"]},
                )

                cfg["filled_qty"] = 0.0
                cfg["avg_entry_price"] = 0.0
                cfg["cost_basis_usdt"] = 0.0
                cfg["order_state"] = "IDLE"
                cfg["breakeven_moved"] = False
                cfg["partial_tp_done"] = False

                cd_min = cfg.get("cooldown_minutes", DEFAULT_COOLDOWN_MIN)
                cfg["cooldown_until"] = time.time() + cd_min * 60
                cfg["active"] = False

                risk["consecutive_sl"] += 1
                cb_triggered = False
                if risk["consecutive_sl"] >= MAX_CONSECUTIVE_SL:
                    risk["circuit_breaker"] = True
                    cb_triggered = True
                    for _, other_cfg in USER_CONFIGS.get(user_id, {}).items():
                        other_cfg["active"] = False
                    await SESSION_TRACKER.log_event(
                        "CIRCUIT_BREAKER",
                        user_id=user_id,
                        symbol=symbol,
                        market_price=mkt,
                        payload={"consecutive_sl": risk["consecutive_sl"]},
                    )

                msg = (
                    f"🔴 <b>KÍCH HOẠT CẮT LỖ (SL): <code>{symbol}</code></b>\n"
                    f"• Giá cắt lỗ: <code>{mkt}</code> (Mốc SL: <code>{sl_price}</code>)\n"
                    f"• PnL lệnh này: <code>{pnl_usdt:+.2f} USDT</code> (<code>{pnl_pct:+.2f}%</code>)\n"
                    f"• Tổng PnL {symbol} phiên này: <code>{pair_stat['realized_pnl_usdt']:+.2f} USDT</code>\n"
                    f"• Cooldown: <code>{cd_min} phút</code> | Chuỗi SL: <code>{risk['consecutive_sl']}/{MAX_CONSECUTIVE_SL}</code>"
                )
                if cb_triggered:
                    msg += (
                        "\n\n🚨 <b>CIRCUIT BREAKER ĐÃ BẬT!</b>\n"
                        "Đã đạt ngưỡng SL thua liên tiếp. Toàn bộ cấu hình tự động đã được tạm dừng."
                    )
                await bot.send_message(chat_id=user_id, text=msg, parse_mode="HTML")
                return

            # 2b. Kiểm tra Chốt lời toàn bộ (TP chính)
            if mkt >= tp_price:
                sold_value = qty * mkt
                cost_basis = qty * avg_entry
                pnl_usdt = sold_value - cost_basis

                pair_stat = SESSION_TRACKER.record_closed_trade(
                    user_id=user_id,
                    symbol=symbol,
                    trade_type="TP",
                    entry_price=avg_entry,
                    exit_price=mkt,
                    qty=qty,
                    pnl_usdt=pnl_usdt,
                    pnl_pct=pnl_pct,
                    is_final_close=True,
                )
                await SESSION_TRACKER.sync_pair_and_session(user_id, symbol)
                await SESSION_TRACKER.log_event(
                    "TP_HIT",
                    user_id=user_id,
                    symbol=symbol,
                    market_price=mkt,
                    qty=qty,
                    pnl_usdt=round(pnl_usdt, 6),
                    pnl_pct=round(pnl_pct, 4),
                    payload={"tp_price": tp_price, "pair_pnl_usdt": pair_stat["realized_pnl_usdt"]},
                )

                cfg["filled_qty"] = 0.0
                cfg["avg_entry_price"] = 0.0
                cfg["cost_basis_usdt"] = 0.0
                cfg["order_state"] = "IDLE"
                cfg["breakeven_moved"] = False
                cfg["partial_tp_done"] = False
                risk["consecutive_sl"] = 0

                await bot.send_message(
                    chat_id=user_id,
                    text=(
                        f"💰 <b>CHỐT LỜI THÀNH CÔNG (TP): <code>{symbol}</code></b>\n"
                        f"• Giá bán: <code>{mkt}</code> (Mục tiêu: <code>{tp_price}</code>)\n"
                        f"• PnL lệnh này: <code>{pnl_usdt:+.2f} USDT</code> (<code>{pnl_pct:+.2f}%</code>)\n"
                        f"• Tổng PnL {symbol} phiên này: <code>{pair_stat['realized_pnl_usdt']:+.2f} USDT</code>"
                    ),
                    parse_mode="HTML",
                )
                return

            # 2c. Kiểm tra Chốt lời từng phần (Partial TP)
            ptp_pct = cfg.get("partial_tp_pct", 0.0)
            ptp_ratio = cfg.get("partial_tp_ratio", 0.0)
            if ptp_pct > 0 and ptp_ratio > 0 and not cfg.get("partial_tp_done", False):
                if pnl_pct >= ptp_pct:
                    part_qty = qty * (ptp_ratio / 100.0)
                    rem_qty = max(0.0, qty - part_qty)
                    part_pnl_usdt = part_qty * (mkt - avg_entry)

                    pair_stat = SESSION_TRACKER.record_closed_trade(
                        user_id=user_id,
                        symbol=symbol,
                        trade_type="TP1",
                        entry_price=avg_entry,
                        exit_price=mkt,
                        qty=part_qty,
                        pnl_usdt=part_pnl_usdt,
                        pnl_pct=pnl_pct,
                        is_final_close=False,
                    )
                    await SESSION_TRACKER.sync_pair_and_session(user_id, symbol)
                    await SESSION_TRACKER.log_event(
                        "PARTIAL_TP",
                        user_id=user_id,
                        symbol=symbol,
                        market_price=mkt,
                        qty=part_qty,
                        pnl_usdt=round(part_pnl_usdt, 6),
                        pnl_pct=round(pnl_pct, 4),
                        payload={"ratio": ptp_ratio, "rem_qty": rem_qty},
                    )

                    cfg["filled_qty"] = rem_qty
                    cfg["partial_tp_done"] = True
                    risk["consecutive_sl"] = 0

                    await bot.send_message(
                        chat_id=user_id,
                        text=(
                            f"✂️ <b>CHỐT LỜI TỪNG PHẦN (TP1): <code>{symbol}</code></b>\n"
                            f"• Giá bán: <code>{mkt}</code> | Chốt: <code>{ptp_ratio:.0f}%</code>\n"
                            f"• PnL phần chốt: <code>{part_pnl_usdt:+.2f} USDT</code> (<code>{pnl_pct:+.2f}%</code>)\n"
                            f"• Tổng PnL {symbol} phiên này: <code>{pair_stat['realized_pnl_usdt']:+.2f} USDT</code>"
                        ),
                        parse_mode="HTML",
                    )

            # 2d. Kiểm tra Dời SL về hòa vốn (Break-Even)
            be_pct = cfg.get("breakeven_trigger_pct", 0.0)
            if be_pct > 0 and not cfg.get("breakeven_moved", False):
                if pnl_pct >= be_pct:
                    cfg["breakeven_moved"] = True
                    new_sl = get_effective_sl_price(cfg)
                    await SESSION_TRACKER.log_event(
                        "BREAKEVEN",
                        user_id=user_id,
                        symbol=symbol,
                        market_price=mkt,
                        pnl_pct=round(pnl_pct, 4),
                        payload={"new_sl": new_sl},
                    )
                    await bot.send_message(
                        chat_id=user_id,
                        text=(
                            f"🛡️ <b>DỜI SL VỀ HÒA VỐN: <code>{symbol}</code></b>\n"
                            f"• Giá hiện tại: <code>{mkt}</code> (Lãi: <code>{pnl_pct:+.2f}%</code>)\n"
                            f"• SL mới: <code>{new_sl}</code>"
                        ),
                        parse_mode="HTML",
                    )


async def engine_loop(context: ContextTypes.DEFAULT_TYPE):
    for user_id, pairs in list(USER_CONFIGS.items()):
        for symbol, cfg in list(pairs.items()):
            try:
                await process_symbol_tick(user_id, symbol, cfg, context.bot)
            except Exception as exc:
                logging.exception(f"Lỗi engine cho user={user_id}, symbol={symbol}: {exc}")


# =====================================================================
# 4. HÀM RENDER GIAO DIỆN (UI BUILDERS)
# =====================================================================
def build_session_stats_view(user_id: int):
    """Tạo màn hình thống kê PnL chi tiết của phiên chạy hiện tại & từng cặp."""
    summary = SESSION_TRACKER.get_user_summary(user_id)
    uptime_sec = int((datetime.now(timezone.utc) - summary["started_at"]).total_seconds())
    mins, secs = divmod(uptime_sec, 60)
    hours, mins = divmod(mins, 60)

    pnl_icon = "🟢" if summary["total_pnl_usdt"] >= 0 else "🔴"
    lines = [
        "📊 <b>THỐNG KÊ PNL PHIÊN CHẠY HIỆN TẠI</b>",
        f"• Phiên ID: <code>{summary['session_id'][:8]}...</code> | Chạy: <code>{hours:02d}:{mins:02d}:{secs:02d}</code>",
        f"• {pnl_icon} <b>Tổng PnL phiên:</b> <code>{summary['total_pnl_usdt']:+.2f} USDT</code> (<code>{summary['roi_pct']:+.2f}%</code>)",
        f"• Tổng lệnh chốt: <code>{summary['total_trades']}</code> "
        f"(Thắng: <code>{summary['win_trades']}</code> | Thua: <code>{summary['loss_trades']}</code> | "
        f"WinRate: <code>{summary['win_rate']}%</code>)",
        f"• Tổng vốn đã khớp: <code>{summary['total_buy_vol']:.2f} USDT</code>\n",
    ]

    if not summary["pairs"]:
        lines.append("<i>Chưa có giao dịch nào phát sinh trong phiên chạy này.</i>")
    else:
        lines.append("<b>Chi tiết từng cặp trong phiên:</b>")
        for idx, p in enumerate(summary["pairs"], start=1):
            p_icon = "🟢" if p["realized_pnl_usdt"] >= 0 else "🔴"
            p_wr = (p["win_count"] / p["trades_count"] * 100) if p["trades_count"] > 0 else 0.0
            lines.append(
                f"{idx}. <b>{p['symbol']}</b> {p_icon} <code>{p['realized_pnl_usdt']:+.2f} USDT</code> "
                f"(<code>{p['realized_pnl_pct']:+.2f}%</code>)\n"
                f"   └ Lệnh: <code>{p['trades_count']}</code> (W:{p['win_count']}/L:{p['loss_count']}, WR:{p_wr:.0f}%) | "
                f"Vol: <code>{p['buy_volume_usdt']:.1f}U</code>"
            )

    if summary["recent_trades"]:
        lines.append("\n<b>5 lệnh chốt gần nhất:</b>")
        for t in summary["recent_trades"]:
            t_icon = "🟢" if t["pnl_usdt"] >= 0 else "🔴"
            lines.append(
                f"• [{t['time']}] <code>{t['symbol']}</code> ({t['type']}): "
                f"{t_icon} <code>{t['pnl_usdt']:+.2f}U</code> (<code>{t['pnl_pct']:+.2f}%</code>)"
            )

    keyboard = [
        [
            InlineKeyboardButton("🔄 Cập nhật PnL", callback_data="stats_refresh"),
            InlineKeyboardButton("⬅️ Về Cài giá", callback_data="cfg_back"),
        ],
        [InlineKeyboardButton("❌ Đóng", callback_data="cfg_close")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_dashboard_view(user_id: int):
    """Tạo nội dung & bàn phím cho Màn hình chính '🎯 Cài giá'."""
    configs = USER_CONFIGS.get(user_id, {})
    risk = get_risk_state(user_id)
    summary = SESSION_TRACKER.get_user_summary(user_id)
    pair_map = {p["symbol"]: p for p in summary["pairs"]}

    cb_badge = (
        "🚨 Circuit Breaker BẬT"
        if risk["circuit_breaker"]
        else f"🛡️ SL thua liên tiếp: {risk['consecutive_sl']}/{MAX_CONSECUTIVE_SL}"
    )
    pnl_badge = f"💵 PnL phiên: <code>{summary['total_pnl_usdt']:+.2f} USDT</code> ({summary['win_trades']}W/{summary['loss_trades']}L)"

    if not configs:
        text = (
            "🎯 <b>QUẢN LÝ CẤU HÌNH GIÁ (MEXC)</b>\n"
            f"Trạng thái: ⚪ Chưa có dữ liệu | {cb_badge}\n"
            f"{pnl_badge}\n\n"
            "<i>Chưa có cấu hình giao dịch nào. Bấm nút bên dưới để thêm mới.</i>"
        )
        keyboard = [
            [
                InlineKeyboardButton("➕ Thêm cặp mới", callback_data="cfg_add_new"),
                InlineKeyboardButton("📊 Thống kê PnL", callback_data="cfg_stats"),
            ],
            [InlineKeyboardButton("❌ Đóng", callback_data="cfg_close")],
        ]
        return text, InlineKeyboardMarkup(keyboard)

    lines = [
        "🎯 <b>QUẢN LÝ CẤU HÌNH GIÁ (MEXC)</b>",
        f"Tổng cặp: <code>{len(configs)}</code> | {cb_badge}",
        f"{pnl_badge}\n",
    ]

    edit_buttons = []
    for idx, (symbol, data) in enumerate(configs.items(), start=1):
        in_cd, rem_min = is_in_cooldown(data)
        if in_cd:
            status_icon = f"⏳ ({rem_min}p)"
        else:
            status_icon = "🟢" if data["active"] else "⏸️"

        p_stat = pair_map.get(symbol)
        pnl_line = ""
        if p_stat:
            pnl_line = (
                f"• PnL phiên: <code>{p_stat['realized_pnl_usdt']:+.2f} USDT</code> "
                f"({p_stat['win_count']}W/{p_stat['loss_count']}L)\n"
            )

        pos_info = ""
        if data.get("order_state") == "IN_POSITION":
            pos_info = (
                f"• Đang giữ: <code>{data.get('filled_qty', 0):.6f}</code> "
                f"@ <code>{data.get('avg_entry_price', 0):.4f}</code> | "
                f"SL hiện tại: <code>{get_effective_sl_price(data)}</code>\n"
            )

        lines.append(
            f"<b>{idx}. {symbol}</b> {status_icon} [<code>{data.get('order_state', 'IDLE')}</code>]\n"
            f"• Mua: <code>{data['buy_price']}</code> | Bán: <code>{data['sell_price']}</code>\n"
            f"• Vốn: <code>{data['amount']} USDT</code> | SL: <code>{data['sl_percent']}%</code>\n"
            f"{pos_info}"
            f"{pnl_line}"
        )
        edit_buttons.append(
            InlineKeyboardButton(f"✏️ Sửa {symbol}", callback_data=f"cfg_edit:{symbol}")
        )

    keyboard = [[
        InlineKeyboardButton("➕ Thêm cặp mới", callback_data="cfg_add_new"),
        InlineKeyboardButton("📊 Thống kê PnL", callback_data="cfg_stats"),
    ]]
    for i in range(0, len(edit_buttons), 2):
        keyboard.append(edit_buttons[i : i + 2])
    if risk["circuit_breaker"]:
        keyboard.append([InlineKeyboardButton("🔓 Reset Circuit Breaker", callback_data="reset_cb")])
    keyboard.append([
        InlineKeyboardButton("🔄 Làm mới", callback_data="cfg_refresh"),
        InlineKeyboardButton("❌ Đóng", callback_data="cfg_close"),
    ])

    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_editor_view(
    draft: dict,
    is_new: bool = False,
    warnings: list[str] | None = None,
    quick_mode: str | None = None,
):
    symbol = draft["symbol"]
    mkt_price = get_market_price(symbol)

    buy_diff = ((draft["buy_price"] - mkt_price) / mkt_price) * 100 if mkt_price else 0.0
    sell_diff = ((draft["sell_price"] - draft["buy_price"]) / draft["buy_price"]) * 100 if draft["buy_price"] else 0.0
    sl_price = get_effective_sl_price(draft)

    in_cd, rem_min = is_in_cooldown(draft)
    if in_cd:
        status_text = f"⏳ Cooldown còn {rem_min} phút"
    else:
        status_text = "🟢 Bật tự động" if draft["active"] else "⏸️ Tạm dừng"

    warn_block = ""
    if warnings:
        warn_lines = "\n".join(f"⚠️ {w}" for w in warnings)
        warn_block = f"\n\n<b>Cảnh báo cấu hình:</b>\n{warn_lines}"

    text = (
        f"⚙️ <b>THIẾT LẬP: <code>{symbol}</code></b> | Giá: <code>{mkt_price}</code>\n\n"
        f"├ <b>Mua (Entry):</b> <code>{draft['buy_price']}</code> <i>({buy_diff:+.2f}%)</i>\n"
        f"├ <b>Bán (TP):</b> <code>{draft['sell_price']}</code> <i>(Lãi {sell_diff:+.2f}%)</i>\n"
        f"├ <b>Cắt lỗ (SL):</b> <code>{sl_price}</code> <i>(-{draft['sl_percent']}%)</i>\n"
        f"├ <b>Vốn:</b> <code>{draft['amount']} USDT</code> | <b>Trạng thái:</b> {status_text}\n"
        f"├ <b>Trượt giá / Cooldown:</b> <code>±{draft.get('max_slippage_pct', 0.5)}%</code> / <code>{draft.get('cooldown_minutes', 30)}p</code>\n"
        f"└ <b>Dời SL / Chốt 1:</b> <code>+{draft.get('breakeven_trigger_pct', 3.5)}%</code> / "
        f"<code>+{draft.get('partial_tp_pct', 3.5)}% ({draft.get('partial_tp_ratio', 50)}%)</code>"
        f"{warn_block}"
    )

    keyboard = []

    if quick_mode == "buy_price":
        keyboard.append([
            InlineKeyboardButton("-1%", callback_data="qbuy:-1"),
            InlineKeyboardButton("-2%", callback_data="qbuy:-2"),
            InlineKeyboardButton("-5%", callback_data="qbuy:-5"),
            InlineKeyboardButton("✍️ Gõ", callback_data="prompt:buy_price"),
        ])
    elif quick_mode == "sell_price":
        keyboard.append([
            InlineKeyboardButton("+2%", callback_data="qsell:2"),
            InlineKeyboardButton("+5%", callback_data="qsell:5"),
            InlineKeyboardButton("+10%", callback_data="qsell:10"),
            InlineKeyboardButton("✍️ Gõ", callback_data="prompt:sell_price"),
        ])

    if is_new:
        keyboard.append([
            InlineKeyboardButton("BTC", callback_data="set_sym:BTCUSDT"),
            InlineKeyboardButton("ETH", callback_data="set_sym:ETHUSDT"),
            InlineKeyboardButton("SOL", callback_data="set_sym:SOLUSDT"),
            InlineKeyboardButton("🔍 Mã khác", callback_data="prompt:symbol"),
        ])

    keyboard.extend([
        [
            InlineKeyboardButton("📉 Sửa Giá Mua", callback_data="quick:buy_price"),
            InlineKeyboardButton("📈 Sửa Giá Bán", callback_data="quick:sell_price"),
        ],
        [
            InlineKeyboardButton("💵 Sửa Vốn", callback_data="prompt:amount"),
            InlineKeyboardButton("🛡️ Sửa SL (%)", callback_data="prompt:sl_percent"),
        ],
        [
            InlineKeyboardButton("🎯 Dời SL hòa vốn", callback_data="prompt:breakeven_trigger_pct"),
            InlineKeyboardButton("✂️ Chốt lời 1 phần", callback_data="prompt:partial_tp_pct"),
        ],
        [
            InlineKeyboardButton("🌊 Trượt giá (%)", callback_data="prompt:max_slippage_pct"),
            InlineKeyboardButton("⏳ Cooldown (p)", callback_data="prompt:cooldown_minutes"),
        ],
        [
            InlineKeyboardButton("⏯️ Bật / Tắt", callback_data="toggle_active"),
            InlineKeyboardButton("🗑️ Xóa cặp", callback_data="delete_pair"),
        ],
    ])

    if in_cd:
        keyboard.append([
            InlineKeyboardButton("🔓 Gỡ Cooldown ngay", callback_data="clear_cooldown")
        ])

    if warnings:
        keyboard.append([
            InlineKeyboardButton("⬅️ Quay lại", callback_data="cfg_back"),
            InlineKeyboardButton("⚠️ VẪN LƯU", callback_data="cfg_force_save"),
        ])
    else:
        keyboard.append([
            InlineKeyboardButton("⬅️ Quay lại", callback_data="cfg_back"),
            InlineKeyboardButton("✅ LƯU CẤU HÌNH", callback_data="cfg_save"),
        ])

    return text, InlineKeyboardMarkup(keyboard)


# =====================================================================
# 5. XỬ LÝ SỰ KIỆN & TƯƠNG TÁC (HANDLERS)
# =====================================================================
async def cmd_price_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["quick_mode"] = None
    user_id = update.effective_user.id
    text, markup = build_dashboard_view(user_id)
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")


async def cmd_session_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Lệnh /thongke để xem nhanh PnL phiên chạy & từng cặp."""
    user_id = update.effective_user.id
    text, markup = build_session_stats_view(user_id)
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")


async def cmd_sim_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Dùng: <code>/sim_price BTCUSDT 64800</code> hoặc <code>/sim_price reset</code>",
            parse_mode="HTML",
        )
        return

    if args[0].lower() == "reset":
        MOCK_PRICES.update({"BTCUSDT": 66240.5, "ETHUSDT": 3250.0, "SOLUSDT": 148.2})
        await update.message.reply_text("✅ Đã reset giá giả lập về mặc định.")
        return

    if len(args) < 2:
        await update.message.reply_text("⚠️ Thiếu giá. VD: <code>/sim_price BTCUSDT 64800</code>", parse_mode="HTML")
        return

    sym = args[0].upper()
    try:
        price = float(args[1])
        if price <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("⚠️ Giá không hợp lệ.")
        return

    MOCK_PRICES[sym] = price
    await update.message.reply_text(
        f"💹 Đã cập nhật giá giả lập <code>{sym}</code> = <code>{price}</code>",
        parse_mode="HTML",
    )


async def handle_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data

    if data in ("cfg_stats", "stats_refresh"):
        context.user_data["quick_mode"] = None
        text, markup = build_session_stats_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data.startswith("quick:"):
        mode = data.split(":")[1]
        cur_mode = context.user_data.get("quick_mode")
        context.user_data["quick_mode"] = None if cur_mode == mode else mode
        text, markup = build_editor_view(
            context.user_data["draft"],
            is_new=context.user_data.get("is_new", False),
            quick_mode=context.user_data["quick_mode"],
        )
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data.startswith("qbuy:"):
        pct = float(data.split(":")[1])
        draft = context.user_data["draft"]
        mkt = get_market_price(draft["symbol"])
        draft["buy_price"] = round(mkt * (1 + pct / 100), 6)
        context.user_data["quick_mode"] = None
        text, markup = build_editor_view(draft, is_new=context.user_data.get("is_new", False))
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data.startswith("qsell:"):
        pct = float(data.split(":")[1])
        draft = context.user_data["draft"]
        draft["sell_price"] = round(draft["buy_price"] * (1 + pct / 100), 6)
        context.user_data["quick_mode"] = None
        text, markup = build_editor_view(draft, is_new=context.user_data.get("is_new", False))
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data == "cfg_close":
        context.user_data["quick_mode"] = None
        await query.message.delete()
        return

    if data in ("cfg_back", "cfg_refresh"):
        context.user_data["quick_mode"] = None
        text, markup = build_dashboard_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data == "reset_cb":
        risk = get_risk_state(user_id)
        risk["consecutive_sl"] = 0
        risk["circuit_breaker"] = False
        await query.answer("🔓 Đã reset Circuit Breaker!", show_alert=False)
        text, markup = build_dashboard_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data == "cfg_add_new":
        context.user_data["quick_mode"] = None
        context.user_data["draft"] = default_draft("BTCUSDT")
        context.user_data["is_new"] = True
        context.user_data["card_msg_id"] = query.message.message_id
        text, markup = build_editor_view(context.user_data["draft"], is_new=True)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data.startswith("cfg_edit:"):
        context.user_data["quick_mode"] = None
        symbol = data.split(":")[1]
        existing = USER_CONFIGS.get(user_id, {}).get(symbol)
        if not existing:
            return
        draft = default_draft(symbol)
        draft.update(existing)
        context.user_data["draft"] = draft
        context.user_data["is_new"] = False
        context.user_data["card_msg_id"] = query.message.message_id
        text, markup = build_editor_view(draft, is_new=False)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data.startswith("set_sym:"):
        context.user_data["quick_mode"] = None
        symbol = data.split(":")[1]
        draft = default_draft(symbol)
        draft["amount"] = context.user_data["draft"].get("amount", 100.0)
        draft["sl_percent"] = context.user_data["draft"].get("sl_percent", 5.0)
        draft["active"] = context.user_data["draft"].get("active", True)
        context.user_data["draft"] = draft
        text, markup = build_editor_view(draft, is_new=True)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data == "toggle_active":
        draft = context.user_data["draft"]
        risk = get_risk_state(user_id)
        if not draft["active"]:
            in_cd, rem_min = is_in_cooldown(draft)
            if in_cd:
                await query.answer(f"⏳ Đang cooldown SL ({rem_min} phút)!", show_alert=True)
                return
            if risk["circuit_breaker"]:
                await query.answer("🚨 Circuit Breaker đang bật! Hãy reset trước.", show_alert=True)
                return
        draft["active"] = not draft["active"]
        text, markup = build_editor_view(
            draft,
            is_new=context.user_data.get("is_new", False),
            quick_mode=context.user_data.get("quick_mode"),
        )
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data == "clear_cooldown":
        draft = context.user_data["draft"]
        draft["cooldown_until"] = 0
        await query.answer("🔓 Đã gỡ cooldown cho cặp này!", show_alert=False)
        text, markup = build_editor_view(
            draft,
            is_new=context.user_data.get("is_new", False),
            quick_mode=context.user_data.get("quick_mode"),
        )
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data == "delete_pair":
        context.user_data["quick_mode"] = None
        symbol = context.user_data["draft"]["symbol"]
        if user_id in USER_CONFIGS and symbol in USER_CONFIGS[user_id]:
            del USER_CONFIGS[user_id][symbol]
        text, markup = build_dashboard_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data in ("cfg_save", "cfg_force_save"):
        draft = context.user_data["draft"]
        mkt = get_market_price(draft["symbol"])
        warnings = validate_draft_risk(draft, mkt)

        if warnings and data == "cfg_save":
            text, markup = build_editor_view(
                draft,
                is_new=context.user_data.get("is_new", False),
                warnings=warnings,
                quick_mode=context.user_data.get("quick_mode"),
            )
            await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
            return

        context.user_data["quick_mode"] = None
        if draft.get("order_state") == "IDLE":
            draft["breakeven_moved"] = False
            draft["partial_tp_done"] = False
            draft["filled_qty"] = 0.0
            draft["avg_entry_price"] = 0.0
            draft["cost_basis_usdt"] = 0.0

        USER_CONFIGS.setdefault(user_id, {})[draft["symbol"]] = draft.copy()
        await query.answer(f"✅ Đã lưu cấu hình {draft['symbol']}!", show_alert=False)
        text, markup = build_dashboard_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data.startswith("prompt:"):
        context.user_data["quick_mode"] = None
        field = data.split(":")[1]
        context.user_data["editing_field"] = field
        draft = context.user_data["draft"]
        mkt = get_market_price(draft["symbol"])

        prompts = {
            "symbol": "✍️ Nhập <b>mã cặp coin</b> (VD: <code>TONUSDT</code>):",
            "buy_price": (
                f"📉 Nhập <b>Giá Mua</b> cho <code>{draft['symbol']}</code> (Hiện tại: <code>{mkt}</code>):\n"
                "<i>Nhập số (VD: 64500) hoặc % so với giá thị trường (VD: -2%)</i>"
            ),
            "sell_price": (
                f"📈 Nhập <b>Giá Bán</b> cho <code>{draft['symbol']}</code> (Giá mua: <code>{draft['buy_price']}</code>):\n"
                "<i>Nhập số hoặc % lãi kỳ vọng (VD: +5%)</i>"
            ),
            "amount": "💵 Nhập <b>Số vốn (USDT)</b> cho mỗi lệnh (VD: <code>100</code>):",
            "sl_percent": "🛡️ Nhập <b>Phần trăm cắt lỗ (%)</b> (VD: <code>5</code> cho -5%):",
            "breakeven_trigger_pct": (
                "🎯 Nhập <b>% lãi để dời SL về hòa vốn</b> (VD: <code>3.5</code>, nhập <code>0</code> để tắt):"
            ),
            "partial_tp_pct": (
                "✂️ Nhập <b>% lãi chốt lời từng phần</b> và <b>% khối lượng</b> theo cú pháp <code>%LÃI:%TỶ_LỆ</code>\n"
                "<i>VD: <code>3.5:50</code> (chốt 50% khi lãi +3.5%), hoặc nhập <code>0</code> để tắt.</i>"
            ),
            "max_slippage_pct": "🌊 Nhập <b>Độ trượt giá tối đa (%)</b> (VD: <code>0.5</code>):",
            "cooldown_minutes": "⏳ Nhập <b>Thời gian nghỉ sau khi cắt lỗ (phút)</b> (VD: <code>30</code>):",
        }
        prompt_msg = await query.message.reply_text(
            prompts[field], reply_markup=ForceReply(selective=True), parse_mode="HTML"
        )
        context.user_data["prompt_msg_id"] = prompt_msg.message_id


async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    field = context.user_data.get("editing_field")
    if not field:
        return

    raw_text = update.message.text.strip().upper()
    draft = context.user_data["draft"]
    mkt = get_market_price(draft["symbol"])

    try:
        if field == "symbol":
            new_draft = default_draft(raw_text)
            new_draft["amount"] = draft.get("amount", 100.0)
            new_draft["sl_percent"] = draft.get("sl_percent", 5.0)
            new_draft["active"] = draft.get("active", True)
            context.user_data["draft"] = new_draft
            draft = new_draft

        elif field == "buy_price":
            if raw_text.endswith("%"):
                pct = float(raw_text.replace("%", ""))
                draft["buy_price"] = round(mkt * (1 + pct / 100), 6)
            else:
                val = float(raw_text)
                if val <= 0:
                    raise ValueError
                draft["buy_price"] = val

        elif field == "sell_price":
            if raw_text.endswith("%"):
                pct = float(raw_text.replace("%", ""))
                draft["sell_price"] = round(draft["buy_price"] * (1 + pct / 100), 6)
            else:
                val = float(raw_text)
                if val <= 0:
                    raise ValueError
                draft["sell_price"] = val

        elif field == "amount":
            val = float(raw_text)
            if val <= 0:
                raise ValueError
            draft["amount"] = val

        elif field == "sl_percent":
            val = abs(float(raw_text.replace("%", "")))
            if val <= 0 or val > 90:
                raise ValueError
            draft["sl_percent"] = val

        elif field == "breakeven_trigger_pct":
            val = max(0.0, float(raw_text.replace("%", "")))
            draft["breakeven_trigger_pct"] = val

        elif field == "partial_tp_pct":
            if raw_text in ("0", "OFF", "TẮT"):
                draft["partial_tp_pct"] = 0.0
                draft["partial_tp_ratio"] = 0.0
            elif ":" in raw_text:
                tp_str, ratio_str = raw_text.split(":", 1)
                tp_val = max(0.0, float(tp_str.replace("%", "")))
                ratio_val = float(ratio_str.replace("%", ""))
                if not (0 <= ratio_val <= 100):
                    raise ValueError
                draft["partial_tp_pct"] = tp_val
                draft["partial_tp_ratio"] = ratio_val
            else:
                tp_val = max(0.0, float(raw_text.replace("%", "")))
                draft["partial_tp_pct"] = tp_val
                if tp_val > 0 and draft.get("partial_tp_ratio", 0) <= 0:
                    draft["partial_tp_ratio"] = 50.0

        elif field == "max_slippage_pct":
            val = abs(float(raw_text.replace("%", "")))
            if val > 20:
                raise ValueError
            draft["max_slippage_pct"] = val

        elif field == "cooldown_minutes":
            val = int(float(raw_text))
            if val < 0:
                raise ValueError
            draft["cooldown_minutes"] = val

    except ValueError:
        await update.message.reply_text("⚠️ Giá trị không hợp lệ. Vui lòng nhập lại đúng định dạng!")
        return

    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
        if "prompt_msg_id" in context.user_data:
            await context.bot.delete_message(chat_id, context.user_data["prompt_msg_id"])
    except Exception:
        pass

    context.user_data["editing_field"] = None
    context.user_data["quick_mode"] = None
    warnings = validate_draft_risk(draft, get_market_price(draft["symbol"]))
    text, markup = build_editor_view(
        draft, is_new=context.user_data.get("is_new", False), warnings=warnings
    )
    await context.bot.edit_message_text(
        chat_id=chat_id,
        message_id=context.user_data["card_msg_id"],
        text=text,
        reply_markup=markup,
        parse_mode="HTML",
    )


async def on_post_init(application: Application):
    await SESSION_TRACKER.start_session()
    await SESSION_TRACKER.log_event(
        "BOT_STARTED", payload={"session_id": SESSION_TRACKER.session_id}
    )


async def on_post_shutdown(application: Application):
    await SESSION_TRACKER.log_event("BOT_STOPPED")
    await SESSION_TRACKER.end_session(status="STOPPED")



def main():
    TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

    if not TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN")

    if ":" not in TOKEN:
        raise RuntimeError("Invalid Telegram token format")

    bot_id, secret = TOKEN.split(":", 1)

    if not bot_id.isdigit() or not secret:
        raise RuntimeError("Invalid Telegram token")

    logging.info("Telegram token loaded")

    app = (
        Application.builder()
        .token(TOKEN)
        .post_init(on_post_init)
        .post_shutdown(on_post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_price_menu))
    app.add_handler(CommandHandler("caigia", cmd_price_menu))
    app.add_handler(CommandHandler("thongke", cmd_session_stats))
    app.add_handler(CommandHandler("sim_price", cmd_sim_price))

    app.add_handler(
        MessageHandler(
            filters.Regex("^🎯 Cài giá$"),
            cmd_price_menu
        )
    )

    app.add_handler(CallbackQueryHandler(handle_callbacks))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_text_input
        )
    )

    if app.job_queue:
        app.job_queue.run_repeating(
            engine_loop,
            interval=ENGINE_INTERVAL_SEC,
            first=2,
            name="simulation_engine"
        )
    else:
        logging.warning("JobQueue chưa được cài")

    logging.info("Bot simulation started")

    app.run_polling()


if __name__ == "__main__":
    main()

