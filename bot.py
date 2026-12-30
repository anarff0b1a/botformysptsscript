import os
import json
import asyncio
import threading
import logging
import time
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta
from flask import Flask, request, jsonify
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
    ContextTypes,
)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
PORT = int(os.environ.get("PORT", 10000))
DATA_FILE = "bindings.json"
DEV_USERNAME = "anarff0b1a"
DEV_URL = f"https://t.me/{DEV_USERNAME}"
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
FUNPAY_URL = os.environ.get("FUNPAY_URL", "https://funpay.com/lots/offer?id=81731744")

CARD_NUMBER = os.environ.get("CARD_NUMBER", "2200153625177960")
CARD_HOLDER = os.environ.get("CARD_HOLDER", "Павел Ж.")
CARD_BANK = os.environ.get("CARD_BANK", "Альфа-Банк")

PRICE_FOREVER_RUB = 149
PRICE_DAY_RUB = 15
STAR_TO_RUB = 1.5
USD_RATE = 90
USD_RATE_CACHE = {"rate": USD_RATE, "ts": 0}
USD_RATE_TTL = 3600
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
banned = set()
pending_stat_requests = {}
last_seen = {}
online = {}
left_notified = set()
orders = {}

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

def update_usd_rate(force=False):
    global USD_RATE, PRICE_FOREVER_USD, PRICE_DAY_USD
    now = time.time()
    if not force and now - USD_RATE_CACHE["ts"] < USD_RATE_TTL:
        USD_RATE = USD_RATE_CACHE["rate"]
        PRICE_FOREVER_USD = round(PRICE_FOREVER_RUB / USD_RATE, 2)
        PRICE_DAY_USD = round(PRICE_DAY_RUB / USD_RATE, 2)
        return USD_RATE
    try:
        req = urllib.request.Request(
            "https://api.exchangerate-api.com/v4/latest/USD",
            headers={"User-Agent": "SPTS-Bot/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())
        rub = data.get("rates", {}).get("RUB")
        if rub and rub > 0:
            USD_RATE = round(float(rub), 2)
            USD_RATE_CACHE["rate"] = USD_RATE
            USD_RATE_CACHE["ts"] = now
            PRICE_FOREVER_USD = round(PRICE_FOREVER_RUB / USD_RATE, 2)
            PRICE_DAY_USD = round(PRICE_DAY_RUB / USD_RATE, 2)
            logger.info(f"USD rate updated: {USD_RATE}")
    except Exception as e:
        logger.warning(f"USD rate fetch failed: {e}")
    return USD_RATE

def stars_for_rub(rub: int) -> int:
    return max(1, int(round(rub / STAR_TO_RUB)))

def calc_day_price(days: int):
    days = max(1, int(days))
    rub = PRICE_DAY_RUB * days
    rate = update_usd_rate()
    usd = round(rub / rate, 2)
    stars = stars_for_rub(rub)
    return rub, usd, stars, days

UPSTASH_URL = (
    os.environ.get("UPSTASH_URL")
    or os.environ.get("UPSTASH_REDIS_REST_URL")
    or ""
).rstrip("/")
UPSTASH_TOKEN = (
    os.environ.get("UPSTASH_TOKEN")
    or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
    or ""
)

def _redis_cmd(cmd, *args):
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return None
    parts = [urllib.parse.quote(str(a), safe="") for a in args]
    url = f"{UPSTASH_URL}/{cmd}/" + "/".join(parts) if parts else f"{UPSTASH_URL}/{cmd}"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except Exception as e:
        logger.error(f"Redis error ({cmd}): {e}")
        return None

def load_bindings():
    global bindings, banned, orders
    raw = _redis_cmd("get", "spts_bindings")
    if raw and raw.get("result"):
        try:
            data = json.loads(raw["result"])
            if isinstance(data, dict) and ("bindings" in data or "banned" in data or "orders" in data):
                bindings = data.get("bindings", {}) or {}
                banned = set(data.get("banned", []) or [])
                orders = data.get("orders", {}) or {}
            else:
                bindings = data if isinstance(data, dict) else {}
                banned = set()
                orders = {}
            logger.info(
                f"Загружено из Redis: bindings={len(bindings)} banned={len(banned)} orders={len(orders)}"
            )
            return
        except Exception as e:
            logger.error(f"Redis parse error: {e}")
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                raw2 = json.load(f)
            if isinstance(raw2, dict) and ("bindings" in raw2 or "banned" in raw2):
                bindings = raw2.get("bindings", {}) or {}
                banned = set(raw2.get("banned", []) or [])
                orders = raw2.get("orders", {}) or {}
            else:
                converted = {}
                for pid, val in raw2.items():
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
            logger.info(f"Загружено из файла: {len(bindings)}")
        except Exception as e:
            logger.error(f"Файл битый: {e}")

def save_bindings():
    with _bindings_lock:
        data = json.dumps({
            "bindings": bindings,
            "banned": list(banned),
            "orders": orders,
        }, ensure_ascii=False)
        if UPSTASH_URL and UPSTASH_TOKEN:
            try:
                _redis_cmd("set", "spts_bindings", data)
            except Exception as e:
                logger.error(f"Redis save error: {e}")
        try:
            tmp = DATA_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, DATA_FILE)
        except Exception as e:
            logger.error(f"File save error: {e}")

def local_time_str():
    now_utc = datetime.now(timezone.utc)
    local = now_utc + timedelta(hours=TIMEZONE_OFFSET_HOURS)
    return local.strftime("%H:%M:%S")

def humanize_event(event_type: str):
    emoji, label = EVENT_META.get(event_type, EVENT_META["unknown"])
    return emoji, label

def is_admin(chat_id):
    return ADMIN_ID and chat_id == ADMIN_ID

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

def admin_keyboard():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("🛠 Админ-панель"), KeyboardButton("📋 Аккаунты")],
            [KeyboardButton("🧾 Заказы"), KeyboardButton("👥 Онлайн")],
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
        [InlineKeyboardButton("💳 Оплата", callback_data="menu_pay")],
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
    rate = update_usd_rate()
    f_usd = round(PRICE_FOREVER_RUB / rate, 2)
    d_usd = round(PRICE_DAY_RUB / rate, 2)
    d2_usd = round(PRICE_DAY_RUB * 2 / rate, 2)
    return (
        "<b>💎 Price — SPTS Script</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"♾️ <b>Навсегда:</b> {PRICE_FOREVER_RUB} ₽ / ${f_usd}\n"
        f"📅 <b>1 день:</b> {PRICE_DAY_RUB} ₽ / ${d_usd}\n"
        f"📅 <b>N дней:</b> {PRICE_DAY_RUB} ₽ × N (пример 2 дня: {PRICE_DAY_RUB * 2} ₽ / ${d2_usd})\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"⭐ <b>Stars:</b> 1 ₽ ≈ {STAR_TO_RUB:.2f} ⭐\n"
        f"💵 <b>Курс:</b> 1 $ = {rate} ₽\n"
        f"💬 По вопросам: @{DEV_USERNAME}"
    )

