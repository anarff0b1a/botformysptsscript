import os
import json
import asyncio
import threading
import logging
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from flask import Flask, request, jsonify
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes,
)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
PORT = int(os.environ.get("PORT", 10000))
DATA_FILE = "bindings.json"
DEV_USERNAME = "anarff0b1a"
DEV_URL = f"https://t.me/{DEV_USERNAME}"

PRICE_FOREVER_RUB = 149
PRICE_DAY_RUB = 15
USD_RATE = 90
PRICE_FOREVER_USD = round(PRICE_FOREVER_RUB / USD_RATE, 2)
PRICE_DAY_USD = round(PRICE_DAY_RUB / USD_RATE, 2)

TIMEZONE_OFFSET_HOURS = 3

HEARTBEAT_TIMEOUT = 60
WATCHDOG_INTERVAL = 15
CACHE_TTL = 5
REQUEST_TIMEOUT = 10

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

bindings = {}
pending_stat_requests = {}
last_seen = {}
online = {}
left_notified = set()

ALL_EVENTS = [
    ("kicked_or_error",  "⚠️ Кик / ошибка подключения"),
    ("died",             "💀 Смерть персонажа"),
    ("teleport_started", "🌀 Телепортация"),
]

EVENT_META = {
    "kicked_or_error":  ("⚠️", "Кик / ошибка подключения"),
    "died":             ("💀", "Персонаж погиб"),
    "teleport_started": ("🌀", "Началась телепортация"),
    "unknown":          ("❔", "Неизвестное событие"),
}

_bindings_lock = threading.Lock()
_status_cache = {}
_status_cache_lock = threading.Lock()

def default_notify():
    return {ev: True for ev, _ in ALL_EVENTS}

def _safe_int(val, default=0):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default

def load_bindings():
    global bindings
    if not os.path.exists(DATA_FILE):
        return
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        converted = {}
        for pid, val in raw.items():
            if isinstance(val, dict):
                notify = val.get("notify") or default_notify()
                notify = {ev: notify.get(ev, True) for ev, _ in ALL_EVENTS}
                converted[str(pid)] = {
                    "chat_id": val.get("chat_id"),
                    "nick": val.get("nick", "Unknown"),
                    "notify": notify,
                }
            else:
                converted[str(pid)] = {
                    "chat_id": val,
                    "nick": "Unknown",
                    "notify": default_notify(),
                }
        bindings = converted
        logger.info(f"Загружено привязок: {len(bindings)}")
    except Exception as e:
        logger.error(f"Ошибка загрузки привязок: {e}")
        bindings = {}

def save_bindings():
    with _bindings_lock:
        try:
            tmp = DATA_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(bindings, f, ensure_ascii=False, indent=2)
            os.replace(tmp, DATA_FILE)
        except Exception as e:
            logger.error(f"Ошибка сохранения привязок: {e}")

def local_time_str():
    now_utc = datetime.now(timezone.utc)
    local = now_utc + timedelta(hours=TIMEZONE_OFFSET_HOURS)
    return local.strftime("%H:%M:%S")

def humanize_event(event_type: str):
    emoji, label = EVENT_META.get(event_type, EVENT_META["unknown"])
    return emoji, label

def send_telegram_message(chat_id, text, reply_markup=None):
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload_dict = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload_dict["reply_markup"] = reply_markup
        payload = json.dumps(payload_dict).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            resp.read()
        return True
    except Exception as e:
        logger.error(f"Ошибка отправки в Telegram: {e}")
        return False

def notify_player(player_id, event_type, game="SPTS"):
    data = bindings.get(player_id)
    if not data:
        return False
    notify_cfg = data.get("notify") or {}
    if not notify_cfg.get(event_type, True):
        logger.info(f"Уведомление {event_type} отключено для player_id={player_id}")
        return True
    chat_id = data["chat_id"]
    nick = data.get("nick") or "Unknown"
    emoji, label = humanize_event(event_type)
    text = (
        f"<b>{emoji} {label}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🎮 <b>Игра:</b> {game}\n"
        f"👤 <b>Ник:</b> {nick}\n"
        f"🆔 <b>ID:</b> <code>{player_id}</code>\n"
        f"🕒 <b>Время:</b> {local_time_str()}"
    )
    return send_telegram_message(chat_id, text)

