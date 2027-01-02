import os
import json
import asyncio
import threading
import logging
import time
import urllib.request
import urllib.error
import urllib.parse
import html as html_lib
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
ADMIN_ID = int(os.environ.get("ADMIN_ID", "6797419558"))
FUNPAY_URL = os.environ.get("FUNPAY_URL", "https://funpay.com/lots/offer?id=81731744")

CARD_NUMBER = os.environ.get("CARD_NUMBER", "2200153625177960")
CARD_HOLDER = os.environ.get("CARD_HOLDER", "Павел Ж.")
CARD_BANK = os.environ.get("CARD_BANK", "Альфа-Банк")

PRICE_FOREVER_RUB = 149
PRICE_DAY_RUB = 15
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
STAT_REQUEST_TTL = 150       # сколько секунд заявка на статистику остаётся активной
STAT_TIMEOUT_ONLINE = 30     # если игрок в сети — через 30 сек пишем, что пока не ответил (заявка ещё жива)
STAT_TIMEOUT_OFFLINE = 110   # если игрока нет в сети — пишем предупреждение, но ждём до конца TTL
DIRECT_STAT_COOLDOWN = 5     # не чаще раза в N сек шлём статистику без активной заявки (защита от дублей)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

bindings = {}
banned = set()
pending_stat_requests = {}
_stat_done = {}          # req_id -> время, когда заявку уже обработали (чтобы Redis не воскрешал её)
_last_direct_stat = {}   # player_id -> время последней отправки статистики без заявки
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
_pending_lock = threading.Lock()

# ================= NUMBER FORMATTING =================
SUFFIXES = [
    ("K", 1e3), ("M", 1e6), ("B", 1e9), ("T", 1e12),
    ("Qa", 1e15), ("Qi", 1e18), ("Sx", 1e21), ("Sp", 1e24),
    ("Oc", 1e27), ("No", 1e30), ("Dc", 1e33), ("Ud", 1e36),
    ("Dd", 1e39), ("Td", 1e42), ("Qd", 1e45), ("QA", 1e48),
]


def esc(value):
    return html_lib.escape(str(value if value is not None else ""), quote=False)


def format_num(val):
    if val is None:
        return "0"
    try:
        num = float(str(val).replace(",", "."))
    except (TypeError, ValueError):
        return str(val)
    if num == 0:
        return "0"
    sign = "-" if num < 0 else ""
    abs_num = abs(num)
    for suf, mult in reversed(SUFFIXES):
        if abs_num >= mult:
            return f"{sign}{abs_num / mult:.2f}{suf}"
    return f"{sign}{int(abs_num)}"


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


def calc_day_price(days: int):
    days = max(1, int(days))
    rub = PRICE_DAY_RUB * days
    rate = update_usd_rate()
    usd = round(rub / rate, 2)
    return rub, usd, days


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


# ================= PENDING STAT REQUESTS (memory + Redis) =================
PENDING_REDIS_KEY = "spts_pending_stats"


def _load_pending_from_redis():
    """Подтягиваем заявки на статистику из Redis (переживают перезапуск/несколько инстансов)."""
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return
    raw = _redis_cmd("get", PENDING_REDIS_KEY)
    if not raw or not raw.get("result"):
        return
    try:
        data = json.loads(raw["result"])
        if isinstance(data, dict):
            now = time.time()
            with _pending_lock:
                for k, v in data.items():
                    if not isinstance(v, dict):
                        continue
                    # уже отвечали на эту заявку или она протухла — не воскрешаем
                    if k in _stat_done:
                        continue
                    if now - v.get("ts", 0) > STAT_REQUEST_TTL:
                        continue
                    # локальная запись свежее? оставляем ту, что новее
                    cur = pending_stat_requests.get(k)
                    if not cur or (v.get("ts", 0) > cur.get("ts", 0)):
                        pending_stat_requests[k] = v
    except Exception as e:
        logger.error(f"pending redis parse error: {e}")


