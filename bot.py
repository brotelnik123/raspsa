import json
import os
import asyncio
import logging
import shutil
from datetime import datetime, timedelta, time
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, PicklePersistence, MessageHandler, filters,
)

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
SCHEDULE_PATH = DATA_DIR / "schedule.json"
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_DIR.mkdir(exist_ok=True)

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

TZ = ZoneInfo("Asia/Novosibirsk")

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

def backup_schedule():
    ts = datetime.now(TZ).strftime("%Y-%m-%d_%H-%M-%S")
    dst = BACKUP_DIR / f"schedule_{ts}.json"
    shutil.copy(SCHEDULE_PATH, dst)
    return dst.name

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

# ---------- Автоудаление (1 минута) ----------
async def delete_later(context: ContextTypes.DEFAULT_TYPE):
    msg: Message = context.job.data
    try: await msg.delete()
    except: pass

def schedule_delete(context, msg: Message, delay: int = 60):
    if not getattr(context, "job_queue", None):
        logging.warning("JobQueue не установлен — автоудаление не работает")
        return
    context.job_queue.run_once(delete_later, when=delay, data=msg,
                               name=f"del_{msg.message_id}")

# ---------- Меню и выбор группы ----------
MAIN_MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("📅 Сегодня", callback_data="cmd:today"),
     InlineKeyboardButton("📅 Завтра", callback_data="cmd:tomorrow")],
    [InlineKeyboardButton("⏭ Следующая", callback_data="cmd:next"),
     InlineKeyboardButton("🗓 На неделю", callback_data="cmd:week")],
    [InlineKeyboardButton("⚡ Сейчас", callback_data="cmd:now"),
     InlineKeyboardButton("👥 Моя группа", callback_data="cmd:group")],
])

def group_picker_kb():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(g, callback_data=f"group:{g}")] for g in GROUPS]
    )

async def require_group(chat_id: int, context, msg: Message = None) -> bool:
    g = context.user_data.get("group")
    if g:
        return True
    text = "👥 Сначала выбери свою группу:"
    if msg:
        m = await msg.reply_text(text, reply_markup=group_picker_kb())
    else:
        m = await context.bot.send_message(chat_id, text, reply_markup=group_picker_kb())
    schedule_delete(context, m)
    return False

# ---------- /start ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    msg_id = update.message.message_id
    deleted = 0
    for i in range(1, 51):
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=msg_id - i)
            deleted += 1
        except Exception:
            pass

    g = context.user_data.get("group")
    if g:
        text = ("Привет! Я показываю расписание.\n"
                f"Твоя группа: *{g}*\n"
                f"{today_label()}\n\n"
                "Выбери действие:")
        await update.message.reply_text(text, reply_markup=MAIN_MENU, parse_mode="Markdown")
    else:
        text = ("Привет! Я показываю расписание.\n"
                f"{today_label()}\n\n"
                "Сначала выбери свою группу:")
        await update.message.reply_text(text, reply_markup=group_picker_kb())
    logging.info(f"/start: удалено {deleted} старых сообщений")

# ---------- Кнопки ----------
async def cmd_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = q.data
    if d == "cmd:today":    await send_today(q.message.chat_id, context)
    elif d == "cmd:tomorrow": await send_tomorrow(q.message.chat_id, context)
    elif d == "cmd:next":   await send_next(q.message.chat_id, context)
    elif d == "cmd:week":   await send_week(q.message.chat_id, context)
    elif d == "cmd:now":    await send_now(q.message.chat_id, context)
    elif d == "cmd:group":  await send_group_picker(q.message.chat_id, context)

async def choose_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    group = q.data.split(":", 1)[1]
    context.user_data["group"] = group
    msg = await q.edit_message_text(f"✅ Группа *{group}* сохранена.",
                                    parse_mode="Markdown")
    schedule_delete(context, msg)
    m = await context.bot.send_message(q.message.chat_id, "Теперь выбери действие:",
                                        reply_markup=MAIN_MENU)
    schedule_delete(context, m)

