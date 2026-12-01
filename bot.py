import json
import os
import asyncio
from datetime import datetime, timedelta, time
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    PicklePersistence,
)

# ---------- Пути и данные ----------
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

SCHEDULE_PATH = DATA_DIR / "schedule.json"

if not SCHEDULE_PATH.exists():
    default_path = Path(__file__).resolve().parent / "schedule.json"
    if default_path.exists():
        SCHEDULE_PATH.write_bytes(default_path.read_bytes())

with SCHEDULE_PATH.open(encoding="utf-8") as f:
    SCHEDULE = json.load(f)

GROUPS = list(SCHEDULE.keys())
WEEKDAYS_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]

# ---------- Админы ----------
ADMIN_IDS = set()
for x in os.getenv("ADMIN_IDS", "").split(","):
    x = x.strip()
    if x.isdigit():
        ADMIN_IDS.add(int(x))

def is_admin(chat_id: int) -> bool:
    return chat_id in ADMIN_IDS

# ---------- Утилиты ----------
def get_today_key() -> str:
    return WEEKDAYS_RU[datetime.now().weekday()]

def get_tomorrow_key() -> str:
    return WEEKDAYS_RU[(datetime.now() + timedelta(days=1)).weekday()]

def save_schedule():
    """Атомарная запись schedule.json."""
    tmp = SCHEDULE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(SCHEDULE, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, SCHEDULE_PATH)

def format_pair(pair: dict) -> str:
    pair_num = pair.get("pair_number", "?")
    lines = [f"*{pair_num} пара.* {pair['subject']}"]
    lines.append(f"⏰ {pair['start']}–{pair['end']}")
    if "half1_start" in pair:
        lines.append(
            f"   1-я: {pair['half1_start']}–{pair['half1_end']}\n"
            f"   2-я: {pair['half2_start']}–{pair['half2_end']}"
        )
    lines.append(f"🚪 {pair['room']}")
    return "\n".join(lines)

def format_day(group: str, day_key: str) -> str:
    day_pairs = SCHEDULE.get(group, {}).get(day_key)
    if not day_pairs:
        return f"📅 *{day_key}* — пар нет."
    lines = [f"📅 *{day_key}* — группа *{group}*\n"]
    for pair in day_pairs:
        lines.append(format_pair(pair))
        lines.append("")
    return "\n".join(lines).strip()

def parse_pair_start(pair: dict) -> datetime:
    today = datetime.now().date()
    h, m = map(int, pair["start"].split(":"))
    return datetime.combine(today, time(h, m))

def get_current_and_next_pairs(group: str):
    today_key = get_today_key()
    day_pairs = SCHEDULE.get(group, {}).get(today_key, [])
    if not day_pairs:
        return None, None
    now = datetime.now()
    current = None
    next_pair = None
    for pair in day_pairs:
        start_dt = parse_pair_start(pair)
        h, m = map(int, pair["end"].split(":"))
        end_dt = datetime.combine(now.date(), time(h, m))
        if start_dt <= now <= end_dt:
            current = pair
        elif start_dt > now and next_pair is None:
            next_pair = pair
            break
    return current, next_pair