def _save_pending_to_redis():
    if not UPSTASH_URL or not UPSTASH_TOKEN:
        return
    try:
        with _pending_lock:
            data = json.dumps(pending_stat_requests)
        _redis_cmd("set", PENDING_REDIS_KEY, data)
    except Exception as e:
        logger.error(f"pending redis save error: {e}")


def _player_online(player_id):
    ts = last_seen.get(player_id)
    if not ts:
        return False
    return bool(online.get(player_id, False)) and (time.time() - ts) <= HEARTBEAT_TIMEOUT


def expire_stat_requests():
    now = time.time()
    changed = False
    with _pending_lock:
        for req_id in list(pending_stat_requests.keys()):
            if now - pending_stat_requests[req_id].get("ts", 0) > STAT_REQUEST_TTL:
                del pending_stat_requests[req_id]
                _stat_done[req_id] = now
                changed = True
        for rid in list(_stat_done.keys()):
            if now - _stat_done[rid] > STAT_REQUEST_TTL:
                del _stat_done[rid]
    if changed:
        _save_pending_to_redis()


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
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                resp.read()
            return True
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            logger.error(f"Telegram API error {e.code}: {body}")
            return False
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
        f"<b>{emoji} {esc(label)}</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🎮 <b>Игра:</b> {esc(game)}\n"
        f"👤 <b>Ник:</b> {esc(nick)}\n"
        f"🆔 <b>ID:</b> <code>{esc(player_id)}</code>\n"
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
            f"👤 <b>Ник:</b> {esc(nick)}\n"
            f"🆔 <b>Игровой ID:</b> <code>{esc(player_id)}</code>\n\n"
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
                is_on = _player_online(pid)
                online_mark = "🟢" if is_on else "⚪"
                ban_mark = " 🚫" if pid in banned else ""
                lines.append(f"{online_mark} <b>{esc(nick)}</b> — <code>{esc(pid)}</code>{ban_mark}")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=kb)
        return
    found = [(pid, data) for pid, data in bindings.items() if data.get("chat_id") == chat_id]
    if found:
        lines = ["<b>✅ Привязанные аккаунты:</b>", "━━━━━━━━━━━━━━━━━━"]
        for pid, data in found:
            is_on = _player_online(pid)
            online_mark = "🟢 в игре" if is_on else "⚪ не в сети"
            lines.append(f"👤 <b>{esc(data.get('nick') or 'Unknown')}</b> — <code>{esc(pid)}</code> — {online_mark}")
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
                f"👤 <b>{esc(found[0][1].get('nick') or 'Unknown')}</b> — <code>{esc(pid)}</code>\n\n"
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
    entry = {
        "chat_id": chat_id,
        "player_id": player_id,
        "ts": time.time(),
    }
    with _pending_lock:
        pending_stat_requests[req_id] = entry
    _save_pending_to_redis()

    is_online = _player_online(player_id)
    nick = (bindings.get(player_id) or {}).get("nick", "Unknown")

    if is_online:
        text = (
            f"<b>⏳ Запрос отправлен...</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Ник:</b> {esc(nick)}\n"
            f"🆔 <b>ID:</b> <code>{esc(player_id)}</code>\n"
            f"🟢 Игрок в игре — статистика придёт в течение ~10 секунд."
        )
        delay = STAT_TIMEOUT_ONLINE
    else:
        text = (
            f"<b>⏳ Запрос создан...</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Ник:</b> {esc(nick)}\n"
            f"🆔 <b>ID:</b> <code>{esc(player_id)}</code>\n"
            f"⚪ Игрок сейчас не в сети (нет сигнала от скрипта).\n"
            f"Как только он зайдёт в игру со скриптом — статистика придёт (ждём до {STAT_REQUEST_TTL} сек)."
        )
        delay = STAT_TIMEOUT_OFFLINE

    await message_obj.reply_text(text, parse_mode="HTML")

    timer = threading.Timer(delay, _notify_stat_timeout, args=(req_id,))
    timer.daemon = True
    timer.start()


