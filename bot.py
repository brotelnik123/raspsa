import json
import os
import asyncio
import logging
import shutil
from datetime import datetime, timedelta, time
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo,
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
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://brotelnik123.github.io/raspsa/")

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

# ---------- Автоудаление ----------
async def delete_later(context: ContextTypes.DEFAULT_TYPE):
    msg: Message = context.job.data
    try:
        await msg.delete()
    except Exception as e:
        logging.debug(f"delete_later: не удалось удалить {msg.message_id}: {e}")

def schedule_delete(context, msg: Message, delay: int = 60):
    if not getattr(context, "job_queue", None):
        return
    context.job_queue.run_once(delete_later, when=delay, data=msg,
                               name=f"del_{msg.message_id}")

# ---------- Меню ----------
MAIN_MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("📱 Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))],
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

async def ensure_menu(chat_id: int, context) -> int:
    """Проверяет, есть ли сохранённое меню. Если нет или оно умерло — шлёт новое.
    Возвращает message_id живого меню."""
    last_id = context.user_data.get("menu_msg_id")
    if last_id:
        try:
            # Пробуем отредактировать меню на месте
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=last_id,
                text="Выбери действие:", reply_markup=MAIN_MENU
            )
            return last_id
        except Exception:
            pass  # сообщение умерло или его нельзя редактировать
    # Шлём новое меню
    msg = await context.bot.send_message(chat_id, "Выбери действие:", reply_markup=MAIN_MENU)
    context.user_data["menu_msg_id"] = msg.message_id
    return msg.message_id

async def require_group(chat_id: int, context, msg: Message = None) -> bool:
    g = context.user_data.get("group")
    if g: return True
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
        msg = await update.message.reply_text(text, reply_markup=MAIN_MENU, parse_mode="Markdown")
    else:
        text = ("Привет! Я показываю расписание.\n"
                f"{today_label()}\n\n"
                "Сначала выбери свою группу:")
        msg = await update.message.reply_text(text, reply_markup=group_picker_kb())
    context.user_data["menu_msg_id"] = msg.message_id
    logging.info(f"/start: удалено {deleted} старых сообщений")

# ---------- Кнопки ----------
async def cmd_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = q.data
    chat_id = q.message.chat_id

    # Убедимся, что у пользователя есть живое меню
    last_menu_id = await ensure_menu(chat_id, context)

    # Показываем контент, редактируя меню на месте
    if d == "cmd:today":
        await show_today(q, context, last_menu_id)
    elif d == "cmd:tomorrow":
        await show_tomorrow(q, context, last_menu_id)
    elif d == "cmd:next":
        await show_next(q, context, last_menu_id)
    elif d == "cmd:week":
        await show_week(q, context, last_menu_id)
    elif d == "cmd:now":
        await show_now(q, context, last_menu_id)
    elif d == "cmd:group":
        await show_group_picker(q, context, last_menu_id)
    elif d == "cmd:back":
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=last_menu_id,
                text="Выбери действие:", reply_markup=MAIN_MENU
            )
        except Exception:
            pass

async def choose_group(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    group = q.data.split(":", 1)[1]
    context.user_data["group"] = group
    last_id = context.user_data.get("menu_msg_id")
    text = f"✅ Группа *{group}* сохранена.\n\nВыбери действие:"
    if last_id:
        try:
            await context.bot.edit_message_text(
                chat_id=q.message.chat_id, message_id=last_id,
                text=text, parse_mode="Markdown", reply_markup=MAIN_MENU
            )
            return
        except Exception:
            pass
    msg = await context.bot.send_message(
        q.message.chat_id, text, parse_mode="Markdown", reply_markup=MAIN_MENU
    )
    context.user_data["menu_msg_id"] = msg.message_id

# ---------- Показ контента (редактируя меню) ----------
async def _edit_or_send(context, chat_id, msg_id, text, kb=None):
    if msg_id:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=msg_id, text=text,
                parse_mode="Markdown", reply_markup=kb
            )
            return
        except Exception:
            pass
    msg = await context.bot.send_message(chat_id, text, parse_mode="Markdown", reply_markup=kb)
    context.user_data["menu_msg_id"] = msg.message_id

BACK_KB = InlineKeyboardMarkup([[InlineKeyboardButton("↩ Назад", callback_data="cmd:back")]])

async def show_today(q, context, msg_id):
    if not await require_group(q.message.chat_id, context): return
    g = context.user_data["group"]
    await _edit_or_send(context, q.message.chat_id, msg_id,
                        format_day(g, today_key(), today_label()), BACK_KB)

async def show_tomorrow(q, context, msg_id):
    if not await require_group(q.message.chat_id, context): return
    g = context.user_data["group"]
    await _edit_or_send(context, q.message.chat_id, msg_id,
                        format_day(g, tomorrow_key(), tomorrow_label()), BACK_KB)