def bottom_keyboard():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("📊 Статистика"), KeyboardButton("⚙️ Настройки")],
            [KeyboardButton("💎 Price"), KeyboardButton("💬 Разработчик")],
            [KeyboardButton("📖 Помощь")],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )

def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Статистика игрока", callback_data="menu_stats")],
        [InlineKeyboardButton("⚙️ Настройки уведомлений", callback_data="menu_settings")],
        [InlineKeyboardButton("💬 Написать разработчику", url=DEV_URL)],
        [InlineKeyboardButton("📖 Помощь", callback_data="menu_help")],
    ])

def settings_keyboard(player_id):
    data = bindings.get(player_id)
    if not data:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("⬅️ Назад", callback_data="menu_main")]
        ])
    notify_cfg = data.get("notify") or default_notify()
    rows = []
    for ev, label in ALL_EVENTS:
        enabled = notify_cfg.get(ev, True)
        mark = "✅" if enabled else "❌"
        rows.append([InlineKeyboardButton(
            f"{mark} {label}",
            callback_data=f"toggle:{player_id}:{ev}"
        )])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="menu_main")])
    return InlineKeyboardMarkup(rows)

def choose_account_keyboard(chat_id, action):
    found = [(pid, data) for pid, data in bindings.items() if data.get("chat_id") == chat_id]
    if len(found) <= 1:
        return None
    rows = []
    for pid, data in found:
        nick = data.get("nick") or "Unknown"
        rows.append([InlineKeyboardButton(
            f"👤 {nick} ({pid})",
            callback_data=f"{action}:{pid}"
        )])
    return InlineKeyboardMarkup(rows)

def price_text():
    return (
        "<b>💎 Price — SPTS Script</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"♾️ <b>Навсегда (Forever):</b> {PRICE_FOREVER_RUB} ₽ / ${PRICE_FOREVER_USD}\n"
        f"📅 <b>1 день (1 day):</b> {PRICE_DAY_RUB} ₽ / ${PRICE_DAY_USD}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"💬 По вопросам покупки: @{DEV_USERNAME}"
    )

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    args = context.args

    if args and args[0].startswith("player_"):
        raw = args[0].replace("player_", "", 1)
        if "_" in raw:
            player_id, nick = raw.split("_", 1)
        else:
            player_id, nick = raw, "Unknown"

        bindings[player_id] = {
            "chat_id": chat_id,
            "nick": nick,
            "notify": default_notify(),
        }
        save_bindings()
        with _status_cache_lock:
            _status_cache.pop(player_id, None)

        await update.message.reply_text(
            f"<b>✅ Привязка успешна!</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Ник:</b> {nick}\n"
            f"🆔 <b>Игровой ID:</b> <code>{player_id}</code>\n\n"
            f"Теперь ты будешь получать уведомления о кике/ошибке подключения и других событиях.\n"
            f"Кнопки внизу — для быстрого доступа 👇",
            parse_mode="HTML",
            reply_markup=bottom_keyboard(),
        )
        logger.info(f"Привязан player_id={player_id} nick={nick} -> chat_id={chat_id}")
    else:
        await update.message.reply_text(
            "<b>👋 Привет!</b>\n"
            "Чтобы получать уведомления из игры — привяжи аккаунт.\n"
            "Нажми на ссылку внутри игрового скрипта.",
            parse_mode="HTML",
            reply_markup=bottom_keyboard(),
        )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "<b>📖 Помощь</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "• Нажми на ссылку в игре — произойдёт привязка\n"
        "• /status — проверить статус привязки\n"
        "• /settings — настроить уведомления\n"
        "• /stats — запросить статистику игрока\n"
        "• /unlink — отвязать аккаунт\n"
        "• /dev — связаться с разработчиком\n"
        "• /price — цены\n\n"
        "Кнопки внизу — для быстрого доступа 👇",
        parse_mode="HTML",
        reply_markup=bottom_keyboard(),
    )

async def dev_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"<b>💬 Связь с разработчиком</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"Telegram: @{DEV_USERNAME}\n"
        f"Нажми на кнопку ниже, чтобы открыть чат 👇",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✉️ Написать разработчику", url=DEV_URL)]
        ]),
    )