def _notify_stat_timeout(req_id):
    # Важно: заявку НЕ удаляем — только предупреждаем. Если скрипт ответит позже
    # (в пределах STAT_REQUEST_TTL), статистика всё равно придёт.
    with _pending_lock:
        req = pending_stat_requests.get(req_id)
        if not req or req.get("notified"):
            return
        req["notified"] = True
        snapshot = dict(req)
    _save_pending_to_redis()
    chat_id = snapshot.get("chat_id")
    player_id = snapshot.get("player_id")
    nick = (bindings.get(player_id) or {}).get("nick", "Unknown")
    left = max(0, int(STAT_REQUEST_TTL - (time.time() - snapshot.get("ts", time.time()))))
    logger.info(
        f"stat timeout warning: req_id={req_id} player_id={player_id} "
        f"chat_id={chat_id} ttl_left={left}"
    )
    if _player_online(player_id):
        reason = "Скрипт в игре не ответил на запрос (проверь, что запущена свежая версия скрипта)."
    else:
        reason = "Игрок не в сети: нет сигнала от скрипта (игра закрыта или скрипт не запущен)."
    send_telegram_message(
        chat_id,
        f"<b>⌛ Статистика пока не пришла</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Ник:</b> {esc(nick)}\n"
        f"🆔 <b>ID:</b> <code>{esc(player_id)}</code>\n\n"
        f"{reason}\n"
        f"Заявка ещё активна {left} сек — если скрипт ответит, статистика придёт автоматически.",
    )


def build_order(chat_id, user_id, username, plan, days, price_rub, price_usd):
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
        "user_id": user_id,
        "username": username or "",
        "player_id": player_id,
        "nick": nick,
        "plan": plan,
        "days": days,
        "price_rub": price_rub,
        "price_usd": price_usd,
        "status": "pending",
        "ts": time.time(),
    }
    save_bindings()
    return oid, player_id, nick