async def send_group_picker(chat_id: int, context):
    msg = await context.bot.send_message(chat_id, "Выбери группу:",
                                          reply_markup=group_picker_kb())
    schedule_delete(context, msg)

async def send_today(chat_id, context):
    if not await require_group(chat_id, context): return
    g = context.user_data["group"]
    msg = await context.bot.send_message(chat_id, format_day(g, today_key(), today_label()),
                                          parse_mode="Markdown")
    schedule_delete(context, msg)

async def send_tomorrow(chat_id, context):
    if not await require_group(chat_id, context): return
    g = context.user_data["group"]
    msg = await context.bot.send_message(chat_id, format_day(g, tomorrow_key(), tomorrow_label()),
                                          parse_mode="Markdown")
    schedule_delete(context, msg)

async def send_next(chat_id, context):
    if not await require_group(chat_id, context): return
    g = context.user_data["group"]
    _, nxt = current_and_next(g)
    if not nxt:
        msg = await context.bot.send_message(chat_id, "На сегодня пар больше нет.")
        return schedule_delete(context, msg)
    delta = parse_start(nxt) - datetime.now(TZ)
    mins = int(delta.total_seconds() // 60)
    h, m = mins // 60, mins % 60
    msg = await context.bot.send_message(
        chat_id, f"⏭ Через *{h} ч {m} мин*\n\n{format_pair(nxt)}",
        parse_mode="Markdown")
    schedule_delete(context, msg)

async def send_now(chat_id, context):
    if not await require_group(chat_id, context): return
    g = context.user_data["group"]
    cur, _ = current_and_next(g)
    if not cur:
        msg = await context.bot.send_message(chat_id, "Сейчас пары нет.")
        return schedule_delete(context, msg)
    now = datetime.now(TZ)
    end = datetime.combine(now.date(), time(*map(int, cur["end"].split(":")), tzinfo=TZ))
    mins = int((end - now).total_seconds() // 60)
    msg = await context.bot.send_message(
        chat_id, f"▶️ *Идёт сейчас*, осталось {mins} мин\n\n{format_pair(cur)}",
        parse_mode="Markdown")
    schedule_delete(context, msg)

async def send_week(chat_id, context):
    if not await require_group(chat_id, context): return
    g = context.user_data["group"]
    msg = await context.bot.send_message(chat_id, format_week(g), parse_mode="Markdown")
    schedule_delete(context, msg)

# Обёртки-команды
async def cmd_today(update, ctx):
    if not await require_group(update.effective_chat.id, ctx, update.message): return
    await send_today(update.effective_chat.id, ctx)
    try: schedule_delete(ctx, update.message)
    except: pass
async def cmd_tomorrow(update, ctx):
    if not await require_group(update.effective_chat.id, ctx, update.message): return
    await send_tomorrow(update.effective_chat.id, ctx)
    try: schedule_delete(ctx, update.message)
    except: pass
async def cmd_next(update, ctx):
    if not await require_group(update.effective_chat.id, ctx, update.message): return
    await send_next(update.effective_chat.id, ctx)
    try: schedule_delete(ctx, update.message)
    except: pass
async def cmd_week(update, ctx):
    if not await require_group(update.effective_chat.id, ctx, update.message): return
    await send_week(update.effective_chat.id, ctx)
    try: schedule_delete(ctx, update.message)
    except: pass
async def cmd_now(update, ctx):
    if not await require_group(update.effective_chat.id, ctx, update.message): return
    await send_now(update.effective_chat.id, ctx)
    try: schedule_delete(ctx, update.message)
    except: pass

# ---------- Рассылка в 22:00 ----------
async def send_daily_summary(context: ContextTypes.DEFAULT_TYPE):
    for chat_id, ud in list(context.application.user_data.items()):
        if not ud: continue
        g = ud.get("group")
        if not g: continue
        text = f"🌙 {tomorrow_label()}\n\n{format_day(g, tomorrow_key(), tomorrow_label())}"
        try:
            msg = await context.bot.send_message(chat_id, text, parse_mode="Markdown")
            schedule_delete(context, msg)
        except Exception as e:
            logging.warning(f"summary {chat_id}: {e}")
        await asyncio.sleep(0.05)

# ---------- АДМИНКА ----------
ADMIN_MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("📋 По группам", callback_data="adm:groups"),
     InlineKeyboardButton("👥 Статистика", callback_data="adm:stats")],
    [InlineKeyboardButton("📢 Рассылка", callback_data="adm:broadcast")],
    [InlineKeyboardButton("➕ Добавить пару", callback_data="adm:add"),
     InlineKeyboardButton("🗑 Удалить пару", callback_data="adm:remove")],
    [InlineKeyboardButton("📄 Скопировать день", callback_data="adm:copy")],
    [InlineKeyboardButton("💾 Бэкап", callback_data="adm:backup"),
     InlineKeyboardButton("↩️ Откат", callback_data="adm:rollback")],
])

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        return await update.message.reply_text("Нет доступа.")
    msg = await update.message.reply_text("🛠 *Админ-панель*", parse_mode="Markdown",
                                           reply_markup=ADMIN_MENU)
    schedule_delete(context, msg)