_order_seq = 0

def new_order_id():
    global _order_seq
    _order_seq += 1
    return f"{int(time.time())}_{_order_seq}"

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    args = context.args
    kb = admin_keyboard() if is_admin(chat_id) else bottom_keyboard()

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
        banned.discard(player_id)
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
            reply_markup=kb,
        )
        logger.info(f"Привязан player_id={player_id} nick={nick} -> chat_id={chat_id}")
    else:
        await update.message.reply_text(
            "<b>👋 Привет!</b>\n"
            "Чтобы получать уведомления из игры — привяжи аккаунт.\n"
            "Нажми на ссылку внутри игрового скрипта.",
            parse_mode="HTML",
            reply_markup=kb,
        )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    kb = admin_keyboard() if is_admin(chat_id) else bottom_keyboard()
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
        reply_markup=kb,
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
    chat_id = update.effective_chat.id
    kb = admin_keyboard() if is_admin(chat_id) else bottom_keyboard()
    await update.message.reply_text(
        price_text(),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Оплата", callback_data="menu_pay")],
            [InlineKeyboardButton("💬 Написать разработчику", url=DEV_URL)],
        ]),
    )

async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    kb = admin_keyboard() if is_admin(chat_id) else bottom_keyboard()
    if is_admin(chat_id):
        lines = ["<b>📋 Все привязанные аккаунты (админ)</b>", "━━━━━━━━━━━━━━━━━━"]
        if not bindings:
            lines.append("Нет аккаунтов.")
        else:
            for pid, d in bindings.items():
                nick = d.get("nick") or "Unknown"
                online_mark = "🟢" if online.get(pid) else "⚪"
                ban_mark = " 🚫" if pid in banned else ""
                lines.append(f"{online_mark} <b>{nick}</b> — <code>{pid}</code>{ban_mark}")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=kb)
        return
    found = [(pid, data) for pid, data in bindings.items() if data.get("chat_id") == chat_id]
    if found:
        lines = ["<b>✅ Привязанные аккаунты:</b>", "━━━━━━━━━━━━━━━━━━"]
        for pid, data in found:
            lines.append(f"👤 <b>{data.get('nick') or 'Unknown'}</b> — <code>{pid}</code>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=kb)
    else:
        await update.message.reply_text(
            "<b>❌ Привязанных аккаунтов нет.</b>\n"
            "Нажми на ссылку в игре для привязки.",
            parse_mode="HTML",
            reply_markup=kb,
        )

async def unlink_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    kb = admin_keyboard() if is_admin(chat_id) else bottom_keyboard()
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
            reply_markup=kb,
        )
    else:
        await update.message.reply_text(
            "<b>❌ Нечего отвязывать.</b>",
            parse_mode="HTML",
            reply_markup=kb,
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
                reply_markup=admin_keyboard() if is_admin(chat_id) else bottom_keyboard(),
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
                reply_markup=admin_keyboard() if is_admin(chat_id) else bottom_keyboard(),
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

async def create_order(update: Update, context: ContextTypes.DEFAULT_TYPE, plan: str = "forever", days: int = 1):
    chat_id = update.effective_chat.id
    user = update.effective_user
    if plan == "forever":
        price = PRICE_FOREVER_RUB
        rate = update_usd_rate()
        price_usd = round(price / rate, 2)
        price_stars = stars_for_rub(price)
        plan_label = "♾️ Навсегда"
        days_val = 0
    else:
        price, price_usd, price_stars, days = calc_day_price(days)
        plan_label = f"📅 {days} дн."
        days_val = days

    player_id = "unknown"
    nick = "Unknown"
    found = [(pid, data) for pid, data in bindings.items() if data.get("chat_id") == chat_id]
    if found:
        player_id, data = found[0]
        nick = data.get("nick") or "Unknown"

    oid = new_order_id()
    orders[oid] = {
        "id": oid,
        "chat_id": chat_id,
        "user_id": user.id,
        "username": user.username or "",
        "player_id": player_id,
        "nick": nick,
        "plan": plan if plan == "forever" else f"day_{days}",
        "days": days_val,
        "price_rub": price,
        "price_usd": price_usd,
        "price_stars": price_stars,
        "status": "pending",
        "ts": time.time(),
    }
    save_bindings()

    await update.message.reply_text(
        f"<b>🧾 Заказ создан</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
        f"📦 <b>План:</b> {plan_label}\n"
        f"💰 <b>Сумма:</b> {price} ₽ / ${price_usd}\n"
        f"⭐ <b>Stars:</b> {price_stars}\n"
        f"👤 <b>Ник:</b> {nick}\n"
        f"🆔 <b>ID:</b> <code>{player_id}</code>\n\n"
        f"Выбери способ оплаты:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("💳 Карта", callback_data=f"order_pay:{oid}")],
            [InlineKeyboardButton("⭐ Stars", callback_data=f"stars_buy:{oid}")],
            [InlineKeyboardButton("🛡 FunPay", url=FUNPAY_URL)],
        ]),
    )

    if ADMIN_ID:
        admin_text = (
            f"<b>🆕 Новый заказ</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
            f"📦 <b>План:</b> {plan_label}\n"
            f"💰 <b>Сумма:</b> {price} ₽ / ${price_usd} / {price_stars} ⭐\n"
            f"👤 <b>Ник:</b> {nick}\n"
            f"🆔 <b>ID:</b> <code>{player_id}</code>\n"
            f"💬 <b>Chat ID:</b> <code>{chat_id}</code>\n"
            f"🔗 <b>Юзер:</b> @{user.username or '—'}\n"
            f"🕒 <b>Время:</b> {local_time_str()}"
        )
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=admin_text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Подтвердить оплату", callback_data=f"order_ok:{oid}")],
                [InlineKeyboardButton("❌ Отклонить", callback_data=f"order_no:{oid}")],
                [InlineKeyboardButton("💬 Ответить клиенту", callback_data=f"order_reply:{oid}")],
            ]),
        )
    logger.info(f"Создан заказ {oid} chat_id={chat_id} plan={plan}")