async def create_order_from_message(message, user_id, username, plan="forever", days=1):
    chat_id = message.chat_id
    if plan == "forever":
        price = PRICE_FOREVER_RUB
        rate = update_usd_rate()
        price_usd = round(price / rate, 2)
        plan_label = "♾️ Навсегда"
        days_val = 0
        plan_key = "forever"
    else:
        price, price_usd, days = calc_day_price(days)
        plan_label = f"📅 {days} дн."
        days_val = days
        plan_key = f"day_{days}"

    oid, player_id, nick = build_order(
        chat_id, user_id, username, plan_key, days_val, price, price_usd
    )

    await message.reply_text(
        f"<b>🧾 Заказ создан</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
        f"📦 <b>План:</b> {plan_label}\n"
        f"💰 <b>Сумма:</b> {price} ₽ / ${price_usd}\n"
        f"👤 <b>Ник:</b> {esc(nick)}\n"
        f"🆔 <b>ID:</b> <code>{esc(player_id)}</code>\n\n"
        f"Выбери способ оплаты:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("💳 Перевод по номеру карты", callback_data=f"order_card:{oid}")],
            [InlineKeyboardButton("🛡 FunPay", url=FUNPAY_URL)],
        ]),
    )

    if ADMIN_ID:
        admin_text = (
            f"<b>🆕 Новый заказ</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
            f"📦 <b>План:</b> {plan_label}\n"
            f"💰 <b>Сумма:</b> {price} ₽ / ${price_usd}\n"
            f"👤 <b>Ник:</b> {esc(nick)}\n"
            f"🆔 <b>ID:</b> <code>{esc(player_id)}</code>\n"
            f"💬 <b>Chat ID:</b> <code>{chat_id}</code>\n"
            f"🔗 <b>Юзер:</b> @{esc(username or '—')}\n"
            f"🕒 <b>Время:</b> {local_time_str()}"
        )
        try:
            await message.get_bot().send_message(
                chat_id=ADMIN_ID,
                text=admin_text,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Подтвердить оплату", callback_data=f"order_ok:{oid}")],
                    [InlineKeyboardButton("❌ Отклонить", callback_data=f"order_no:{oid}")],
                    [InlineKeyboardButton("💬 Ответить клиенту", callback_data=f"order_reply:{oid}")],
                ]),
            )
        except Exception as e:
            logger.error(f"Не смог уведомить админа: {e}")
    logger.info(f"Создан заказ {oid} chat_id={chat_id} plan={plan_key}")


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
    await create_order_from_message(
        update.message,
        update.effective_user.id,
        update.effective_user.username,
        plan="forever" if plan == "forever" else "day",
        days=days,
    )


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
            online_mark = "🟢" if _player_online(pid) else "⚪"
            ban_mark = " 🚫" if pid in banned else ""
            lines.append(f"{online_mark} <b>{esc(nick)}</b> — <code>{esc(pid)}</code>{ban_mark}")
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
        online_mark = "🟢" if _player_online(pid) else "⚪"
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
                f"<code>{oid}</code> — {esc(o.get('plan'))} — {esc(o.get('price_rub'))} ₽ — "
                f"<b>{esc(o.get('status'))}</b> — {esc(o.get('nick'))}"
            )
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def admin_online(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return
    lines = ["<b>🟢 Онлайн сейчас</b>", "━━━━━━━━━━━━━━━━━━"]
    count = 0
    for pid, d in bindings.items():
        if _player_online(pid):
            count += 1
            nick = d.get("nick") or "Unknown"
            ban_mark = " 🚫" if pid in banned else ""
            lines.append(f"🟢 <b>{esc(nick)}</b> — <code>{esc(pid)}</code>{ban_mark}")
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


def card_details_text(order):
    card_num = CARD_NUMBER.replace(" ", "")
    formatted = " ".join(card_num[i:i+4] for i in range(0, len(card_num), 4))
    days_line = f"📅 <b>Дней:</b> {order.get('days', 0)}\n" if order.get("days", 0) else ""
    return (
        f"<b>💳 Перевод по номеру карты</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🆔 <b>Заказ:</b> <code>{order['id']}</code>\n"
        f"{days_line}"
        f"💰 <b>Сумма:</b> {order['price_rub']} ₽ / ${order['price_usd']}\n"
        f"🏦 <b>Банк:</b> {CARD_BANK}\n"
        f"👤 <b>Получатель:</b> {CARD_HOLDER}\n"
        f"💳 <b>Карта:</b>\n<code>{formatted}</code>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<b>⚠️ Важно:</b>\n"
        f"• Переводи <b>точно</b> сумму\n"
        f"• <b>Не указывай</b> комментарий к переводу\n"
        f"• После перевода — напиши @{DEV_USERNAME}\n"
        f"• Пришли <b>чек</b> и <b>свой игровой ID</b>\n\n"
        f"<i>Номер карты — только для перевода. Не сохраняй его.</i>"
    )


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id

    if data.startswith("order_card:"):
        oid = data.split(":", 1)[1]
        order = orders.get(oid)
        if not order:
            await query.edit_message_text("❌ Заказ не найден.")
            return
        await query.edit_message_text(
            card_details_text(order),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Я перевёл", callback_data=f"order_done:{oid}")],
                [InlineKeyboardButton("⬅️ Назад", callback_data=f"order_back:{oid}")],
            ]),
        )
        return

    if data.startswith("order_done:"):
        oid = data.split(":", 1)[1]
        order = orders.get(oid)
        if not order:
            await query.edit_message_text("❌ Заказ не найден.")
            return
        await query.edit_message_text(
            f"<b>✅ Спасибо!</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
            f"Напиши разработчику @{DEV_USERNAME} и пришли:\n"
            f"• 📸 <b>чек</b> об оплате\n"
            f"• 🆔 <b>игровой ID</b>\n"
            f"• 📦 <b>что покупаешь</b>\n\n"
            f"После проверки заказ будет подтверждён.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💬 Написать разработчику", url=DEV_URL)],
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
            f"📦 {esc(order['plan'])} — {order['price_rub']} ₽\n"
            f"Статус: <b>{esc(order['status'])}</b>\n\n"
            f"Выбери способ оплаты:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💳 Перевод по номеру карты", callback_data=f"order_card:{oid}")],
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
            f"👤 {esc(order['nick'])} — <code>{esc(order['player_id'])}</code>\n"
            f"📦 {esc(order['plan'])} — {order['price_rub']} ₽",
            parse_mode="HTML",
        )
        try:
            await context.bot.send_message(
                chat_id=order["chat_id"],
                text=(
                    f"<b>✅ Оплата подтверждена!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━\n"
                    f"🆔 <b>Заказ:</b> <code>{oid}</code>\n"
                    f"📦 <b>План:</b> {esc(order['plan'])}\n"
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
            f"👤 {esc(order['nick'])} — <code>{esc(order['player_id'])}</code>",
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
            online_mark = "🟢" if _player_online(pid) else "⚪"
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
        online_mark = "🟢 Онлайн" if _player_online(pid) else "⚪ Оффлайн"
        ban_mark = "🚫 Забанен" if pid in banned else "✅ Активен"
        await query.edit_message_text(
            f"<b>👤 Аккаунт</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🆔 <b>ID:</b> <code>{esc(pid)}</code>\n"
            f"👤 <b>Ник:</b> {esc(nick)}\n"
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
            f"🚫 <b>Забанен</b> <code>{esc(pid)}</code>",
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
            f"✅ <b>Разбанен</b> <code>{esc(pid)}</code>",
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
            f"🗑 <b>Отвязан</b> <code>{esc(pid)}</code>",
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
                    f"<code>{oid}</code> — {esc(o.get('plan'))} — {esc(o.get('price_rub'))} ₽ — "
                    f"<b>{esc(o.get('status'))}</b> — {esc(o.get('nick'))}"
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
            "Выбери тариф:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("♾️ Навсегда", callback_data="pay_forever")],
                [InlineKeyboardButton("📅 N дней", callback_data="pay_day")],
                [InlineKeyboardButton("⬅️ Назад", callback_data="menu_main")],
            ]),
        )
        return

    if data == "pay_forever":
        await create_order_from_message(
            query.message,
            query.from_user.id,
            query.from_user.username,
            plan="forever",
        )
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
                    f"👤 <b>{esc(found[0][1].get('nick') or 'Unknown')}</b> — <code>{esc(pid)}</code>\n\n"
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
                f"👤 <b>{esc(d.get('nick') or 'Unknown')}</b> — <code>{esc(pid)}</code>\n\n"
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
        await create_order_from_message(
            update.message,
            update.effective_user.id,
            update.effective_user.username,
            plan="day",
            days=days,
        )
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
                            f"{esc(text)}"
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


