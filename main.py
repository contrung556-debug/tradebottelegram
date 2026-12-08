import logging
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
# 1. DỮ LIỆU GIẢ LẬP (Thay thế bằng Database / MEXC API của bạn)
# =====================================================================
USER_CONFIGS = {
    # user_id: { "BTCUSDT": {...}, "ETHUSDT": {...} }
}

def get_market_price(symbol: str) -> float:
    """Giả lập lấy giá thị trường từ MEXC"""
    mock_prices = {
        "BTCUSDT": 66240.5,
        "ETHUSDT": 3250.0,
        "SOLUSDT": 148.2,
    }
    return mock_prices.get(symbol.upper(), 100.0)


# =====================================================================
# 2. HÀM RENDER GIAO DIỆN (UI BUILDERS)
# =====================================================================
def build_dashboard_view(user_id: int):
    """Tạo nội dung & bàn phím cho Màn hình chính '🎯 Cài giá'"""
    configs = USER_CONFIGS.get(user_id, {})
    
    if not configs:
        text = (
            "🎯 <b>QUẢN LÝ CẤU HÌNH GIÁ (MEXC)</b>\n"
            "Trạng thái: ⚪ Chưa có dữ liệu\n\n"
            "<i>Chưa có cấu hình giao dịch nào. Bấm nút bên dưới để thêm mới.</i>"
        )
        keyboard = [
            [InlineKeyboardButton("➕ Thêm cặp mới", callback_data="cfg_add_new")],
            [InlineKeyboardButton("❌ Đóng", callback_data="cfg_close")],
        ]
        return text, InlineKeyboardMarkup(keyboard)

    lines = [
        "🎯 <b>QUẢN LÝ CẤU HÌNH GIÁ (MEXC)</b>",
        f"Tổng số cặp đang theo dõi: <code>{len(configs)}</code>\n",
    ]
    
    edit_buttons = []
    for idx, (symbol, data) in enumerate(configs.items(), start=1):
        status_icon = "🟢" if data["active"] else "⏸️"
        lines.append(
            f"<b>{idx}. {symbol}</b> {status_icon}\n"
            f"• Mua: <code>{data['buy_price']}</code> | Bán: <code>{data['sell_price']}</code>\n"
            f"• Vốn: <code>{data['amount']} USDT</code> | SL: <code>{data['sl_percent']}%</code>\n"
        )
        edit_buttons.append(
            InlineKeyboardButton(f"✏️ Sửa {symbol}", callback_data=f"cfg_edit:{symbol}")
        )

    # Chia nút sửa thành từng hàng 2 cột cho gọn trên mobile
    keyboard = [[InlineKeyboardButton("➕ Thêm cặp mới", callback_data="cfg_add_new")]]
    for i in range(0, len(edit_buttons), 2):
        keyboard.append(edit_buttons[i : i + 2])
    keyboard.append([
        InlineKeyboardButton("🔄 Làm mới", callback_data="cfg_refresh"),
        InlineKeyboardButton("❌ Đóng", callback_data="cfg_close"),
    ])

    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


