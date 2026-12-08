import logging
import os
import time
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ForceReply
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# Cấu hình log
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)

# =====================================================================
# 1. CẤU HÌNH RỦI RO & DỮ LIỆU GIẢ LẬP
# =====================================================================
MAX_CONSECUTIVE_SL = 3          # Circuit Breaker: thua liên tiếp N lệnh thì tạm dừng auto
DEFAULT_SLIPPAGE_PCT = 0.5      # Chống trượt giá tối đa (%)
DEFAULT_COOLDOWN_MIN = 30       # Thời gian nghỉ sau khi chạm SL (phút)
DEFAULT_BE_TRIGGER_PCT = 3.5    # Lãi đạt bao nhiêu % thì dời SL về hòa vốn
DEFAULT_PARTIAL_TP_PCT = 3.5    # Mốc chốt lời từng phần (%)
DEFAULT_PARTIAL_RATIO = 50.0    # Tỷ lệ chốt lời từng phần (%)

USER_CONFIGS = {
    # user_id: { "BTCUSDT": {...} }
}

USER_RISK_STATE = {
    # user_id: { "consecutive_sl": 0, "circuit_breaker": False }
}


def get_risk_state(user_id: int) -> dict:
    return USER_RISK_STATE.setdefault(
        user_id, {"consecutive_sl": 0, "circuit_breaker": False}
    )


def get_market_price(symbol: str) -> float:
    """Giả lập lấy giá thị trường từ MEXC"""
    mock_prices = {
        "BTCUSDT": 66240.5,
        "ETHUSDT": 3250.0,
        "SOLUSDT": 148.2,
    }
    return mock_prices.get(symbol.upper(), 100.0)