@app.route("/diag")
def diag():
    """Диагностика: сколько привязано, кто онлайн, сколько заявок на статистику ждёт."""
    expire_stat_requests()
    with _pending_lock:
        pending = list(pending_stat_requests.keys())
    return jsonify({
        "bindings": len(bindings),
        "online": [pid for pid in bindings.keys() if _player_online(pid)],
        "pending_stats": pending,
        "redis": bool(UPSTASH_URL and UPSTASH_TOKEN),
    }), 200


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

    # заявки на статистику могут лежать в Redis (переживают перезапуск/несколько инстансов)
    _load_pending_from_redis()
    expire_stat_requests()
    pending = []
    with _pending_lock:
        for req_id, req in list(pending_stat_requests.items()):
            if str(req.get("player_id", "")) == player_id:
                pending.append(req_id)
    pending.sort(key=lambda rid: pending_stat_requests.get(rid, {}).get("ts", 0))

    nick = data.get("nick")
    if nick and player_id in bindings:
        if bindings[player_id].get("nick") in (None, "", "Unknown"):
            bindings[player_id]["nick"] = nick
            save_bindings()
            logger.info(f"Обновлён ник для player_id={player_id}: {nick}")

    if pending:
        logger.info(f"Heartbeat: player_id={player_id} забирает заявки на статистику: {pending}")
    return jsonify({"ok": True, "pending_stats": pending}), 200


