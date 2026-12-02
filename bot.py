import json
import os
import asyncio
import logging
from datetime import datetime, timedelta, time
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    Message,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, PicklePersistence,
)

# ---------- Логирование ----------
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

# ---------- Пути ----------
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
SCHEDULE_PATH = DATA_DIR / "schedule.json"

if not SCHEDULE_PATH.exists():
    default = Path(__file__).resolve().parent / "schedule.json"
    if default.exists():
        SCHEDULE_PATH.write_bytes(default.read_bytes())

with SCHEDULE_PATH.open(encoding="utf-8") as f:
    SCHEDULE = json.load(f)

GROUPS = list(SCHEDULE.keys())
WEEKDAYS_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
MONTHS_RU = ["января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря"]

TZ = ZoneInfo("Europe/Moscow")

ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
def is_admin(chat_id: int) -> bool: return chat_id in ADMIN_IDS

# ---------- Утилиты ----------
def today_key() -> str: return WEEKDAYS_RU[datetime.now(TZ).weekday()]
def tomorrow_key() -> str:
    return WEEKDAYS_RU[(datetime.now(TZ) + timedelta(days=1)).weekday()]

def today_label() -> str:
    d = datetime.now(TZ)
    return f"Сегодня — {WEEKDAYS_RU[d.weekday()]}, {d.day} {MONTHS_RU[d.month-1]}"

def tomorrow_label() -> str:
    d = datetime.now(TZ) + timedelta(days=1)
    return f"Завтра — {WEEKDAYS_RU[d.weekday()]}, {d.day} {MONTHS_RU[d.month-1]}"

def save_schedule():
    tmp = SCHEDULE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(SCHEDULE, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, SCHEDULE_PATH)

def format_pair(p: dict) -> str:
    num = p.get("pair_number", "?")
    s = f"*{num} пара.* {p['subject']}\n⏰ {p['start']}–{p['end']}"
    if "half1_start" in p:
        s += (f"\n   1-я: {p['half1_start']}–{p['half1_end']}"
              f"\n   2-я: {p['half2_start']}–{p['half2_end']}")
    s += f"\n🚪 {p['room']}"
    return s

def format_day(group: str, day_key: str, label: str = "") -> str:
    pairs = SCHEDULE.get(group, {}).get(day_key, [])
    if not pairs:
        return f"📅 {label}\n\nПар нет."
    body = "\n\n".join(format_pair(p) for p in pairs)
    return f"📅 *{label}*\nГруппа: *{group}*\n\n{body}"

def format_week(group: str) -> str:
    out = [f"📅 *Расписание на неделю* — *{group}*\n"]
    for day in WEEKDAYS_RU[:6]:
        pairs = SCHEDULE.get(group, {}).get(day, [])
        if not pairs:
            out.append(f"*{day}* — пар нет\n")
            continue
        out.append(f"*{day}*")
        for p in pairs:
            num = p.get("pair_number", "?")
            out.append(f"  {num}. {p['start']}–{p['end']} — {p['subject']} ({p['room']})")
        out.append("")
    return "\n".join(out)

def parse_start(p: dict) -> datetime:
    h, m = map(int, p["start"].split(":"))
    return datetime.combine(datetime.now(TZ).date(), time(h, m, tzinfo=TZ))

def current_and_next(group: str):
    pairs = SCHEDULE.get(group, {}).get(today_key(), [])
    if not pairs: return None, None
    now = datetime.now(TZ)
    cur, nxt = None, None
    for p in pairs:
        s, e = parse_start(p), datetime.combine(
            now.date(), time(*map(int, p["end"].split(":")), tzinfo=TZ))
        if s <= now <= e: cur = p
        elif s > now and not nxt:
            nxt = p; break
    return cur, nxt

# ---------- Удаление сообщений ----------
async def delete_later(context: ContextTypes.DEFAULT_TYPE):
    msg: Message = context.job.data
    try:
        await msg.delete()
    except Exception:
        pass

def schedule_delete(context: ContextTypes.DEFAULT_TYPE, msg: Message, delay: int = 600):
    context.job_queue.run_once(delete_later, when=delay, data=msg,
                               name=f"del_{msg.message_id}")

# ---------- Хэндлеры ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = [
        [InlineKeyboardButton("📅 Сегодня", callback_data="cmd:today"),
         InlineKeyboardButton("📅 Завтра", callback_data="cmd:tomorrow")],
        [InlineKeyboardButton("⏭ Следующая", callback_data="cmd:next"),
         InlineKeyboardButton("🗓 На неделю", callback_data="cmd:week")],
        [InlineKeyboardButton("👥 Моя группа", callback_data="cmd:group")],
    ]
    text = ("Привет! Я показываю расписание.\n"
            f"{today_label()}\n\n"
            "Выбери действие или сначала настрой группу.")
    # /start — НЕ удаляем
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(kb))