# ---------- Пользовательские хэндлеры ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [[InlineKeyboardButton(g, callback_data=f"group:{g}")] for g in GROUPS]
    await update.message.reply_text(
        "Привет! Выбери свою группу:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )

async def choose_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    group = query.data.split(":", 1)[1]
    context.user_data["group"] = group
    await query.edit_message_text(
        f"Группа *{group}* сохранена. Команды:\n"
        f"/today — сегодня\n/next — следующая\n/tomorrow — завтра",
        parse_mode="Markdown",
    )

async def today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    group = context.user_data.get("group")
    if not group:
        return await update.message.reply_text("Сначала /start и выбери группу.")
    await update.message.reply_text(format_day(group, get_today_key()), parse_mode="Markdown")

async def tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    group = context.user_data.get("group")
    if not group:
        return await update.message.reply_text("Сначала /start и выбери группу.")
    await update.message.reply_text(format_day(group, get_tomorrow_key()), parse_mode="Markdown")

async def next_pair(update: Update, context: ContextTypes.DEFAULT_TYPE):
    group = context.user_data.get("group")
    if not group:
        return await update.message.reply_text("Сначала /start и выбери группу.")
    _, next_p = get_current_and_next_pairs(group)
    if not next_p:
        return await update.message.reply_text("На сегодня пар больше нет.")
    now = datetime.now()
    delta = parse_pair_start(next_p) - now
    mins = int(delta.total_seconds() // 60)
    h, m = mins // 60, mins % 60
    await update.message.reply_text(
        f"🔔 Следующая через *{h} ч {m} мин*\n\n" + format_pair(next_p),
        parse_mode="Markdown",
    )

# ---------- Рассылка в 22:00 ----------
async def send_daily_summary(context: ContextTypes.DEFAULT_TYPE):
    tomorrow_key = get_tomorrow_key()
    # Собираем всех пользователей из persistence
    for chat_id, ud in context.application.user_data.items():
        if not ud:
            continue
        group = ud.get("group")
        if not group:
            continue
        text = format_day(group, tomorrow_key)
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"🌙 *Расписание на завтра*\n\n{text}",
                parse_mode="Markdown",
            )
        except Exception as e:
            print(f"Не удалось отправить {chat_id}: {e}")
        await asyncio.sleep(0.05)

# ---------- Админка ----------
async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return await update.message.reply_text("Нет доступа.")
    kb = [
        [InlineKeyboardButton("📋 Расписание по группам", callback_data="adm:groups")],
        [InlineKeyboardButton("📢 Рассылка", callback_data="adm:broadcast")],
        [InlineKeyboardButton("👥 Статистика", callback_data="adm:stats")],
    ]
    await update.message.reply_text(
        "🛠 *Админ-панель*",
        reply_markup=InlineKeyboardMarkup(kb),
        parse_mode="Markdown",
    )

async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat_id = query.message.chat_id
    if not is_admin(chat_id):
        await query.answer("Нет доступа", show_alert=True)
        return
    data = query.data
    await query.answer()

    if data == "adm:groups":
        kb = [[InlineKeyboardButton(g, callback_data=f"adm:grp:{g}")] for g in GROUPS]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        await query.edit_message_text("Выбери группу:", reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("adm:grp:"):
        group = data.split(":", 2)[2]
        days = list(SCHEDULE[group].keys())
        kb = [[InlineKeyboardButton(d, callback_data=f"adm:day:{group}:{d}")] for d in days]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:groups")])
        await query.edit_message_text(f"📁 *{group}* — выбери день:", parse_mode="Markdown",
                                      reply_markup=InlineKeyboardMarkup(kb))

    elif data.startswith("adm:day:"):
        _, _, group, day = data.split(":", 3)
        pairs = SCHEDULE[group].get(day, [])
        if not pairs:
            text = f"*{group} — {day}*\n\nПар нет."
        else:
            text = f"*{group} — {day}*\n\n" + "\n\n".join(format_pair(p) for p in pairs)
        kb = [[InlineKeyboardButton("↩ К дням", callback_data=f"adm:grp:{group}")]]
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))

    elif data == "adm:stats":
        total = len([u for u in context.application.user_data if context.application.user_data[u]])
        by_group = {}
        for chat_id_, ud in context.application.user_data.items():
            if not ud: continue
            g = ud.get("group")
            if g:
                by_group[g] = by_group.get(g, 0) + 1
        text = f"👥 Всего пользователей: *{total}*\n\n"
        for g, n in sorted(by_group.items(), key=lambda x: -x[1]):
            text += f"• {g}: *{n}*\n"
        await query.edit_message_text(text, parse_mode="Markdown",
                                      reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩ Назад", callback_data="adm:back")]]))

    elif data == "adm:broadcast":
        await query.edit_message_text(
            "Отправь команду:\n\n`/broadcast all Текст`\nили\n`/broadcast 25Св-212 Текст`",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩ Назад", callback_data="adm:back")]]),
        )

    elif data == "adm:back":
        kb = [
            [InlineKeyboardButton("📋 Расписание по группам", callback_data="adm:groups")],
            [InlineKeyboardButton("📢 Рассылка", callback_data="adm:broadcast")],
            [InlineKeyboardButton("👥 Статистика", callback_data="adm:stats")],
        ]
        await query.edit_message_text("🛠 *Админ-панель*", parse_mode="Markdown",
                                      reply_markup=InlineKeyboardMarkup(kb))

async def broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        return
    args = context.args
    if len(args) < 2:
        return await update.message.reply_text("Формат: /broadcast all|ГРУППА Текст")
    target, text = args[0], " ".join(args[1:])
    sent = 0
    for cid, ud in context.application.user_data.items():
        if not ud:
            continue
        if target != "all" and ud.get("group") != target:
            continue
        try:
            await context.bot.send_message(chat_id=cid, text=f"📢 {text}")
            sent += 1
        except Exception as e:
            print(f"broadcast error {cid}: {e}")
        await asyncio.sleep(0.05)
    await update.message.reply_text(f"Отправлено: {sent}")

# ---------- Запуск ----------
def main():
    from app import keep_alive
    keep_alive()

    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("Нет BOT_TOKEN")

    persistence = PicklePersistence(filepath=str(DATA_DIR / "bot_data.pickle"))
    application = Application.builder().token(token).persistence(persistence).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("today", today))
    application.add_handler(CommandHandler("next", next_pair))
    application.add_handler(CommandHandler("tomorrow", tomorrow))
    application.add_handler(CallbackQueryHandler(choose_group, pattern="^group:"))
    application.add_handler(CommandHandler("admin", admin_panel))
    application.add_handler(CommandHandler("broadcast", broadcast))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern="^adm:"))

    jq = application.job_queue
    if jq:
        jq.run_daily(
            send_daily_summary,
            time=time(hour=22, minute=0, tzinfo=ZoneInfo("Europe/Moscow")),
            name="daily_summary",
        )

    print("Бот запущен.")
    application.run_polling()

if __name__ == "__main__":
    main()