@app.route("/stat_response", methods=["POST"])
def stat_response():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    req_id = str(data.get("request_id") or data.get("req_id") or "")
    player_id = str(data.get("player_id", ""))
    fs = format_num(data.get("fs", 0))
    bt = format_num(data.get("bt", 0))
    pp = format_num(data.get("pp", 0))

    logger.info(
        f"stat_response: request_id={req_id!r} player_id={player_id!r} "
        f"fs={data.get('fs')!r} bt={data.get('bt')!r} pp={data.get('pp')!r}"
    )

    # подтягиваем заявки из Redis и ищем нужную (по request_id, иначе — самая старая для этого игрока)
    _load_pending_from_redis()
    req = None
    matched_by = None
    already_done = False
    with _pending_lock:
        now = time.time()
        if req_id and req_id in pending_stat_requests:
            req = pending_stat_requests.pop(req_id)
            _stat_done[req_id] = now
            matched_by = "request_id"
        elif player_id:
            candidates = [
                (rid, r) for rid, r in pending_stat_requests.items()
                if str(r.get("player_id", "")) == player_id
            ]
            if candidates:
                candidates.sort(key=lambda pair: pair[1].get("ts", 0))
                rid, req = candidates[0]
                pending_stat_requests.pop(rid, None)
                _stat_done[rid] = now
                if req_id:
                    _stat_done[req_id] = now
                matched_by = f"player_id->{rid}"
        if req_id and req_id in _stat_done:
            already_done = True
    _save_pending_to_redis()

    # Дубликат ответа (например, скрипт повторил отправку) — не шлём сообщение ещё раз
    if not req and already_done:
        logger.info(f"stat_response: дубликат request_id={req_id!r}, игнорирую")
        return jsonify({"ok": True, "duplicate": True}), 200

    # Заявки нет (протухла/потерялась при рестарте/несколько инстансов без Redis):
    # всё равно отправляем статистику в чат, привязанный к игроку.
    if not req and player_id:
        bound = bindings.get(player_id)
        if bound and bound.get("chat_id") is not None:
            now = time.time()
            last = _last_direct_stat.get(player_id, 0)
            if now - last >= DIRECT_STAT_COOLDOWN:
                _last_direct_stat[player_id] = now
                req = {"chat_id": bound["chat_id"], "player_id": player_id}
                matched_by = "binding"
            else:
                logger.info(f"stat_response: прямой ответ для {player_id} подавлен (cooldown)")
                return jsonify({"ok": True, "duplicate": True}), 200

    if not req:
        logger.warning(f"stat_response: нет заявки и нет привязки для player_id={player_id!r}")
        return jsonify({"error": "unknown request_id"}), 404

    logger.info(f"stat_response: matched by {matched_by}")

    chat_id = req["chat_id"]
    pid = str(req.get("player_id") or player_id)
    nick = (bindings.get(pid) or {}).get("nick", "Unknown")

    text = (
        f"<b>📊 Статистика игрока</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>Ник:</b> {esc(nick)}\n"
        f"🆔 <b>ID:</b> <code>{esc(pid)}</code>\n\n"
        f"💪 <b>Fist Strength (FS):</b> <code>{esc(fs)}</code>\n"
        f"🛡️ <b>Body Toughness (BT):</b> <code>{esc(bt)}</code>\n"
        f"🔮 <b>Psychic Power (PP):</b> <code>{esc(pp)}</code>\n"
        f"🕒 <b>Время:</b> {local_time_str()}"
    )
    ok = send_telegram_message(chat_id, text)
    if not ok:
        logger.error(f"stat_response: не удалось отправить сообщение chat_id={chat_id}")
        return jsonify({"error": "telegram send failed"}), 500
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
            expire_stat_requests()
        except Exception as e:
            logger.error(f"Ошибка watchdog: {e}")


def run_flask():
    logger.info(f"Flask сервер запущен на порту {PORT}")
    app.run(host="0.0.0.0", port=PORT, use_reloader=False, threaded=True)


if __name__ == "__main__":
    load_bindings()
    _load_pending_from_redis()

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
        application.add_handler(CallbackQueryHandler(button_callback))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bottom_buttons_handler))
        logger.info("Telegram бот запущен (polling)...")
        application.run_polling(allowed_updates=Update.ALL_TYPES)