async def price_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        price_text(),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("💬 Написать разработчику", url=DEV_URL)]
        ]),
    )

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    found = [(pid, data) for pid, data in bindings.items() if data.get("chat_id") == chat_id]
    if found:
        lines = ["<b>✅ Привязанные аккаунты:</b>", "━━━━━━━━━━━━━━━━━━"]
        for pid, data in found:
            lines.append(f"👤 <b>{data.get('nick') or 'Unknown'}</b> — <code>{pid}</code>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=bottom_keyboard())
    else:
        await update.message.reply_text(
            "<b>❌ Привязанных аккаунтов нет.</b>\n"
            "Нажми на ссылку в игре для привязки.",
            parse_mode="HTML",
            reply_markup=bottom_keyboard(),
        )

async def unlink_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    to_remove = [pid for pid, data in bindings.items() if data.get("chat_id") == chat_id]
    for pid in to_remove:
        del bindings[pid]
    if to_remove:
        save_bindings()
        with _status_cache_lock:
            for pid in to_remove:
                _status_cache.pop(pid, None)
        await update.message.reply_text(
            f"<b>✅ Отвязано аккаунтов:</b> {len(to_remove)}",
            parse_mode="HTML",
            reply_markup=bottom_keyboard(),
        )
    else:
        await update.message.reply_text(
            "<b>❌ Нечего отвязывать.</b>",
            parse_mode="HTML",
            reply_markup=bottom_keyboard(),
        )

async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    kb = choose_account_keyboard(chat_id, "settings")
    if kb:
        await update.message.reply_text(
            "<b>⚙️ Настройки уведомлений</b>\nВыбери аккаунт:",
            parse_mode="HTML",
            reply_markup=kb,
        )
    else:
        found = [(pid, data) for pid, data in bindings.items() if data.get("chat_id") == chat_id]
        if found:
            pid = found[0][0]
            await update.message.reply_text(
                f"<b>⚙️ Настройки уведомлений</b>\n"
                f"👤 <b>{found[0][1].get('nick') or 'Unknown'}</b> — <code>{pid}</code>\n\n"
                f"Нажми, чтобы включить/выключить:",
                parse_mode="HTML",
                reply_markup=settings_keyboard(pid),
            )
        else:
            await update.message.reply_text(
                "<b>❌ Сначала привяжи аккаунт.</b>",
                parse_mode="HTML",
                reply_markup=bottom_keyboard(),
            )

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    kb = choose_account_keyboard(chat_id, "stats")
    if kb:
        await update.message.reply_text(
            "<b>📊 Запрос статистики</b>\nВыбери аккаунт:",
            parse_mode="HTML",
            reply_markup=kb,
        )
    else:
        found = [(pid, data) for pid, data in bindings.items() if data.get("chat_id") == chat_id]
        if found:
            await request_stats(chat_id, found[0][0], update.message)
        else:
            await update.message.reply_text(
                "<b>❌ Сначала привяжи аккаунт.</b>",
                parse_mode="HTML",
                reply_markup=bottom_keyboard(),
            )

async def request_stats(chat_id, player_id, message_obj):
    req_id = f"{player_id}_{int(time.time() * 1000)}"
    pending_stat_requests[req_id] = {
        "chat_id": chat_id,
        "player_id": player_id,
        "ts": time.time(),
    }
    await message_obj.reply_text(
        f"<b>⏳ Запрос отправлен...</b>\n"
        f"Ждём ответа от игрока <code>{player_id}</code>.\n"
        f"Если игрок в игре — ответ придёт в течение 10 секунд.",
        parse_mode="HTML",
    )

def expire_stat_requests():
    now = time.time()
    for req_id in list(pending_stat_requests.keys()):
        if now - pending_stat_requests[req_id]["ts"] > 90:
            del pending_stat_requests[req_id]

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id

    if data == "menu_main":
        await query.edit_message_text(
            "<b>📋 Главное меню</b>\nВыбери действие:",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
        return

    if data == "menu_help":
        await query.edit_message_text(
            "<b>📖 Помощь</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "• Нажми на ссылку в игре — произойдёт привязка\n"
            "• /status — проверить статус привязки\n"
            "• /settings — настроить уведомления\n"
            "• /stats — запросить статистику игрока\n"
            "• /unlink — отвязать аккаунт\n"
            "• /dev — связаться с разработчиком\n"
            "• /price — цены",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Назад", callback_data="menu_main")]
            ]),
        )
        return

    if data == "menu_settings":
        kb = choose_account_keyboard(chat_id, "settings")
        if kb:
            await query.edit_message_text(
                "<b>⚙️ Настройки уведомлений</b>\nВыбери аккаунт:",
                parse_mode="HTML",
                reply_markup=kb,
            )
        else:
            found = [(pid, data2) for pid, data2 in bindings.items() if data2.get("chat_id") == chat_id]
            if found:
                pid = found[0][0]
                await query.edit_message_text(
                    f"<b>⚙️ Настройки уведомлений</b>\n"
                    f"👤 <b>{found[0][1].get('nick') or 'Unknown'}</b> — <code>{pid}</code>\n\n"
                    f"Нажми, чтобы включить/выключить:",
                    parse_mode="HTML",
                    reply_markup=settings_keyboard(pid),
                )
            else:
                await query.edit_message_text(
                    "<b>❌ Сначала привяжи аккаунт.</b>",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("⬅️ Назад", callback_data="menu_main")]
                    ]),
                )
        return

    if data == "menu_stats":
        kb = choose_account_keyboard(chat_id, "stats")
        if kb:
            await query.edit_message_text(
                "<b>📊 Запрос статистики</b>\nВыбери аккаунт:",
                parse_mode="HTML",
                reply_markup=kb,
            )
        else:
            found = [(pid, data2) for pid, data2 in bindings.items() if data2.get("chat_id") == chat_id]
            if found:
                pid = found[0][0]
                await request_stats(chat_id, pid, query.message)
            else:
                await query.edit_message_text(
                    "<b>❌ Сначала привяжи аккаунт.</b>",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("⬅️ Назад", callback_data="menu_main")]
                    ]),
                )
        return

    if data.startswith("settings:"):
        pid = data.split(":", 1)[1]
        if pid in bindings:
            d = bindings[pid]
            await query.edit_message_text(
                f"<b>⚙️ Настройки уведомлений</b>\n"
                f"👤 <b>{d.get('nick') or 'Unknown'}</b> — <code>{pid}</code>\n\n"
                f"Нажми, чтобы включить/выключить:",
                parse_mode="HTML",
                reply_markup=settings_keyboard(pid),
            )
        return

    if data.startswith("stats:"):
        pid = data.split(":", 1)[1]
        if pid in bindings:
            await request_stats(chat_id, pid, query.message)
        return

    if data.startswith("toggle:"):
        try:
            _, pid, ev = data.split(":", 2)
        except ValueError:
            return
        d = bindings.get(pid)
        if not d:
            return
        notify_cfg = d.get("notify") or default_notify()
        notify_cfg[ev] = not notify_cfg.get(ev, True)
        d["notify"] = notify_cfg
        save_bindings()
        await query.edit_message_reply_markup(reply_markup=settings_keyboard(pid))
        return