def build_editor_view(draft: dict, is_new: bool = False):
    """Tạo nội dung & bàn phím cho Thẻ Thêm / Sửa chi tiết"""
    symbol = draft["symbol"]
    mkt_price = get_market_price(symbol)
    
    buy_diff = ((draft["buy_price"] - mkt_price) / mkt_price) * 100
    sell_diff = ((draft["sell_price"] - draft["buy_price"]) / draft["buy_price"]) * 100
    sl_price = round(draft["buy_price"] * (1 - draft["sl_percent"] / 100), 4)
    status_text = "🟢 Bật tự động" if draft["active"] else "⏸️ Tạm dừng"

    text = (
        f"⚙️ <b>THIẾT LẬP GIAO DỊCH: <code>{symbol}</code></b>\n"
        f"<i>Giá thị trường hiện tại: <code>{mkt_price} USDT</code></i>\n\n"
        f"├ <b>Giá Mua (Entry):</b> <code>{draft['buy_price']}</code> <i>({buy_diff:+.2f}%)</i>\n"
        f"├ <b>Giá Bán (TP):</b> <code>{draft['sell_price']}</code> <i>(Lãi {sell_diff:+.2f}%)</i>\n"
        f"├ <b>Cắt lỗ (SL):</b> <code>{sl_price}</code> <i>(-{draft['sl_percent']}%)</i>\n"
        f"├ <b>Số vốn (Amount):</b> <code>{draft['amount']} USDT</code>\n"
        f"└ <b>Trạng thái:</b> {status_text}"
    )

    keyboard = []
    # Nếu đang tạo mới, hiện hàng chọn nhanh cặp coin phổ biến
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
            InlineKeyboardButton("⏯️ Bật / Tắt", callback_data="toggle_active"),
            InlineKeyboardButton("🗑️ Xóa cặp", callback_data="delete_pair"),
        ],
        [
            InlineKeyboardButton("⬅️ Quay lại", callback_data="cfg_back"),
            InlineKeyboardButton("✅ LƯU CẤU HÌNH", callback_data="cfg_save"),
        ],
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

    # 1. Đóng menu
    if data == "cfg_close":
        await query.message.delete()
        return

    # 2. Quay lại / Làm mới Dashboard
    if data in ("cfg_back", "cfg_refresh"):
        text, markup = build_dashboard_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    # 3. Thêm cặp mới -> Khởi tạo bản nháp (draft) mặc định
    if data == "cfg_add_new":
        mkt = get_market_price("BTCUSDT")
        context.user_data["draft"] = {
            "symbol": "BTCUSDT",
            "buy_price": round(mkt * 0.98, 2),   # Mặc định thấp hơn 2%
            "sell_price": round(mkt * 1.05, 2),  # Mặc định cao hơn 5%
            "sl_percent": 5.0,
            "amount": 100.0,
            "active": True,
        }
        context.user_data["is_new"] = True
        context.user_data["card_msg_id"] = query.message.message_id
        text, markup = build_editor_view(context.user_data["draft"], is_new=True)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    # 4. Sửa cặp đã có
    if data.startswith("cfg_edit:"):
        symbol = data.split(":")[1]
        existing = USER_CONFIGS.get(user_id, {}).get(symbol)
        if not existing:
            return
        context.user_data["draft"] = existing.copy()
        context.user_data["is_new"] = False
        context.user_data["card_msg_id"] = query.message.message_id
        text, markup = build_editor_view(context.user_data["draft"], is_new=False)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    # 5. Chọn nhanh đồng coin trên thẻ tạo mới
    if data.startswith("set_sym:"):
        symbol = data.split(":")[1]
        mkt = get_market_price(symbol)
        draft = context.user_data["draft"]
        draft["symbol"] = symbol
        draft["buy_price"] = round(mkt * 0.98, 4)
        draft["sell_price"] = round(mkt * 1.05, 4)
        text, markup = build_editor_view(draft, is_new=True)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    # 6. Bật / Tắt trạng thái
    if data == "toggle_active":
        draft = context.user_data["draft"]
        draft["active"] = not draft["active"]
        text, markup = build_editor_view(draft, is_new=context.user_data.get("is_new", False))
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    # 7. Xóa cặp
    if data == "delete_pair":
        symbol = context.user_data["draft"]["symbol"]
        if user_id in USER_CONFIGS and symbol in USER_CONFIGS[user_id]:
            del USER_CONFIGS[user_id][symbol]
        text, markup = build_dashboard_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    # 8. Lưu cấu hình
    if data == "cfg_save":
        draft = context.user_data["draft"]
        USER_CONFIGS.setdefault(user_id, {})[draft["symbol"]] = draft.copy()
        await query.answer(f"✅ Đã lưu cấu hình {draft['symbol']}!", show_alert=False)
        text, markup = build_dashboard_view(user_id)
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
        return

    # 9. Kích hoạt nhập liệu từng trường (ForceReply)
    if data.startswith("prompt:"):
        field = data.split(":")[1]
        context.user_data["editing_field"] = field
        draft = context.user_data["draft"]
        mkt = get_market_price(draft["symbol"])

        prompts = {
            "symbol": "✍️ Nhập <b>mã cặp coin</b> (VD: <code>TONUSDT</code>):",
            "buy_price": f"📉 Nhập <b>Giá Mua</b> cho <code>{draft['symbol']}</code> (Hiện tại: <code>{mkt}</code>):\n<i>Mẹo: Nhập số (VD: 64500) hoặc % so với giá thị trường (VD: -2%)</i>",
            "sell_price": f"📈 Nhập <b>Giá Bán</b> cho <code>{draft['symbol']}</code> (Giá mua: <code>{draft['buy_price']}</code>):\n<i>Mẹo: Nhập số hoặc % lãi kỳ vọng (VD: +5%)</i>",
            "amount": "💵 Nhập <b>Số vốn (USDT)</b> cho mỗi lệnh (VD: <code>100</code>):",
            "sl_percent": "🛡️ Nhập <b>Phần trăm cắt lỗ (%)</b> (VD: <code>5</code> cho -5%):",
        }
        prompt_msg = await query.message.reply_text(
            prompts[field], reply_markup=ForceReply(selective=True), parse_mode="HTML"
        )
        context.user_data["prompt_msg_id"] = prompt_msg.message_id


