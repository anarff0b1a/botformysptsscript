import os
import json
import asyncio
import threading
import logging
import time
import urllib.request
from flask import Flask, request, jsonify
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ============ НАСТРОЙКИ ============
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
PORT = int(os.environ.get("PORT", 10000))
DATA_FILE = "bindings.json"

# Heartbeat-настройки
HEARTBEAT_TIMEOUT = 30   # секунд без пинга => считаем "вышел"
WATCHDOG_INTERVAL = 10   # как часто проверять

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ============ ХРАНИЛИЩЕ ПРИВЯЗОК ============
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

# ============ HEARTBEAT СОСТОЯНИЕ ============
last_seen = {}          # player_id -> timestamp
online = {}             # player_id -> bool
left_notified = set()   # player_id, которым уже отправили left_game

# ============ ОТПРАВКА В TELEGRAM ============
def send_telegram_message(chat_id, text):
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
        return True
    except Exception as e:
        logger.error(f"Ошибка отправки в Telegram: {e}")
        return False

def notify_player(player_id, event_type, game="SPTS"):
    chat_id = bindings.get(player_id)
    if not chat_id:
        return False
    text = (
        f"🔔 Событие в игре {game}\n"
        f"Тип: {event_type}\n"
        f"Игровой ID: {player_id}"
    )
    return send_telegram_message(chat_id, text)

# ============ TELEGRAM БОТ ============
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    args = context.args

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

# ============ FLASK СЕРВЕР ============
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

# --- НОВОЕ: heartbeat ---
@app.route("/heartbeat", methods=["POST"])
def heartbeat():
    data = request.get_json(silent=True) or {}
    player_id = str(data.get("player_id", ""))
    if not player_id:
        return jsonify({"error": "player_id required"}), 400

    was_offline = not online.get(player_id, False)
    last_seen[player_id] = time.time()
    online[player_id] = True

    # Если игрок снова зашёл после "выхода" — сбрасываем флаг
    if was_offline:
        left_notified.discard(player_id)
        logger.info(f"Heartbeat: player_id={player_id} снова онлайн")

    return jsonify({"ok": True}), 200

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

    # Защита от дублей left_game
    if event_type in ("left_game", "window_focus_released"):
        if player_id in left_notified:
            return jsonify({"ok": True, "skipped": "duplicate"}), 200
        left_notified.add(player_id)
        online[player_id] = False

    text = (
        f"🔔 Событие в игре {game}\n"
        f"Тип: {event_type}\n"
        f"Игровой ID: {player_id}"
    )
    ok = send_telegram_message(chat_id, text)
    if ok:
        logger.info(f"Уведомление отправлено chat_id={chat_id} event={event_type}")
        return jsonify({"ok": True}), 200
    else:
        return jsonify({"error": "failed to send"}), 500

# ============ WATCHDOG: отслеживание выхода по heartbeat ============
def watchdog_loop():
    logger.info(f"Watchdog запущен (timeout={HEARTBEAT_TIMEOUT}s, interval={WATCHDOG_INTERVAL}s)")
    while True:
        time.sleep(WATCHDOG_INTERVAL)
        try:
            now = time.time()
            for player_id, ts in list(last_seen.items()):
                if not online.get(player_id, False):
                    continue
                if now - ts > HEARTBEAT_TIMEOUT:
                    online[player_id] = False
                    if player_id not in left_notified:
                        left_notified.add(player_id)
                        logger.info(f"Watchdog: player_id={player_id} пропал (timeout)")
                        notify_player(player_id, "left_game")
        except Exception as e:
            logger.error(f"Ошибка watchdog: {e}")

# ============ ЗАПУСК FLASK В ФОНЕ ============
def run_flask():
    logger.info(f"Flask сервер запущен на порту {PORT}")
    app.run(host="0.0.0.0", port=PORT, use_reloader=False)

# ============ ГЛАВНЫЙ ЗАПУСК ============
if __name__ == "__main__":
    load_bindings()

    # Watchdog в фоне
    watchdog_thread = threading.Thread(target=watchdog_loop, daemon=True)
    watchdog_thread.start()

    # Flask в фоновом потоке
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()

    # Telegram-бот в ГЛАВНОМ потоке
    if not TELEGRAM_TOKEN:
        logger.error("TELEGRAM_TOKEN не задан! Установи переменную окружения.")
    else:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        application = Application.builder().token(TELEGRAM_TOKEN).build()
        application.add_handler(CommandHandler("start", start_command))
        application.add_handler(CommandHandler("help", help_command))
        application.add_handler(CommandHandler("status", status_command))
        application.add_handler(CommandHandler("unlink", unlink_command))
        logger.info("Telegram бот запущен (polling)...")
        application.run_polling(allowed_updates=Update.ALL_TYPES)