async def admin_callback(update, context):
    global SCHEDULE
    q = update.callback_query
    if not is_admin(q.message.chat_id):
        return await q.answer("Нет доступа", show_alert=True)
    await q.answer()
    d = q.data

    if d == "adm:back":
        msg = await q.edit_message_text("🛠 *Админ-панель*", parse_mode="Markdown",
                                         reply_markup=ADMIN_MENU)
        return schedule_delete(context, msg)

    if d == "adm:groups":
        kb = [[InlineKeyboardButton(g, callback_data=f"adm:grp:{g}")] for g in GROUPS]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        msg = await q.edit_message_text("Выбери группу:", reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:grp:"):
        g = d.split(":", 2)[2]
        kb = [[InlineKeyboardButton(day, callback_data=f"adm:day:{g}:{day}")]
              for day in WEEKDAYS_RU[:6]]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:groups")])
        msg = await q.edit_message_text(f"📁 *{g}*", parse_mode="Markdown",
                                         reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:day:"):
        _, _, g, day = d.split(":", 3)
        pairs = SCHEDULE.get(g, {}).get(day, [])
        text = "\n\n".join(format_pair(p) for p in pairs) if pairs else "Пар нет."
        kb = [[InlineKeyboardButton("↩ К дням", callback_data=f"adm:grp:{g}")]]
        msg = await q.edit_message_text(f"*{g} — {day}*\n\n{text}",
                                         parse_mode="Markdown",
                                         reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d == "adm:stats":
        total = sum(1 for u in context.application.user_data if u)
        by = {}
        for _, ud in context.application.user_data.items():
            if ud and ud.get("group"):
                by[ud["group"]] = by.get(ud["group"], 0) + 1
        text = f"👥 Всего: *{total}*\n\n"
        for g, n in sorted(by.items(), key=lambda x: -x[1]):
            text += f"• {g}: *{n}*\n"
        msg = await q.edit_message_text(text, parse_mode="Markdown",
                                         reply_markup=InlineKeyboardMarkup(
                                             [[InlineKeyboardButton("↩ Назад", callback_data="adm:back")]]))
        return schedule_delete(context, msg)

    if d == "adm:broadcast":
        kb = [
            [InlineKeyboardButton("Всем", callback_data="adm:bcast:all")],
            [InlineKeyboardButton(g, callback_data=f"adm:bcast:{g}") for g in GROUPS],
            [InlineKeyboardButton("↩ Назад", callback_data="adm:back")],
        ]
        msg = await q.edit_message_text("Кому отправить?", reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:bcast:"):
        target = d.split(":", 2)[2]
        context.user_data["adm_bcast"] = target
        msg = await q.edit_message_text(
            f"Цель: *{target}*\nНапиши текст сообщения (следующим сообщением):",
            parse_mode="Markdown")
        return schedule_delete(context, msg)

    if d == "adm:add":
        context.user_data["adm_state"] = "add_group"
        kb = [[InlineKeyboardButton(g, callback_data=f"adm:add_grp:{g}")] for g in GROUPS]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        msg = await q.edit_message_text("Добавляем пару. Выбери группу:",
                                         reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:add_grp:"):
        g = d.split(":", 2)[2]
        context.user_data["adm_add"] = {"group": g}
        kb = [[InlineKeyboardButton(day, callback_data=f"adm:add_day:{day}")]
              for day in WEEKDAYS_RU[:6]]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        msg = await q.edit_message_text(f"Группа *{g}*. Выбери день:", parse_mode="Markdown",
                                         reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:add_day:"):
        day = d.split(":", 2)[2]
        context.user_data["adm_add"]["day"] = day
        context.user_data["adm_state"] = "add_input"
        msg = await q.edit_message_text(
            f"Группа *{context.user_data['adm_add']['group']}*, {day}.\n\n"
            "Отправь данные пары в формате:\n"
            "`номер|start|end|subject|room`\n"
            "Например:\n"
            "`3|12:30|14:05|Физика, Иванов И. И.|каб. 305`\n\n"
            "Для отмены — /cancel",
            parse_mode="Markdown")
        return schedule_delete(context, msg)

    if d == "adm:remove":
        kb = [[InlineKeyboardButton(g, callback_data=f"adm:rm_grp:{g}")] for g in GROUPS]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        msg = await q.edit_message_text("Удаляем пару. Выбери группу:",
                                         reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:rm_grp:"):
        g = d.split(":", 2)[2]
        kb = [[InlineKeyboardButton(day, callback_data=f"adm:rm_day:{g}:{day}")]
              for day in WEEKDAYS_RU[:6]]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        msg = await q.edit_message_text(f"Группа *{g}*. Выбери день:", parse_mode="Markdown",
                                         reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:rm_day:"):
        _, _, g, day = d.split(":", 3)
        pairs = SCHEDULE.get(g, {}).get(day, [])
        if not pairs:
            msg = await q.edit_message_text(f"Нет пар в {g} — {day}",
                                             reply_markup=InlineKeyboardMarkup(
                                                 [[InlineKeyboardButton("↩", callback_data="adm:back")]]))
            return schedule_delete(context, msg)
        kb = []
        for i, p in enumerate(pairs):
            kb.append([InlineKeyboardButton(
                f"🗑 {p.get('pair_number','?')}. {p['subject'][:30]}",
                callback_data=f"adm:rm_do:{g}:{day}:{i}")])
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        msg = await q.edit_message_text(f"*{g} — {day}*. Что удалить?",
                                         parse_mode="Markdown",
                                         reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:rm_do:"):
        _, _, g, day, idx = d.split(":", 4)
        idx = int(idx)
        backup_schedule()
        removed = SCHEDULE[g][day].pop(idx)
        save_schedule()
        msg = await q.edit_message_text(
            f"✅ Удалено: {removed['subject']}\n\n*{g} — {day}* обновлено.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩ В админку", callback_data="adm:back")]]))
        return schedule_delete(context, msg)

    if d == "adm:backup":
        name = backup_schedule()
        msg = await q.edit_message_text(f"💾 Бэкап сохранён: `{name}`",
                                         parse_mode="Markdown",
                                         reply_markup=InlineKeyboardMarkup(
                                             [[InlineKeyboardButton("↩ Назад", callback_data="adm:back")]]))
        return schedule_delete(context, msg)

    if d == "adm:rollback":
        files = sorted(BACKUP_DIR.glob("schedule_*.json"), reverse=True)
        if not files:
            msg = await q.edit_message_text("Нет бэкапов.",
                                             reply_markup=InlineKeyboardMarkup(
                                                 [[InlineKeyboardButton("↩ Назад", callback_data="adm:back")]]))
            return schedule_delete(context, msg)
        kb = [[InlineKeyboardButton(f.name, callback_data=f"adm:roll_do:{f.name}")]
              for f in files[:5]]
        kb.append([InlineKeyboardButton("↩ Назад", callback_data="adm:back")])
        msg = await q.edit_message_text("Какой бэкап восстановить?",
                                         reply_markup=InlineKeyboardMarkup(kb))
        return schedule_delete(context, msg)

    if d.startswith("adm:roll_do:"):
        name = d.split(":", 2)[2]
        shutil.copy(BACKUP_DIR / name, SCHEDULE_PATH)
        SCHEDULE = json.loads(SCHEDULE_PATH.read_text(encoding="utf-8"))
        msg = await q.edit_message_text(f"↩️ Восстановлено из `{name}`",
                                         parse_mode="Markdown",
                                         reply_markup=InlineKeyboardMarkup(
                                             [[InlineKeyboardButton("↩ Назад", callback_data="adm:back")]]))
        return schedule_delete(context, msg)

# ---------- Ввод текста ----------
async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id): return
    text = update.message.text
    state = context.user_data.get("adm_state")

    if context.user_data.get("adm_bcast"):
        target = context.user_data.pop("adm_bcast")
        sent = 0
        for cid, ud in list(context.application.user_data.items()):
            if not ud: continue
            if target != "all" and ud.get("group") != target: continue
            try:
                m = await context.bot.send_message(cid, f"📢 {text}")
                schedule_delete(context, m)
                sent += 1
            except: pass
            await asyncio.sleep(0.05)
        msg = await update.message.reply_text(f"📢 Отправлено: {sent}",
                                               reply_markup=ADMIN_MENU)
        schedule_delete(context, msg)
        return

    if state == "add_input":
        parts = [x.strip() for x in text.split("|")]
        if len(parts) != 5:
            msg = await update.message.reply_text(
                "Формат: `номер|start|end|subject|room`", parse_mode="Markdown")
            return schedule_delete(context, msg)
        num, start, end, subject, room = parts
        g = context.user_data["adm_add"]["group"]
        day = context.user_data["adm_add"]["day"]
        new_pair = {
            "pair_number": int(num) if num.isdigit() else 0,
            "start": start, "end": end,
            "subject": subject, "room": room,
        }
        backup_schedule()
        SCHEDULE.setdefault(g, {}).setdefault(day, []).append(new_pair)
        save_schedule()
        context.user_data.pop("adm_add", None)
        context.user_data.pop("adm_state", None)
        msg = await update.message.reply_text(
            f"✅ Добавлено в {g} — {day}:\n{format_pair(new_pair)}",
            parse_mode="Markdown", reply_markup=ADMIN_MENU)
        schedule_delete(context, msg)

async def cancel(update, context):
    context.user_data.pop("adm_state", None)
    context.user_data.pop("adm_add", None)
    context.user_data.pop("adm_bcast", None)
    msg = await update.message.reply_text("Отменено.", reply_markup=ADMIN_MENU)
    schedule_delete(context, msg)

# ---------- Удаление любых сообщений пользователя (не команд) ----------
async def echo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Удаляет любое сообщение пользователя (не команду) через 1 минуту."""
    if update.message:
        schedule_delete(context, update.message, delay=60)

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
    application.add_handler(CommandHandler("now", cmd_now))
    application.add_handler(CallbackQueryHandler(choose_group, pattern="^group:"))
    application.add_handler(CallbackQueryHandler(cmd_callback, pattern="^cmd:"))

    application.add_handler(CommandHandler("admin", admin_panel))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern="^adm:"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

    # Удаление любых сообщений пользователя (не команд) через 1 минуту
    application.add_handler(MessageHandler(
        filters.ALL & ~filters.COMMAND & ~filters.StatusUpdate.ALL,
        echo_handler
    ))

    jq = application.job_queue
    if jq:
        jq.run_daily(send_daily_summary, time=time(hour=22, minute=0, tzinfo=TZ),
                     name="daily_summary")
        logging.info("Рассылка запланирована на 22:00 Asia/Novosibirsk (удаляется через 1 мин)")
    else:
        logging.warning("JobQueue не инициализирован — рассылка не будет работать!")

    logging.info("Бот запущен.")
    application.run_polling()

if __name__ == "__main__":
    main()