async def testorder_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        await update.message.reply_text("❌ Команда только для администратора.")
        return
    args = context.args or []
    plan = args[0].lower() if args else "forever"
    days = 1
    if len(args) > 1 and args[1].isdigit():
        days = int(args[1])
    await create_order(update, context, plan="forever" if plan == "forever" else "day", days=days)

async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["reply_to"] = None
    context.user_data["await_days"] = False
    await update.message.reply_text("Отменено.")

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        await update.message.reply_text("❌ Команда только для администратора.")
        return
    lines = ["<b>🛠 Админ-панель</b>", "━━━━━━━━━━━━━━━━━━"]
    lines.append(f"👥 <b>Привязано:</b> {len(bindings)}")
    lines.append(f"🚫 <b>Забанено:</b> {len(banned)}")
    lines.append(f"🧾 <b>Заказов:</b> {len(orders)}")
    lines.append("")
    if bindings:
        lines.append("<b>Аккаунты:</b>")
        for pid, data in list(bindings.items())[:30]:
            nick = data.get("nick") or "Unknown"
            online_mark = "🟢" if online.get(pid) else "⚪"
            ban_mark = " 🚫" if pid in banned else ""
            lines.append(f"{online_mark} <b>{nick}</b> — <code>{pid}</code>{ban_mark}")
    else:
        lines.append("Нет привязанных аккаунтов.")
    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📋 Все аккаунты", callback_data="admin_all")],
            [InlineKeyboardButton("🧾 Заказы", callback_data="admin_orders")],
        ]),
    )