async def show_next(q, context, msg_id):
    if not await require_group(q.message.chat_id, context): return
    g = context.user_data["group"]
    _, nxt = current_and_next(g)
    if not nxt:
        text = "На сегодня пар больше нет."
    else:
        delta = parse_start(nxt) - datetime.now(TZ)
        mins = int(delta.total_seconds() // 60)
        h, m = mins // 60, mins % 60
        text = f"⏭ Через *{h} ч {m} мин*\n\n{format_pair(nxt)}"
    await _edit_or_send(context, q.message.chat_id, msg_id, text, BACK_KB)

async def show_week(q, context, msg_id):
    if not await require_group(q.message.chat_id, context): return
    g = context.user_data["group"]
    await _edit_or_send(context, q.message.chat_id, msg_id, format_week(g), BACK_KB)

async def show_now(q, context, msg_id):
    if not await require_group(q.message.chat_id, context): return
    g = context.user_data["group"]
    cur, _ = current_and_next(g)
    if not cur:
        text = "Сейчас пары нет."
    else:
        now = datetime.now(TZ)
        end = datetime.combine(now.date(), time(*map(int, cur["end"].split(":")), tzinfo=TZ))
        mins = int((end - now).total_seconds() // 60)
        text = f"▶️ *Идёт сейчас*, осталось {mins} мин\n\n{format_pair(cur)}"
    await _edit_or_send(context, q.message.chat_id, msg_id, text, BACK_KB)

async def show_group_picker(q, context, msg_id):
    kb = [[InlineKeyboardButton(g, callback_data=f"group:{g}")] for g in GROUPS]
    kb.append([InlineKeyboardButton("↩ Назад", callback_data="cmd:back")])
    await _edit_or_send(context, q.message.chat_id, msg_id,
                        "Выбери группу:", InlineKeyboardMarkup(kb))

# ---------- Текстовые команды ----------
async def cmd_today(update, context):
    if not await require_group(update.effective_chat.id, context, update.message): return
    g = context.user_data["group"]
    msg = await update.message.reply_text(format_day(g, today_key(), today_label()),
                                           parse_mode="Markdown")
    schedule_delete(context, msg)

async def cmd_tomorrow(update, context):
    if not await require_group(update.effective_chat.id, context, update.message): return
    g = context.user_data["group"]
    msg = await update.message.reply_text(format_day(g, tomorrow_key(), tomorrow_label()),
                                           parse_mode="Markdown")
    schedule_delete(context, msg)

async def cmd_next(update, context):
    if not await require_group(update.effective_chat.id, context, update.message): return
    g = context.user_data["group"]
    _, nxt = current_and_next(g)
    if not nxt:
        msg = await update.message.reply_text("На сегодня пар больше нет.")
        return schedule_delete(context, msg)
    delta = parse_start(nxt) - datetime.now(TZ)
    mins = int(delta.total_seconds() // 60)
    h, m = mins // 60, mins % 60
    msg = await update.message.reply_text(
        f"⏭ Через *{h} ч {m} мин*\n\n{format_pair(nxt)}", parse_mode="Markdown")
    schedule_delete(context, msg)

async def cmd_now(update, context):
    if not await require_group(update.effective_chat.id, context, update.message): return
    g = context.user_data["group"]
    cur, _ = current_and_next(g)
    if not cur:
        msg = await update.message.reply_text("Сейчас пары нет.")
        return schedule_delete(context, msg)
    now = datetime.now(TZ)
    end = datetime.combine(now.date(), time(*map(int, cur["end"].split(":")), tzinfo=TZ))
    mins = int((end - now).total_seconds() // 60)
    msg = await update.message.reply_text(
        f"▶️ *Идёт сейчас*, осталось {mins} мин\n\n{format_pair(cur)}", parse_mode="Markdown")
    schedule_delete(context, msg)

async def cmd_week(update, context):
    if not await require_group(update.effective_chat.id, context, update.message): return
    g = context.user_data["group"]
    msg = await update.message.reply_text(format_week(g), parse_mode="Markdown")
    schedule_delete(context, msg)

# ---------- Админка ----------
ADMIN_MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("📋 По группам", callback_data="adm:groups"),
     InlineKeyboardButton("👥 Статистика", callback_data="adm:stats")],
    [InlineKeyboardButton("📢 Рассылка", callback_data="adm:broadcast")],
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

    if context.user_data.get("adm_bcast"):
        target = context.user_data.pop("adm_bcast")
        sent = 0
        for cid, ud in list(context.application.user_data.items()):
            if not ud: continue
            if target != "all" and ud.get("group") != target: continue
            try:
                m = await context.bot.send_message(cid, f"📢 {text}")
                # Рассылка удаляется через 5 часов (18000 секунд)
                schedule_delete(context, m, delay=18000)
                sent += 1
            except: pass
            await asyncio.sleep(0.05)
        msg = await update.message.reply_text(f"📢 Отправлено: {sent}",
                                               reply_markup=ADMIN_MENU)
        schedule_delete(context, msg)

async def cancel(update, context):
    context.user_data.pop("adm_bcast", None)
    msg = await update.message.reply_text("Отменено.", reply_markup=ADMIN_MENU)
    schedule_delete(context, msg)

# ---------- echo_handler ----------
async def echo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message and not is_admin(update.effective_chat.id):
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

    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler), group=0)
    application.add_handler(MessageHandler(
        filters.ALL & ~filters.COMMAND & ~filters.StatusUpdate.ALL,
        echo_handler
    ), group=1)

    logging.info("Бот запущен (без судного дня и без рассылки 22:00)")
    application.run_polling()

if __name__ == "__main__":
    main()