async def cmd_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data

    if data == "cmd:today":
        await send_today(q.message.chat_id, context)
    elif data == "cmd:tomorrow":
        await send_tomorrow(q.message.chat_id, context)
    elif data == "cmd:next":
        await send_next(q.message.chat_id, context)
    elif data == "cmd:week":
        await send_week(q.message.chat_id, context)
    elif data == "cmd:group":
        await send_group_picker(q.message.chat_id, context)

async def choose_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    group = q.data.split(":", 1)[1]
    context.user_data["group"] = group
    msg = await q.edit_message_text(
        f"✅ Группа *{group}* сохранена.\n{context.user_data.get('group')}",
        parse_mode="Markdown",
    )
    schedule_delete(context, msg)

async def send_group_picker(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    kb = [[InlineKeyboardButton(g, callback_data=f"group:{g}")] for g in GROUPS]
    msg = await context.bot.send_message(chat_id, "Выбери группу:",
                                          reply_markup=InlineKeyboardMarkup(kb))
    schedule_delete(context, msg)

async def send_today(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    group = context.user_data.get("group")
    if not group:
        return await context.bot.send_message(chat_id, "Сначала выбери группу: /start")
    msg = await context.bot.send_message(
        chat_id, format_day(group, today_key(), today_label()),
        parse_mode="Markdown")
    schedule_delete(context, msg)

async def send_tomorrow(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    group = context.user_data.get("group")
    if not group:
        return await context.bot.send_message(chat_id, "Сначала выбери группу: /start")
    msg = await context.bot.send_message(
        chat_id, format_day(group, tomorrow_key(), tomorrow_label()),
        parse_mode="Markdown")
    schedule_delete(context, msg)

async def send_next(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    group = context.user_data.get("group")
    if not group:
        return await context.bot.send_message(chat_id, "Сначала выбери группу: /start")
    _, nxt = current_and_next(group)
    if not nxt:
        msg = await context.bot.send_message(chat_id, "На сегодня пар больше нет.")
        return schedule_delete(context, msg)
    delta = parse_start(nxt) - datetime.now(TZ)
    mins = int(delta.total_seconds() // 60)
    h, m = mins // 60, mins % 60
    msg = await context.bot.send_message(
        chat_id,
        f"⏭ Через *{h} ч {m} мин*\n\n{format_pair(nxt)}",
        parse_mode="Markdown")
    schedule_delete(context, msg)

async def send_week(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    group = context.user_data.get("group")
    if not group:
        return await context.bot.send_message(chat_id, "Сначала выбери группу: /start")
    msg = await context.bot.send_message(
        chat_id, format_week(group), parse_mode="Markdown")
    schedule_delete(context, msg)

# Команды-обёртки
async def cmd_today(update, context): await send_today(update.effective_chat.id, context)
async def cmd_tomorrow(update, context): await send_tomorrow(update.effective_chat.id, context)
async def cmd_next(update, context): await send_next(update.effective_chat.id, context)
async def cmd_week(update, context): await send_week(update.effective_chat.id, context)

# ---------- Рассылка в 22:00 ----------
async def send_daily_summary(context: ContextTypes.DEFAULT_TYPE):
    for chat_id, ud in list(context.application.user_data.items()):
        if not ud: continue
        group = ud.get("group")
        if not group: continue
        text = f"🌙 {tomorrow_label()}\n\n{format_day(group, tomorrow_key(), tomorrow_label())}"
        try:
            await context.bot.send_message(chat_id, text, parse_mode="Markdown")
        except Exception as e:
            logging.warning(f"Ошибка рассылки {chat_id}: {e}")
        await asyncio.sleep(0.05)

# ---------- Напоминание за 5 минут ----------
async def remind_5min(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    chat_id, pair = data["chat_id"], data["pair"]
    text = f"⏰ *Через 5 минут* начнётся пара!\n\n{format_pair(pair)}"
    try:
        await context.bot.send_message(chat_id, text, parse_mode="Markdown")
    except Exception as e:
        logging.warning(f"remind_5min {chat_id}: {e}")

def schedule_reminders(application: Application, chat_id: int, group: str):
    """Ставим напоминания за 5 минут до каждой пары на сегодня."""
    now = datetime.now(TZ)
    for p in SCHEDULE.get(group, {}).get(today_key(), []):
        remind = parse_start(p) - timedelta(minutes=5)
        if remind <= now: continue
        name = f"r5_{chat_id}_{p['start']}"
        for job in application.job_queue.get_jobs_by_name(name):
            job.schedule_removal()
        application.job_queue.run_once(
            remind_5min, when=remind,
            data={"chat_id": chat_id, "pair": p}, name=name,
        )

async def on_group_picked_remind(update, context):
    q = update.callback_query
    chat_id = q.message.chat_id
    group = context.user_data.get("group")
    if group:
        schedule_reminders(context.application, chat_id, group)

# ---------- Админка (кнопки) ----------
async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        return await update.message.reply_text("Нет доступа.")
    kb = [
        [InlineKeyboardButton("📋 По группам", callback_data="adm:groups")],
        [InlineKeyboardButton("📢 Рассылка", callback_data="adm:broadcast")],
        [InlineKeyboardButton("👥 Статистика", callback_data="adm:stats")],
    ]
    await update.message.reply_text("🛠 *Админ-панель*", parse_mode="Markdown",
                                    reply_markup=InlineKeyboardMarkup(kb))

async def admin_callback(update, context):
    q = update.callback_query
    if not is_admin(q.message.chat_id):
        return await q.answer("Нет доступа", show_alert=True)
    await q.answer()
    data = q.data
    if data == "adm:groups":
        kb = [[InlineKeyboardButton(g, callback_data=f"adm:grp:{g}")] for g in GROUPS]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        await q.edit_message_text("Выбери группу:", reply_markup=InlineKeyboardMarkup(kb))
    elif data.startswith("adm:grp:"):
        group = data.split(":", 2)[2]
        kb = [[InlineKeyboardButton(d, callback_data=f"adm:day:{group}:{d}")]
              for d in WEEKDAYS_RU[:6]]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:groups")])
        await q.edit_message_text(f"📁 *{group}*", parse_mode="Markdown",
                                  reply_markup=InlineKeyboardMarkup(kb))
    elif data.startswith("adm:day:"):
        _, _, group, day = data.split(":", 3)
        pairs = SCHEDULE.get(group, {}).get(day, [])
        text = "\n\n".join(format_pair(p) for p in pairs) if pairs else "Пар нет."
        kb = [[InlineKeyboardButton("↩ К дням", callback_data=f"adm:grp:{group}")]]
        await q.edit_message_text(f"*{group} — {day}*\n\n{text}",
                                  parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
    elif data == "adm:stats":
        total = sum(1 for u in context.application.user_data if u)
        by_group = {}
        for _, ud in context.application.user_data.items():
            if ud and ud.get("group"):
                by_group[ud["group"]] = by_group.get(ud["group"], 0) + 1
        text = f"👥 Всего: *{total}*\n\n"
        for g, n in sorted(by_group.items(), key=lambda x: -x[1]):
            text += f"• {g}: *{n}*\n"
        await q.edit_message_text(text, parse_mode="Markdown",
                                  reply_markup=InlineKeyboardMarkup(
                                      [[InlineKeyboardButton("↩ Назад", callback_data="adm:back")]]))
    elif data == "adm:broadcast":
        await q.edit_message_text(
            "Отправь:\n`/broadcast all Текст`\nили\n`/broadcast 25Св-212 Текст`",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩ Назад", callback_data="adm:back")]]))
    elif data == "adm:back":
        kb = [
            [InlineKeyboardButton("📋 По группам", callback_data="adm:groups")],
            [InlineKeyboardButton("📢 Рассылка", callback_data="adm:broadcast")],
            [InlineKeyboardButton("👥 Статистика", callback_data="adm:stats")],
        ]
        await q.edit_message_text("🛠 *Админ-панель*", parse_mode="Markdown",
                                  reply_markup=InlineKeyboardMarkup(kb))

async def broadcast(update, context):
    if not is_admin(update.effective_chat.id): return
    args = context.args
    if len(args) < 2:
        return await update.message.reply_text("Формат: /broadcast all|ГРУППА Текст")
    target, text = args[0], " ".join(args[1:])
    sent = 0
    for cid, ud in list(context.application.user_data.items()):
        if not ud: continue
        if target != "all" and ud.get("group") != target: continue
        try:
            await context.bot.send_message(cid, f"📢 {text}")
            sent += 1
        except Exception as e:
            logging.warning(f"broadcast {cid}: {e}")
        await asyncio.sleep(0.05)
    await update.message.reply_text(f"Отправлено: {sent}")

# ---------- main ----------
def main():
    from app import keep_alive
    keep_alive()

    token = os.getenv("BOT_TOKEN")
    if not token: raise RuntimeError("Нет BOT_TOKEN")

    persistence = PicklePersistence(filepath=str(DATA_DIR / "bot_data.pickle"))
    application = Application.builder().token(token).persistence(persistence).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("today", cmd_today))
    application.add_handler(CommandHandler("tomorrow", cmd_tomorrow))
    application.add_handler(CommandHandler("next", cmd_next))
    application.add_handler(CommandHandler("week", cmd_week))
    application.add_handler(CommandHandler("admin", admin_panel))
    application.add_handler(CommandHandler("broadcast", broadcast))
    application.add_handler(CallbackQueryHandler(choose_group, pattern="^group:"))
    application.add_handler(CallbackQueryHandler(on_group_picked_remind, pattern="^group:"))
    application.add_handler(CallbackQueryHandler(cmd_callback, pattern="^cmd:"))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern="^adm:"))

    jq = application.job_queue
    if jq:
        jq.run_daily(send_daily_summary,
                     time=time(hour=22, minute=0, tzinfo=TZ),
                     name="daily_summary")

    logging.info("Бот запущен.")
    application.run_polling()

if __name__ == "__main__":
    main()
