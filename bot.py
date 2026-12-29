import os
import json
import asyncio
import threading
import logging
import urllib.request
from flask import Flask, request, jsonify
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ============ 设置 ============
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
PORT = int(os.environ.get("PORT", 10000))
DATA_FILE = "bindings.json"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ============ 绑定存储 ============
# 格式: { "player_id": chat_id }
bindings = {}

def load_bindings():
    global bindings
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                bindings = json.load(f)
            logger.info(f"Loaded bindings: {len(bindings)}")
        except Exception as e:
            logger.error(f"Failed to load bindings: {e}")
            bindings = {}

def save_bindings():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(bindings, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Failed to save bindings: {e}")

# ============ Telegram Bot ============
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    args = context.args

    if args and args[0].startswith("player_"):
        player_id = args[0].replace("player_", "")
        bindings[player_id] = chat_id
        save_bindings()
        await update.message.reply_text(
            f"✅ Binding successful!\n"
            f"Your player ID: {player_id}\n"
            f"You will now receive kick/exit notifications."
        )
        logger.info(f"Bound player_id={player_id} -> chat_id={chat_id}")
    else:
        await update.message.reply_text(
            "👋 Hello! To bind your account, click the link inside the game script.\n"
            "Link format: https://t.me/your_bot?start=player_12345"
        )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 Help:\n"
        "• Click the link in game to bind\n"
        "• /status — check binding status\n"
        "• /unlink — unbind account"
    )

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    found = [pid for pid, cid in bindings.items() if cid == chat_id]
    if found:
        await update.message.reply_text(
            f"✅ Bound player IDs: {', '.join(found)}"
        )
    else:
        await update.message.reply_text(
            "❌ No bound accounts yet.\n"
            "Click the link in game to bind."
        )

async def unlink_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    to_remove = [pid for pid, cid in bindings.items() if cid == chat_id]
    for pid in to_remove:
        del bindings[pid]
    if to_remove:
        save_bindings()
        await update.message.reply_text(
            f"✅ Unbound {len(to_remove)} account(s)."
        )
    else:
        await update.message.reply_text("❌ Nothing to unbind.")

# ============ Flask 服务器 ============
app = Flask(__name__)

@app.route("/")
def home():
    return "Bot is running", 200

@app.route("/health")
def health():
    return "OK", 200

@app.route("/status", methods=["GET"])
def status():
    player_id = request.args.get("player_id", "")
    if not player_id:
        return jsonify({"error": "player_id required"}), 400
    return jsonify({"bound": player_id in bindings}), 200

@app.route("/event", methods=["POST"])
def event():
    data = request.get_json(silent=True) or {}
    player_id = str(data.get("player_id", ""))
    event_type = data.get("event", "unknown")
    game = data.get("game", "SPTS")

    if not player_id:
        return jsonify({"error": "player_id required"}), 400

    chat_id = bindings.get(player_id)
    if not chat_id:
        return jsonify({"error": "player not bound"}), 404

    text = f"🔔 Event in {game}\nType: {event_type}\nPlayer ID: {player_id}"
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = json.dumps({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        logger.info(f"Notification sent chat_id={chat_id} event={event_type}")
        return jsonify({"ok": True}), 200
    except Exception as e:
        logger.error(f"Failed to send notification: {e}")
        return jsonify({"error": str(e)}), 500

# ============ 启动 ============
def run_bot():
    """在独立线程中启动 Telegram 机器人（polling 模式）。"""
    if not TELEGRAM_TOKEN:
        logger.error("TELEGRAM_TOKEN is not set! Add it in Render Environment.")
        return

    # 关键修复：Python 3.14 不会自动为子线程创建事件循环
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    application = Application.builder().token(TELEGRAM_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("unlink", unlink_command))
    logger.info("Telegram bot started (polling)...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    load_bindings()
    bot_thread = threading.Thread(target=run_bot, daemon=True)
    bot_thread.start()
    logger.info(f"Flask server started on port {PORT}")
    app.run(host="0.0.0.0", port=PORT)