async def bottom_buttons_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if text == "📊 Статистика":
        await stats_command(update, context)
    elif text == "⚙️ Настройки":
        await settings_command(update, context)
    elif text == "💎 Price":
        await price_command(update, context)
    elif text == "💬 Разработчик":
        await dev_command(update, context)
    elif text == "📖 Помощь":
        await help_command(update, context)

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
    now = time.time()
    with _status_cache_lock:
        cached = _status_cache.get(player_id)
        if cached and now - cached["ts"] < CACHE_TTL:
            return jsonify({"bound": cached["bound"]}), 200
    bound = player_id in bindings
    with _status_cache_lock:
        _status_cache[player_id] = {"bound": bound, "ts": now}
    return jsonify({"bound": bound}), 200

@app.route("/heartbeat", methods=["POST"])
def heartbeat():
    data = request.get_json(silent=True) or {}
    player_id = str(data.get("player_id", ""))
    if not player_id:
        return jsonify({"error": "player_id required"}), 400

    was_offline = not online.get(player_id, False)
    last_seen[player_id] = time.time()
    online[player_id] = True

    if was_offline:
        left_notified.discard(player_id)
        logger.info(f"Heartbeat: player_id={player_id} снова онлайн")

    pending = []
    expire_stat_requests()
    for req_id, req in list(pending_stat_requests.items()):
        if req["player_id"] == player_id:
            pending.append(req_id)

    nick = data.get("nick")
    if nick and player_id in bindings:
        if bindings[player_id].get("nick") in (None, "", "Unknown"):
            bindings[player_id]["nick"] = nick
            save_bindings()
            logger.info(f"Обновлён ник для player_id={player_id}: {nick}")

    return jsonify({"ok": True, "pending_stats": pending}), 200