def is_in_cooldown(draft: dict) -> tuple[bool, int]:
    """Kiểm tra cặp coin có đang bị khóa do cooldown sau SL không. Trả về (đang_khóa, số_phút_còn_lại)"""
    until_ts = draft.get("cooldown_until", 0)
    now = time.time()
    if until_ts > now:
        rem_min = max(1, int((until_ts - now + 59) // 60))
        return True, rem_min
    return False, 0


def validate_draft_risk(draft: dict, mkt_price: float) -> list[str]:
    """Kiểm tra tính hợp lý & độ lệch giá của cấu hình trước khi lưu"""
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

    # Cảnh báo nếu Entry lệch quá xa giá thị trường (> 15%)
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
        # --- Logic mở rộng ---
        "order_state": "IDLE",          # IDLE | PENDING_BUY | IN_POSITION | CLOSING
        "filled_qty": 0.0,              # Khối lượng thực tế đã khớp (hỗ trợ partial fill)
        "avg_entry_price": 0.0,         # Giá khớp trung bình thực tế
        "max_slippage_pct": DEFAULT_SLIPPAGE_PCT,
        "cooldown_minutes": DEFAULT_COOLDOWN_MIN,
        "cooldown_until": 0,            # Timestamp hết cooldown
        "breakeven_trigger_pct": DEFAULT_BE_TRIGGER_PCT,
        "breakeven_moved": False,       # Đã dời SL về hòa vốn chưa
        "partial_tp_pct": DEFAULT_PARTIAL_TP_PCT,
        "partial_tp_ratio": DEFAULT_PARTIAL_RATIO,
        "partial_tp_done": False,
    }


# =====================================================================
# 2. HÀM RENDER GIAO DIỆN (UI BUILDERS)
# =====================================================================
def build_dashboard_view(user_id: int):
    """Tạo nội dung & bàn phím cho Màn hình chính '🎯 Cài giá'"""
    configs = USER_CONFIGS.get(user_id, {})
    risk = get_risk_state(user_id)
    cb_badge = "🚨 Circuit Breaker BẬT" if risk["circuit_breaker"] else f"🛡️ SL thua liên tiếp: {risk['consecutive_sl']}/{MAX_CONSECUTIVE_SL}"

    if not configs:
        text = (
            "🎯 <b>QUẢN LÝ CẤU HÌNH GIÁ (MEXC)</b>\n"
            f"Trạng thái: ⚪ Chưa có dữ liệu | {cb_badge}\n\n"
            "<i>Chưa có cấu hình giao dịch nào. Bấm nút bên dưới để thêm mới.</i>"
        )
        keyboard = [
            [InlineKeyboardButton("➕ Thêm cặp mới", callback_data="cfg_add_new")],
            [InlineKeyboardButton("❌ Đóng", callback_data="cfg_close")],
        ]
        return text, InlineKeyboardMarkup(keyboard)

    lines = [
        "🎯 <b>QUẢN LÝ CẤU HÌNH GIÁ (MEXC)</b>",
        f"Tổng số cặp: <code>{len(configs)}</code> | {cb_badge}\n",
    ]

    edit_buttons = []
    for idx, (symbol, data) in enumerate(configs.items(), start=1):
        in_cd, rem_min = is_in_cooldown(data)
        if in_cd:
            status_icon = f"⏳ ({rem_min}p)"
        else:
            status_icon = "🟢" if data["active"] else "⏸️"

        lines.append(
            f"<b>{idx}. {symbol}</b> {status_icon} [<code>{data.get('order_state', 'IDLE')}</code>]\n"
            f"• Mua: <code>{data['buy_price']}</code> | Bán: <code>{data['sell_price']}</code>\n"
            f"• Vốn: <code>{data['amount']} USDT</code> | SL: <code>{data['sl_percent']}%</code>\n"
            f"• BE: <code>+{data.get('breakeven_trigger_pct', 0)}%</code> | "
            f"TP1: <code>+{data.get('partial_tp_pct', 0)}% ({data.get('partial_tp_ratio', 0)}%)</code>\n"
        )
        edit_buttons.append(
            InlineKeyboardButton(f"✏️ Sửa {symbol}", callback_data=f"cfg_edit:{symbol}")
        )

    keyboard = [[InlineKeyboardButton("➕ Thêm cặp mới", callback_data="cfg_add_new")]]
    for i in range(0, len(edit_buttons), 2):
        keyboard.append(edit_buttons[i : i + 2])
    if risk["circuit_breaker"]:
        keyboard.append([InlineKeyboardButton("🔓 Reset Circuit Breaker", callback_data="reset_cb")])
    keyboard.append([
        InlineKeyboardButton("🔄 Làm mới", callback_data="cfg_refresh"),
        InlineKeyboardButton("❌ Đóng", callback_data="cfg_close"),
    ])

    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_editor_view(draft: dict, is_new: bool = False, warnings: list[str] | None = None):
    """Tạo nội dung & bàn phím cho Thẻ Thêm / Sửa chi tiết"""
    symbol = draft["symbol"]
    mkt_price = get_market_price(symbol)

    buy_diff = ((draft["buy_price"] - mkt_price) / mkt_price) * 100 if mkt_price else 0.0
    sell_diff = ((draft["sell_price"] - draft["buy_price"]) / draft["buy_price"]) * 100 if draft["buy_price"] else 0.0
    sl_price = round(draft["buy_price"] * (1 - draft["sl_percent"] / 100), 4)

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
        f"⚙️ <b>THIẾT LẬP GIAO DỊCH: <code>{symbol}</code></b>\n"
        f"<i>Giá thị trường hiện tại: <code>{mkt_price} USDT</code></i>\n\n"
        f"├ <b>Giá Mua (Entry):</b> <code>{draft['buy_price']}</code> <i>({buy_diff:+.2f}%)</i>\n"
        f"├ <b>Giá Bán (TP):</b> <code>{draft['sell_price']}</code> <i>(Lãi {sell_diff:+.2f}%)</i>\n"
        f"├ <b>Cắt lỗ (SL):</b> <code>{sl_price}</code> <i>(-{draft['sl_percent']}%)</i>\n"
        f"├ <b>Số vốn (Amount):</b> <code>{draft['amount']} USDT</code>\n"
        f"├ <b>Trạng thái:</b> {status_text} (<code>{draft.get('order_state', 'IDLE')}</code>)\n"
        f"├ <b>Trượt giá / Cooldown:</b> <code>±{draft.get('max_slippage_pct', 0.5)}%</code> / <code>{draft.get('cooldown_minutes', 30)}p</code>\n"
        f"└ <b>Dời SL hòa vốn / Chốt lời 1:</b> <code>+{draft.get('breakeven_trigger_pct', 3.5)}%</code> / "
        f"<code>+{draft.get('partial_tp_pct', 3.5)}% ({draft.get('partial_tp_ratio', 50)}%)</code>"
        f"{warn_block}"
    )

    keyboard = []
    if is_new:
        keyboard.append([
            InlineKeyboardButton("BTC", callback_data="set_sym:BTCUSDT"),
            InlineKeyboardButton("ETH", callback_data="set_sym:ETHUSDT"),
            InlineKeyboardButton("SOL", callback_data="set_sym:SOLUSDT"),
            InlineKeyboardButton("🔍 Mã khác", callback_data="prompt:symbol"),
        ])

    keyboard.extend([
        [
            InlineKeyboardButton("📉 Sửa Giá Mua", callback_data="prompt:buy_price"),
            InlineKeyboardButton("📈 Sửa Giá Bán", callback_data="prompt:sell_price"),
        ],
        [
            InlineKeyboardButton("💵 Sửa Vốn", callback_data="prompt:amount"),
            InlineKeyboardButton("🛡️ Sửa SL (%)", callback_data="prompt:sl_percent"),
        ],
        [
            InlineKeyboardButton("🎯 Dời SL hòa vốn", callback_data="prompt:breakeven_trigger_pct"),
            InlineKeyboardButton("✂️ Chốt lời từng phần", callback_data="prompt:partial_tp_pct"),
        ],
        [
            InlineKeyboardButton("🌊 Trượt giá tối đa", callback_data="prompt:max_slippage_pct"),
            InlineKeyboardButton("⏳ Cooldown SL (phút)", callback_data="prompt:cooldown_minutes"),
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
# 3. XỬ LÝ SỰ KIỆN & TƯƠNG TÁC (HANDLERS)
# =====================================================================
async def cmd_price_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mở màn hình chính khi bấm nút '🎯 Cài giá' hoặc gõ /caigia"""
    user_id = update.effective_user.id
    text, markup = build_dashboard_view(user_id)
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")


async def handle_callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Điều hướng toàn bộ nút bấm Inline"""
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data

    if data == "cfg_close":
        await query.message.delete()
        return

    if data in ("cfg_back", "cfg_refresh"):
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
        context.user_data["draft"] = default_draft("BTCUSDT")
        context.user_data["is_new"] = True
        context.user_data["card_msg_id"] = query.message.message_id
        text, markup = build_editor_view(context.user_data["draft"], is_new=True)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data.startswith("cfg_edit:"):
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
        text, markup = build_editor_view(draft, is_new=context.user_data.get("is_new", False))
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data == "clear_cooldown":
        draft = context.user_data["draft"]
        draft["cooldown_until"] = 0
        await query.answer("🔓 Đã gỡ cooldown cho cặp này!", show_alert=False)
        text, markup = build_editor_view(draft, is_new=context.user_data.get("is_new", False))
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data == "delete_pair":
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
                draft, is_new=context.user_data.get("is_new", False), warnings=warnings
            )
            await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
            return

        # Reset cờ vị thế nếu sửa lại mức giá cấu hình khi đang IDLE
        if draft.get("order_state") == "IDLE":
            draft["breakeven_moved"] = False
            draft["partial_tp_done"] = False
            draft["filled_qty"] = 0.0
            draft["avg_entry_price"] = 0.0

        USER_CONFIGS.setdefault(user_id, {})[draft["symbol"]] = draft.copy()
        await query.answer(f"✅ Đã lưu cấu hình {draft['symbol']}!", show_alert=False)
        text, markup = build_dashboard_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    if data.startswith("prompt:"):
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
    """Nhận giá trị người dùng nhập, dọn dẹp tin nhắn và cập nhật lại Thẻ"""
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


def main():
    TOKEN = (
        os.getenv("TELEGRAM_BOT_TOKEN")
        or os.getenv("BOT_TOKEN")
        or os.getenv("TELEGRAM_TOKEN")
        or os.getenv("TOKEN")
    )
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("caigia", cmd_price_menu))
    app.add_handler(MessageHandler(filters.Regex("^🎯 Cài giá$"), cmd_price_menu))

    app.add_handler(CallbackQueryHandler(handle_callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_input))

    print("Bot đang chạy...")
    app.run_polling()


if __name__ == "__main__":
    main()