async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Nhận giá trị người dùng nhập, dọn dẹp tin nhắn và cập nhật lại Thẻ"""
    field = context.user_data.get("editing_field")
    if not field:
        return  # Bỏ qua nếu không nằm trong luồng sửa giá

    raw_text = update.message.text.strip().upper()
    draft = context.user_data["draft"]
    mkt = get_market_price(draft["symbol"])

    try:
        if field == "symbol":
            draft["symbol"] = raw_text
            new_mkt = get_market_price(raw_text)
            draft["buy_price"] = round(new_mkt * 0.98, 4)
            draft["sell_price"] = round(new_mkt * 1.05, 4)

        elif field == "buy_price":
            if raw_text.endswith("%"):
                pct = float(raw_text.replace("%", ""))
                draft["buy_price"] = round(mkt * (1 + pct / 100), 4)
            else:
                draft["buy_price"] = float(raw_text)

        elif field == "sell_price":
            if raw_text.endswith("%"):
                pct = float(raw_text.replace("%", ""))
                draft["sell_price"] = round(draft["buy_price"] * (1 + pct / 100), 4)
            else:
                draft["sell_price"] = float(raw_text)

        elif field == "amount":
            draft["amount"] = float(raw_text)

        elif field == "sl_percent":
            draft["sl_percent"] = abs(float(raw_text.replace("%", "")))

    except ValueError:
        err = await update.message.reply_text("⚠️ Định dạng số không hợp lệ. Vui lòng nhập lại!")
        return

    # Dọn dẹp tin nhắn nhắc & tin nhắn người dùng vừa gõ để khung chat sạch sẽ
    chat_id = update.effective_chat.id
    try:
        await update.message.delete()
        if "prompt_msg_id" in context.user_data:
            await context.bot.delete_message(chat_id, context.user_data["prompt_msg_id"])
    except Exception:
        pass  # Bỏ qua nếu bot không có quyền xóa tin nhắn trong group

    # Cập nhật trực tiếp lên Thẻ điều khiển ban đầu
    context.user_data["editing_field"] = None
    text, markup = build_editor_view(draft, is_new=context.user_data.get("is_new", False))
    await context.bot.edit_message_text(
        chat_id=chat_id,
        message_id=context.user_data["card_msg_id"],
        text=text,
        reply_markup=markup,
        parse_mode="HTML",
    )


def main():
    import os

    TOKEN = (
    os.getenv("TELEGRAM_BOT_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_TOKEN")
    or os.getenv("TOKEN")
)
    app = Application.builder().token(TOKEN).build()

    # Lắng nghe lệnh /caigia hoặc nút ReplyKeyboard "🎯 Cài giá"
    app.add_handler(CommandHandler("caigia", cmd_price_menu))
    app.add_handler(MessageHandler(filters.Regex("^🎯 Cài giá$"), cmd_price_menu))

    # Lắng nghe toàn bộ nút bấm Inline và tin nhắn nhập liệu
    app.add_handler(CallbackQueryHandler(handle_callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_input))

    print("Bot đang chạy...")
    app.run_polling()


if __name__ == "__main__":
    main()