async def admin_accounts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return
    if not bindings:
        await update.message.reply_text("Нет привязанных аккаунтов.")
        return
    rows = []
    for pid, d in list(bindings.items())[:30]:
        nick = d.get("nick") or "Unknown"
        online_mark = "🟢" if online.get(pid) else "⚪"
        ban_mark = "🚫 " if pid in banned else ""
        rows.append([InlineKeyboardButton(
            f"{online_mark} {ban_mark}{nick} ({pid})",
            callback_data=f"admin_acc:{pid}"
        )])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")])
    await update.message.reply_text(
        "<b>📋 Все привязанные аккаунты</b>\nВыбери для управления:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(rows),
    )

async def admin_orders_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return
    lines = ["<b>🧾 Заказы</b>", "━━━━━━━━━━━━━━━━━━"]
    if not orders:
        lines.append("Нет заказов.")
    else:
        for oid, o in list(orders.items())[-20:]:
            lines.append(
                f"<code>{oid}</code> — {o.get('plan')} — {o.get('price_rub')} ₽ — "
                f"<b>{o.get('status')}</b> — {o.get('nick')}"
            )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")

async def admin_online(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return
    lines = ["<b>🟢 Онлайн сейчас</b>", "━━━━━━━━━━━━━━━━━━"]
    count = 0
    for pid, d in bindings.items():
        if online.get(pid):
            count += 1
            nick = d.get("nick") or "Unknown"
            ban_mark = " 🚫" if pid in banned else ""
            lines.append(f"🟢 <b>{nick}</b> — <code>{pid}</code>{ban_mark}")
    if count == 0:
        lines.append("Никого нет онлайн.")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")

def account_manage_keyboard(pid):
    rows = []
    if pid in banned:
        rows.append([InlineKeyboardButton("✅ Разбанить", callback_data=f"admin_unban:{pid}")])
    else:
        rows.append([InlineKeyboardButton("🚫 Забанить", callback_data=f"admin_ban:{pid}")])
    rows.append([InlineKeyboardButton("🗑 Отвязать", callback_data=f"admin_unlink:{pid}")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_all")])
    return InlineKeyboardMarkup(rows)

async def send_stars_invoice(update_or_query, context: ContextTypes.DEFAULT_TYPE, plan: str, days: int = 1):
    if hasattr(update_or_query, "effective_chat"):
        chat_id = update_or_query.effective_chat.id
        reply_target = update_or_query.message
    else:
        chat_id = update_or_query.message.chat_id
        reply_target = update_or_query.message

    if plan == "forever":
        title = "SPTS Script — Forever"
        description = "Доступ навсегда"
        rub = PRICE_FOREVER_RUB
        payload = f"spts_stars_forever_{int(time.time())}"
        start_param = "spts_forever"
    else:
        rub, usd, stars, days = calc_day_price(days)
        title = f"SPTS Script — {days} дн."
        description = f"Доступ на {days} дн."
        payload = f"spts_stars_day_{days}_{int(time.time())}"
        start_param = f"spts_day_{days}"

    stars = stars_for_rub(rub)
    prices = [LabeledPrice(label=title, amount=stars)]
    try:
        await context.bot.send_invoice(
            chat_id=chat_id,
            title=title,
            description=description,
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=prices,
            start_parameter=start_param,
        )
        return True
    except Exception as e:
        logger.error(f"send_invoice error: {e}")
        if reply_target:
            try:
                await reply_target.reply_text(
                    "❌ Telegram Stars сейчас недоступны.\n"
                    "Оплати вручную — напиши @anarff0b1a и пришли скрин перевода Stars.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return False

async def pre_checkout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.pre_checkout_query
    try:
        await query.answer(ok=True)
    except Exception as e:
        logger.error(f"pre_checkout error: {e}")

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment
    payload = payment.invoice_payload or ""
    amount = payment.total_amount
    currency = payment.currency
    chat_id = update.effective_chat.id

    plan = "stars"
    days = 1
    if payload.startswith("spts_stars_"):
        parts = payload.split("_")
        if len(parts) >= 3:
            plan_raw = parts[2]
            if plan_raw == "forever":
                plan = "forever"
            elif plan_raw == "day":
                plan = "day"
                if len(parts) > 3 and parts[3].isdigit():
                    days = int(parts[3])

    nick = "Unknown"
    player_id = "unknown"
    found = [(pid, data) for pid, data in bindings.items() if data.get("chat_id") == chat_id]
    if found:
        player_id, data = found[0]
        nick = data.get("nick") or "Unknown"

    oid = new_order_id()
    orders[oid] = {
        "id": oid,
        "chat_id": chat_id,
        "player_id": player_id,
        "nick": nick,
        "plan": plan if plan != "day" else f"day_{days}",
        "days": days if plan == "day" else 0,
        "price_rub": 0,
        "price_usd": 0,
        "price_stars": amount,
        "currency": currency,
        "status": "paid",
        "ts": time.time(),
        "payload": payload,
    }
    save_bindings()

    await update.message.reply_text(
        f"<b>✅ Оплата Stars получена!</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"⭐ <b>Сумма:</b> {amount} Stars\n"
        f"🆔 <b>Заказ:</b> <code>{oid}</code>\n\n"
        f"Скрипт активирован.",
        parse_mode="HTML",
    )

    if ADMIN_ID:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                f"<b>⭐ Оплата Stars</b>\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
                f"👤 <b>Ник:</b> {nick}\n"
                f"🆔 <b>ID:</b> <code>{player_id}</code>\n"
                f"⭐ <b>Сумма:</b> {amount} Stars\n"
                f"📦 <b>План:</b> {plan}\n"
                f"💬 <b>Chat ID:</b> <code>{chat_id}</code>"
            ),
            parse_mode="HTML",
        )

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id

    if data.startswith("order_pay:"):
        oid = data.split(":", 1)[1]
        order = orders.get(oid)
        if not order:
            await query.edit_message_text("❌ Заказ не найден.")
            return
        card_num = CARD_NUMBER.replace(" ", "")
        formatted = " ".join(card_num[i:i+4] for i in range(0, len(card_num), 4))
        days_line = f"📅 <b>Дней:</b> {order.get('days', 0)}\n" if order.get("days", 0) else ""
        await query.edit_message_text(
            f"<b>💳 Реквизиты для оплаты</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
            f"{days_line}"
            f"💰 <b>Сумма:</b> {order['price_rub']} ₽\n"
            f"🏦 <b>Банк:</b> {CARD_BANK}\n"
            f"👤 <b>Получатель:</b> {CARD_HOLDER}\n"
            f"💳 <b>Карта:</b>\n<code>{formatted}</code>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"После перевода пришли чек @{DEV_USERNAME}.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Назад", callback_data=f"order_back:{oid}")],
            ]),
        )
        return

    if data.startswith("order_back:"):
        oid = data.split(":", 1)[1]
        order = orders.get(oid)
        if not order:
            return
        await query.edit_message_text(
            f"<b>🧾 Заказ</b> <code>{oid}</code>\n"
            f"📦 {order['plan']} — {order['price_rub']} ₽\n"
            f"Статус: <b>{order['status']}</b>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💳 Карта", callback_data=f"order_pay:{oid}")],
                [InlineKeyboardButton("⭐ Stars", callback_data=f"stars_buy:{oid}")],
                [InlineKeyboardButton("🛡 FunPay", url=FUNPAY_URL)],
            ]),
        )
        return

    if data.startswith("order_ok:"):
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        oid = data.split(":", 1)[1]
        order = orders.get(oid)
        if not order:
            await query.edit_message_text("❌ Заказ не найден.")
            return
        order["status"] = "paid"
        order["paid_at"] = time.time()
        save_bindings()
        await query.edit_message_text(
            f"<b>✅ Заказ {oid} подтверждён</b>\n"
            f"👤 {order['nick']} — <code>{order['player_id']}</code>\n"
            f"📦 {order['plan']} — {order['price_rub']} ₽",
            parse_mode="HTML",
        )
        try:
            await context.bot.send_message(
                chat_id=order["chat_id"],
                text=(
                    f"<b>✅ Оплата подтверждена!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
                    f"📦 <b>План:</b> {order['plan']}\n"
                    f"💰 <b>Сумма:</b> {order['price_rub']} ₽\n\n"
                    f"Спасибо! Скрипт активирован."
                ),
                parse_mode="HTML",
            )
        except Exception as e:
            logger.error(f"Не смог уведомить клиента: {e}")
        return

    if data.startswith("order_no:"):
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        oid = data.split(":", 1)[1]
        order = orders.get(oid)
        if not order:
            await query.edit_message_text("❌ Заказ не найден.")
            return
        order["status"] = "rejected"
        order["rejected_at"] = time.time()
        save_bindings()
        await query.edit_message_text(
            f"<b>❌ Заказ {oid} отклонён</b>\n"
            f"👤 {order['nick']} — <code>{order['player_id']}</code>",
            parse_mode="HTML",
        )
        try:
            await context.bot.send_message(
                chat_id=order["chat_id"],
                text=(
                    f"<b>❌ Оплата не подтверждена</b>\n"
                    f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
                    f"Напиши разработчику @{DEV_USERNAME} для уточнения."
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💬 Написать разработчику", url=DEV_URL)],
                ]),
            )
        except Exception as e:
            logger.error(f"Не смог уведомить клиента: {e}")
        return

    if data.startswith("order_reply:"):
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        oid = data.split(":", 1)[1]
        order = orders.get(oid)
        if not order:
            return
        context.user_data["reply_to"] = oid
        await query.edit_message_text(
            f"<b>💬 Ответ клиенту</b>\n"
            f"Заказ <code>{oid}</code>\n"
            f"Клиент: <code>{order['chat_id']}</code>\n\n"
            f"Отправь сообщение — оно уйдёт клиенту.\n"
            f"Или /cancel — отмена.",
            parse_mode="HTML",
        )
        return

    if data.startswith("stars_buy:"):
        plan_raw = data.split(":", 1)[1]
        if plan_raw in orders:
            order = orders.get(plan_raw)
            if order and order.get("plan", "").startswith("day_"):
                days = order.get("days", 1)
                await send_stars_invoice(update, context, "day", days)
            else:
                await send_stars_invoice(update, context, "forever")
        else:
            await send_stars_invoice(update, context, "forever")
        return

    if data == "admin_all":
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        if not bindings:
            await query.edit_message_text("Нет привязанных аккаунтов.")
            return
        rows = []
        for pid, d in list(bindings.items())[:30]:
            nick = d.get("nick") or "Unknown"
            online_mark = "🟢" if online.get(pid) else "⚪"
            ban_mark = "🚫 " if pid in banned else ""
            rows.append([InlineKeyboardButton(
                f"{online_mark} {ban_mark}{nick} ({pid})",
                callback_data=f"admin_acc:{pid}"
            )])
        rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")])
        await query.edit_message_text(
            "<b>📋 Все привязанные аккаунты</b>\nВыбери для управления:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    if data.startswith("admin_acc:"):
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        pid = data.split(":", 1)[1]
        d = bindings.get(pid)
        if not d:
            await query.edit_message_text("❌ Аккаунт не найден.")
            return
        nick = d.get("nick") or "Unknown"
        online_mark = "🟢 Онлайн" if online.get(pid) else "⚪ Оффлайн"
        ban_mark = "🚫 Забанен" if pid in banned else "✅ Активен"
        await query.edit_message_text(
            f"<b>👤 Аккаунт</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>ID:</b> <code>{pid}</code>\n"
            f"👤 <b>Ник:</b> {nick}\n"
            f"📶 <b>Статус:</b> {online_mark}\n"
            f"🛡 <b>Бан:</b> {ban_mark}\n"
            f"💬 <b>Chat ID:</b> <code>{d.get('chat_id')}</code>",
            parse_mode="HTML",
            reply_markup=account_manage_keyboard(pid),
        )
        return

    if data.startswith("admin_ban:"):
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        pid = data.split(":", 1)[1]
        banned.add(pid)
        save_bindings()
        with _status_cache_lock:
            _status_cache.pop(pid, None)
        await query.edit_message_text(
            f"🚫 <b>Забанен</b> <code>{pid}</code>",
            parse_mode="HTML",
            reply_markup=account_manage_keyboard(pid),
        )
        return

    if data.startswith("admin_unban:"):
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        pid = data.split(":", 1)[1]
        banned.discard(pid)
        save_bindings()
        with _status_cache_lock:
            _status_cache.pop(pid, None)
        await query.edit_message_text(
            f"✅ <b>Разбанен</b> <code>{pid}</code>",
            parse_mode="HTML",
            reply_markup=account_manage_keyboard(pid),
        )
        return

    if data.startswith("admin_unlink:"):
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        pid = data.split(":", 1)[1]
        if pid in bindings:
            del bindings[pid]
            banned.discard(pid)
            save_bindings()
            with _status_cache_lock:
                _status_cache.pop(pid, None)
        await query.edit_message_text(
            f"🗑 <b>Отвязан</b> <code>{pid}</code>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Назад", callback_data="admin_all")],
            ]),
        )
        return

    if data == "admin_orders":
        if not is_admin(chat_id):
            await query.answer("Нет доступа", show_alert=True)
            return
        lines = ["<b>🧾 Заказы</b>", "━━━━━━━━━━━━━━━━━━"]
        if not orders:
            lines.append("Нет заказов.")
        else:
            for oid, o in list(orders.items())[-20:]:
                lines.append(
                    f"<code>{oid}</code> — {o.get('plan')} — {o.get('price_rub')} ₽ — "
                    f"<b>{o.get('status')}</b> — {o.get('nick')}"
                )
        await query.edit_message_text(
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Назад", callback_data="admin_back")],
            ]),
        )
        return

    if data == "admin_back":
        if not is_admin(chat_id):
            return
        await query.edit_message_text(
            "<b>🛠 Админ-панель</b>\nОткрой /admin снова.",
            parse_mode="HTML",
        )
        return

    if data == "menu_pay":
        await query.edit_message_text(
            "<b>Варианты оплаты</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Выбери удобный способ:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("♾️ Навсегда", callback_data="pay_forever")],
                [InlineKeyboardButton("📅 1 день", callback_data="pay_day")],
                [InlineKeyboardButton("⭐ Telegram Stars", callback_data="pay_stars")],
                [InlineKeyboardButton("⬅️ Назад", callback_data="menu_main")],
            ]),
        )
        return

    if data == "pay_forever":
        await create_order(update, context, plan="forever")
        return

    if data == "pay_day":
        context.user_data["await_days"] = True
        await query.edit_message_text(
            "<b>📅 Оплата на N дней</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"Цена за 1 день: <b>{PRICE_DAY_RUB} ₽</b>\n"
            f"Цена за N дней: <b>{PRICE_DAY_RUB} ₽ × N</b>\n\n"
            f"Напиши <b>число дней</b> (1–365):",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Назад", callback_data="menu_pay")],
            ]),
        )
        return

    if data == "pay_stars":
        await query.edit_message_text(
            "<b>⭐ Оплата Telegram Stars</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Выбери план:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(f"♾️ Forever — {stars_for_rub(PRICE_FOREVER_RUB)} ⭐", callback_data="stars_plan:forever")],
                [InlineKeyboardButton(f"📅 1 день — {stars_for_rub(PRICE_DAY_RUB)} ⭐", callback_data="stars_plan:day")],
                [InlineKeyboardButton("⬅️ Назад", callback_data="menu_pay")],
            ]),
        )
        return

    if data.startswith("stars_plan:"):
        plan = data.split(":", 1)[1]
        if plan == "forever":
            await send_stars_invoice(update, context, "forever")
        else:
            await send_stars_invoice(update, context, "day", 1)
        return

    if data == "pay_card":
        card_num = CARD_NUMBER.replace(" ", "")
        formatted = " ".join(card_num[i:i+4] for i in range(0, len(card_num), 4))
        await query.edit_message_text(
            f"<b>💳 Прямой перевод на карту</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🏦 <b>Банк:</b> {CARD_BANK}\n"
            f"👤 <b>Получатель:</b> {CARD_HOLDER}\n"
            f"💳 <b>Номер карты:</b>\n<code>{formatted}</code>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"<b>⚠️ Важно:</b>\n"
            f"• Переводи <b>точно</b> сумму из прайса\n"
            f"• <b>Не указывай</b> комментарий к переводу\n"
            f"• После перевода — напиши @{DEV_USERNAME}\n"
            f"• Пришли <b>чек</b> и <b>свой игровой ID</b>\n\n"
            f"<i>Номер карты — только для перевода. Не сохраняй его.</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Я перевёл", callback_data="pay_done")],
                [InlineKeyboardButton("⬅️ Назад", callback_data="menu_pay")],
            ]),
        )
        return

    if data == "pay_done":
        await query.edit_message_text(
            "<b>✅ Спасибо!</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Напиши разработчику и пришли:\n"
            "• 📸 <b>чек</b> об оплате\n"
            "• 🆔 <b>игровой ID</b>\n"
            "• 📦 <b>что покупаешь</b> (Forever / N дней)\n\n"
            f"👤 @{DEV_USERNAME}",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💬 Написать разработчику", url=DEV_URL)],
                [InlineKeyboardButton("⬅️ Назад", callback_data="menu_pay")],
            ]),
        )
        return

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
    chat_id = update.effective_chat.id

    if is_admin(chat_id):
        if text == "🛠 Админ-панель":
            await admin_command(update, context)
            return
        if text == "📋 Аккаунты":
            await admin_accounts(update, context)
            return
        if text == "🧾 Заказы":
            await admin_orders_list(update, context)
            return
        if text == "👥 Онлайн":
            await admin_online(update, context)
            return

    if context.user_data.get("await_days") and text.isdigit():
        days = int(text)
        if days < 1 or days > 365:
            await update.message.reply_text("❌ Введи число от 1 до 365.")
            return
        context.user_data["await_days"] = False
        await create_order(update, context, plan="day", days=days)
        return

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
        return

    if is_admin(chat_id):
        oid = context.user_data.get("reply_to")
        if oid and text and not text.startswith("/"):
            order = orders.get(oid)
            if order:
                try:
                    await context.bot.send_message(
                        chat_id=order["chat_id"],
                        text=(
                            f"<b>💬 Сообщение от разработчика</b>\n"
                            f"━━━━━━━━━━━━━━━━━━\n"
                            f"{text}"
                        ),
                        parse_mode="HTML",
                    )
                    await update.message.reply_text(
                        f"✅ Отправлено клиенту <code>{order['chat_id']}</code>",
                        parse_mode="HTML",
                    )
                except Exception as e:
                    await update.message.reply_text(f"❌ Ошибка: {e}")
                context.user_data["reply_to"] = None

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
    if player_id in banned:
        return jsonify({"bound": False, "banned": True}), 200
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

    if player_id in banned:
        return jsonify({"ok": False, "banned": True}), 403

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
    if player_id in banned:
        return jsonify({"ok": False, "banned": True}), 403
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
        application.add_handler(CommandHandler("testorder", testorder_command))
        application.add_handler(CommandHandler("cancel", cancel_command))
        application.add_handler(CommandHandler("admin", admin_command))
        application.add_handler(PreCheckoutQueryHandler(pre_checkout))
        application.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
        application.add_handler(CallbackQueryHandler(button_callback))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bottom_buttons_handler))
        logger.info("Telegram бот запущен (polling)...")
        application.run_polling(allowed_updates=Update.ALL_TYPES)
