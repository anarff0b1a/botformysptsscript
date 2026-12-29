import os
import json
import threading
import logging
from flask import Flask, request, jsonify
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ============ НАСТРОЙКИ ============
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
PORT = int(os.environ.get("PORT", 10000))
DATA_FILE = "bindings.json"  # файл для хранения player_id -> chat_id

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ============ ХРАНИЛИЩЕ ПРИВЯЗОК ============
# Формат: { "player_id": chat_id }
bindings = {}

def load_bindings():
    global bindings
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                bindings = json.load(f)
            logger.info(f"Загружено привязок: {len(bindings)}")
        except Exception as e:
            logger.error(f"Ошибка загрузки привязок: {e}")
            bindings = {}

def save_bindings():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(bindings, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Ошибка сохранения привязок: {e}")

# ============ TELEGRAM БОТ ============
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик /start. Поддерживает /start player_xxx для привязки."""
    chat_id = update.effective_chat.id
    args = context.args  # список аргументов после /start

    if args and args[0].startswith("player_"):
        player_id = args[0].replace("player_", "")
        bindings[player_id] = chat_id
        save_bindings()
        await update.message.reply_text(
            f"✅ Привязка успешна!\n"
            f"Твой игровой ID: {player_id}\n"
            f"Теперь ты будешь получать уведомления о кике/выходе."
        )
        logger.info(f"Привязан player_id={player_id} -> chat_id={chat_id}")
    else:
        await update.message.reply_text(
            "👋 Привет! Чтобы привязать аккаунт, нажми на ссылку внутри игрового скрипта.\n"
            "Ссылка имеет вид: https://t.me/твой_бот?start=player_12345"
        )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📖 Помощь:\n"
        "• Нажми на ссылку в игре — произойдёт привязка\n"
        "• /status — проверить статус привязки\n"
        "• /unlink — отвязать аккаунт"
    )

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    found = [pid for pid, cid in bindings.items() if cid == chat_id]
    if found:
        await update.message.reply_text(
            f"✅ Привязанные игровые ID: {', '.join(found)}"
        )
    else:
        await update.message.reply_text(
            "❌ У тебя пока нет привязанных аккаунтов.\n"
            "Нажми на ссылку в игре для привязки."
        )

async def unlink_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    to_remove = [pid for pid, cid in bindings.items() if cid == chat_id]
    for pid in to_remove:
        del bindings[pid]
    if to_remove:
        save_bindings()
        await update.message.reply_text(
            f"✅ Отвязано аккаунтов: {len(to_remove)}"
        )
    else:
        await update.message.reply_text("❌ Нечего отвязывать.")

# ============ FLASK СЕРВЕР (приём событий от Lua) ============
app = Flask(__name__)

@app.route("/")
def home():
    return "Bot is running", 200

@app.route("/health")
def health():
    return "OK", 200

@app.route("/status", methods=["GET"])
def status():
    """Проверка привязки: GET /status?player_id=xxx"""
    player_id = request.args.get("player_id", "")
    if not player_id:
        return jsonify({"error": "player_id required"}), 400
    return jsonify({"bound": player_id in bindings}), 200

@app.route("/event", methods=["POST"])
def event():
    """Приём события от Lua: POST /event
    Body: {"player_id": "123", "event": "kicked", "game": "SPTS"}
    """
    data = request.get_json(silent=True) or {}
    player_id = str(data.get("player_id", ""))
    event_type = data.get("event", "unknown")
    game = data.get("game", "SPTS")

    if not player_id:
        return jsonify({"error": "player_id required"}), 400

    chat_id = bindings.get(player_id)
    if not chat_id:
        return jsonify({"error": "player not bound"}), 404

    # Отправляем уведомление через Telegram Bot API
    text = f"🔔 Событие в игре {game}\nТип: {event_type}\nИгровой ID: {player_id}"
    try:
        import urllib.request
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
        logger.info(f"Уведомление отправлено chat_id={chat_id} event={event_type}")
        return jsonify({"ok": True}), 200
    except Exception as e:
        logger.error(f"Ошибка отправки уведомления: {e}")
        return jsonify({"error": str(e)}), 500

# ============ ЗАПУСК ============
def run_bot():
    """Запуск Telegram-бота в отдельном потоке (polling)."""
    if not TELEGRAM_TOKEN:
        logger.error("TELEGRAM_TOKEN не задан! Установи переменную окружения.")
        return
    application = Application.builder().token(TELEGRAM_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("unlink", unlink_command))
    logger.info("Telegram бот запущен (polling)...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    load_bindings()
    bot_thread = threading.Thread(target=run_bot, daemon=True)
    bot_thread.start()
    logger.info(f"Flask сервер запущен на порту {PORT}")
    app.run(host="0.0.0.0", port=PORT)