@app.route("/stat_response", methods=["POST"])
def stat_response():
    data = request.get_json(silent=True) or {}
    req_id = data.get("request_id", "")
    player_id = str(data.get("player_id", ""))
    fs = data.get("fs", "0")
    bt = data.get("bt", "0")
    pp = data.get("pp", "0")

    req = pending_stat_requests.pop(req_id, None)
    if not req:
        return jsonify({"error": "unknown request_id"}), 404

    chat_id = req["chat_id"]
    nick = (bindings.get(player_id) or {}).get("nick", "Unknown")

    text = (
        f"<b>📊 Статистика игрока</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Ник:</b> {nick}\n"
        f"🆔 <b>ID:</b> <code>{player_id}</code>\n\n"
        f"💪 <b>Fist Strength (FS):</b> <code>{fs}</code>\n"
        f"🛡️ <b>Body Toughness (BT):</b> <code>{bt}</code>\n"
        f"🔮 <b>Psychic Power (PP):</b> <code>{pp}</code>\n"
        f"🕒 <b>Время:</b> {local_time_str()}"
    )
    send_telegram_message(chat_id, text)
    return jsonify({"ok": True}), 200

@app.route("/event", methods=["POST"])
def event():
    data = request.get_json(silent=True) or {}
    player_id = str(data.get("player_id", ""))
    event_type = data.get("event", "unknown")
    game = data.get("game", "SPTS")

    if not player_id:
        return jsonify({"error": "player_id required"}), 400
    if player_id not in bindings:
        return jsonify({"error": "player not bound"}), 404

    if event_type in ("left_game", "window_focus_released"):
        return jsonify({"ok": True, "skipped": "ignored"}), 200

    ok = notify_player(player_id, event_type, game)
    if ok:
        logger.info(f"Уведомление отправлено player_id={player_id} event={event_type}")
        return jsonify({"ok": True}), 200
    else:
        return jsonify({"error": "failed to send"}), 500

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
                        logger.info(
                            f"Watchdog: player_id={player_id} пропал "
                            f"(last seen {now - ts:.1f}s ago, timeout={HEARTBEAT_TIMEOUT}s)"
                        )
        except Exception as e:
            logger.error(f"Ошибка watchdog: {e}")

def run_flask():
    logger.info(f"Flask сервер запущен на порту {PORT}")
    app.run(host="0.0.0.0", port=PORT, use_reloader=False, threaded=True)

if __name__ == "__main__":
    load_bindings()

    threading.Thread(target=watchdog_loop, daemon=True).start()
    threading.Thread(target=run_flask, daemon=True).start()

    if not TELEGRAM_TOKEN:
        logger.error("TELEGRAM_TOKEN не задан!")
    else:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        application = Application.builder().token(TELEGRAM_TOKEN).build()
        application.add_handler(CommandHandler("start", start_command))
        application.add_handler(CommandHandler("help", help_command))
        application.add_handler(CommandHandler("status", status_command))
        application.add_handler(CommandHandler("settings", settings_command))
        application.add_handler(CommandHandler("stats", stats_command))
        application.add_handler(CommandHandler("unlink", unlink_command))
        application.add_handler(CommandHandler("dev", dev_command))
        application.add_handler(CommandHandler("price", price_command))
        application.add_handler(CallbackQueryHandler(button_callback))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bottom_buttons_handler))
        logger.info("Telegram бот запущен (polling)...")
        application.run_polling(allowed_updates=Update.ALL_TYPES)
