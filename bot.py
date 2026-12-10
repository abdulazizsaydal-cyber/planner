#!/usr/bin/env python3
"""Abdulning planner boti.

Har kuni 09:00 da reja yuboradi, 22:00 da qolgan ishlarni qayta so'raydi,
so'ng hisobot beradi: bugun, hafta va oy bo'yicha foiz va orqada qolish.
Faqat OWNER_ID ga javob beradi.
"""
import asyncio
import json
import logging
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("planner")

# ---------------------------------------------------------------- sozlamalar
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
OWNER_ID = int(os.environ.get("OWNER_ID", "0") or 0)
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Tashkent"))
DB_PATH = os.environ.get("DB_PATH", "planner.db")


def parse_hm(value, default):
    value = (value or default).strip()
    h, m = value.split(":")
    return time(int(h), int(m), tzinfo=TZ)


MORNING = parse_hm(os.environ.get("MORNING_TIME"), "09:00")
EVENING = parse_hm(os.environ.get("EVENING_TIME"), "22:00")
REMIND = parse_hm(os.environ.get("REMIND_TIME"), "22:20")
FINAL = parse_hm(os.environ.get("FINAL_TIME"), "22:40")

_client = None


def claude_client():
    global _client
    if _client is None and API_KEY:
        import anthropic

        _client = anthropic.Anthropic(api_key=API_KEY)
    return _client


def ask_claude(system, user, max_tokens=1500):
    c = claude_client()
    if c is None:
        return None
    r = c.messages.create(
        model=MODEL,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return "".join(b.text for b in r.content if b.type == "text")


def parse_json(text):
    """Claude javobidan birinchi JSON obyektini ajratib oladi."""
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------- baza
@contextmanager
def conn():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db():
    with conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                due TEXT NOT NULL,
                show_on TEXT NOT NULL,
                weight INTEGER NOT NULL DEFAULT 1,
                tag TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'todo',
                source TEXT NOT NULL DEFAULT 'manual',
                created_at TEXT NOT NULL,
                done_at TEXT
            );
            CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
            """
        )


def now():
    return datetime.now(TZ)


def today():
    return now().date()


def add_task(text, due, weight=1, tag="", source="manual", show_on=None):
    weight = max(1, min(3, int(weight or 1)))
    with conn() as c:
        cur = c.execute(
            "INSERT INTO tasks(text,due,show_on,weight,tag,source,created_at) VALUES(?,?,?,?,?,?,?)",
            (text.strip(), due.isoformat(), (show_on or due).isoformat(), weight, tag, source, now().isoformat()),
        )
        return cur.lastrowid


def get_task(task_id):
    with conn() as c:
        return c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()


def set_status(task_id, status):
    with conn() as c:
        done_at = now().isoformat() if status == "done" else None
        c.execute("UPDATE tasks SET status=?, done_at=? WHERE id=?", (status, done_at, task_id))


def postpone(task_id):
    with conn() as c:
        c.execute("UPDATE tasks SET show_on=? WHERE id=?", ((today() + timedelta(days=1)).isoformat(), task_id))


def visible(d):
    """Bugun ko'rsatiladigan ochiq vazifalar (ertaga qoldirilganlar ham shu yerga tushadi)."""
    with conn() as c:
        return c.execute(
            "SELECT * FROM tasks WHERE status='todo' AND show_on<=? ORDER BY due, id", (d.isoformat(),)
        ).fetchall()


def done_on(d):
    with conn() as c:
        return c.execute(
            "SELECT * FROM tasks WHERE status='done' AND substr(done_at,1,10)=? ORDER BY done_at", (d.isoformat(),)
        ).fetchall()


def get_state(key):
    with conn() as c:
        r = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None


def set_state(key, value):
    with conn() as c:
        c.execute("INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def carry_to_tomorrow(d):
    with conn() as c:
        c.execute(
            "UPDATE tasks SET show_on=? WHERE status='todo' AND show_on<=?",
            ((d + timedelta(days=1)).isoformat(), d.isoformat()),
        )


# ---------------------------------------------------------------- foiz hisobi
def week_range(d):
    start = d - timedelta(days=d.weekday())
    return start, start + timedelta(days=6)


def month_range(d):
    start = d.replace(day=1)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return start, nxt - timedelta(days=1)


def period_stats(start, end, d):
    """Davr bo'yicha: bajarilgan foiz va kutilgan foiz (muddati bugungacha bo'lgan ishlar)."""
    with conn() as c:
        rows = c.execute(
            "SELECT due, weight, status FROM tasks WHERE due>=? AND due<=? AND status!='cancel'",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
    total = sum(r["weight"] for r in rows)
    if not total:
        return None
    done = sum(r["weight"] for r in rows if r["status"] == "done")
    due_so_far = sum(r["weight"] for r in rows if r["due"] <= d.isoformat())
    actual = round(100 * done / total)
    expected = round(100 * due_so_far / total)
    return {"total": total, "done": done, "actual": actual, "expected": expected, "gap": actual - expected}


def stat_line(label, s):
    if not s:
        return f"{label}: reja yo'q"
    if s["gap"] < 0:
        pos = f"{-s['gap']}% orqada"
    elif s["gap"] > 0:
        pos = f"{s['gap']}% oldinda"
    else:
        pos = "rejada"
    return f"{label}: {s['actual']}% bajarildi, kutilgan {s['expected']}%, {pos}"


def fmt_date(d):
    return d.strftime("%d.%m.%Y")


def task_label(r):
    tag = f" [{r['tag']}]" if r["tag"] else ""
    stars = "!" * (r["weight"] - 1) if r["weight"] > 1 else ""
    return f"{r['text']}{tag}{(' ' + stars) if stars else ''}"


def build_report(d):
    done = done_on(d)
    left = visible(d)
    done_w = sum(r["weight"] for r in done)
    left_w = sum(r["weight"] for r in left)
    total_w = done_w + left_w
    day_pct = round(100 * done_w / total_w) if total_w else 0
    ws, we = week_range(d)
    ms, me = month_range(d)
    wk = period_stats(ws, we, d)
    mo = period_stats(ms, me, d)
    lines = [f"Hisobot, {fmt_date(d)}", ""]
    lines.append(f"Bugun: {len(done)} ta bajarildi, {len(left)} ta bajarilmadi ({day_pct}%)")
    if done:
        lines += ["", "Bajarilgan:"] + [f"+ {task_label(r)}" for r in done]
    if left:
        lines += ["", "Bajarilmadi (ertaga ko'chadi):"] + [f"- {task_label(r)}" for r in left]
    lines += ["", stat_line("Hafta", wk), stat_line("Oy", mo)]
    text = "\n".join(lines)
    data = {
        "bugun_bajarildi": [r["text"] for r in done],
        "bugun_bajarilmadi": [r["text"] for r in left],
        "hafta": wk,
        "oy": mo,
    }
    return text, data


def analysis(data):
    system = (
        "Sen Abdulning planner xodimisan. Berilgan raqamlar asosida o'zbek tilida 3-4 qisqa jumla yoz: "
        "nima yaxshi ketdi, qayerda orqada, ertaga nimaga e'tibor berish kerak. "
        "Raqam yoki vazifa to'qima, faqat berilgan ma'lumotdan foydalan. Ro'yxat va sarlavha qo'yma."
    )
    try:
        return ask_claude(system, json.dumps(data, ensure_ascii=False), max_tokens=400)
    except Exception:
        log.exception("tahlil olinmadi")
        return None


# ---------------------------------------------------------------- xabarlar
def keyboard(task_id):
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Bajarildi", callback_data=f"d:{task_id}"),
                InlineKeyboardButton("Ertaga", callback_data=f"t:{task_id}"),
                InlineKeyboardButton("Bekor", callback_data=f"x:{task_id}"),
            ]
        ]
    )


async def send_tasks(bot, rows, header):
    await bot.send_message(OWNER_ID, header)
    d = today()
    for r in rows:
        carried = " (oldingi kundan)" if r["due"] < d.isoformat() else ""
        await bot.send_message(OWNER_ID, task_label(r) + carried, reply_markup=keyboard(r["id"]))


async def send_morning(bot):
    d = today()
    rows = visible(d)
    if not rows:
        await bot.send_message(
            OWNER_ID,
            f"Bugun, {fmt_date(d)}: rejalashtirilgan vazifa yo'q.\n"
            "Vazifa qo'shish uchun '+ vazifa' deb yozing yoki /hafta bilan haftalik reja bering.",
        )
        return
    await send_tasks(bot, rows, f"Bugungi reja, {fmt_date(d)}: {len(rows)} ta ish. Tugatganingizda 'Bajarildi' ni bosing.")


async def send_report(bot, d, final=False):
    text, data = build_report(d)
    ai = await asyncio.to_thread(analysis, data)
    if ai:
        text += "\n\n" + ai.strip()
    await bot.send_message(OWNER_ID, text)
    set_state("report_sent", d.isoformat())
    if final:
        carry_to_tomorrow(d)


async def maybe_report(bot):
    d = today()
    if now().timetz().replace(tzinfo=None) < EVENING.replace(tzinfo=None):
        return
    if get_state("report_sent") == d.isoformat():
        return
    if not visible(d):
        await send_report(bot, d)


# ---------------------------------------------------------------- jadval bo'yicha ishlar
async def job_morning(ctx: ContextTypes.DEFAULT_TYPE):
    if OWNER_ID:
        await send_morning(ctx.bot)


async def job_evening(ctx: ContextTypes.DEFAULT_TYPE):
    if not OWNER_ID:
        return
    d = today()
    rows = visible(d)
    if not rows:
        await send_report(ctx.bot, d)
        return
    await send_tasks(ctx.bot, rows, f"Kechki tekshiruv: {len(rows)} ta ish belgilanmagan. Har biriga javob bering.")


async def job_remind(ctx: ContextTypes.DEFAULT_TYPE):
    d = today()
    if OWNER_ID and get_state("report_sent") != d.isoformat():
        n = len(visible(d))
        if n:
            await ctx.bot.send_message(OWNER_ID, f"Hali {n} ta ish belgilanmagan. Tugmalarni bosing, hisobotni shundan keyin yuboraman.")


async def job_final(ctx: ContextTypes.DEFAULT_TYPE):
    d = today()
    if OWNER_ID and get_state("report_sent") != d.isoformat():
        await send_report(ctx.bot, d, final=True)


# ---------------------------------------------------------------- Claude: reja bo'lish va tushunish
def split_plan(kind, body, d):
    start, end = week_range(d) if kind == "week" else month_range(d)
    system = (
        "Sen Abdulning planner xodimisan. Foydalanuvchi reja yozdi. Uni aniq vazifalarga bo'l va kunlarga taqsimla. "
        "Faqat JSON qaytar: {\"tasks\":[{\"text\":\"...\",\"day\":\"YYYY-MM-DD\",\"weight\":1,\"abubakr\":false}]}. "
        f"Kunlar faqat {start.isoformat()} dan {end.isoformat()} gacha bo'lsin. "
        "Vazifa matnini foydalanuvchi yozganidek saqla, o'zgartirma va o'zingdan vazifa qo'shma. "
        "weight 1 dan 3 gacha: eng muhim va og'ir ishlar 3, oddiylari 1. "
        "Abu Bakr bilan birga qilinadigan ishlarga abubakr:true qo'y. "
        "Kunlarga teng taqsimla, bir kunga 6 tadan ortiq vazifa qo'yma."
    )
    raw = ask_claude(system, body, max_tokens=4000)
    data = parse_json(raw)
    if not data or not isinstance(data.get("tasks"), list):
        return None
    tasks = []
    for t in data["tasks"]:
        try:
            day = date.fromisoformat(str(t.get("day")))
        except ValueError:
            day = end
        if day < start or day > end:
            day = min(max(day, start), end)
        text = str(t.get("text", "")).strip()
        if text:
            tasks.append({"text": text, "day": day, "weight": t.get("weight", 1), "tag": "Abu Bakr" if t.get("abubakr") else ""})
    return tasks


def save_plan(kind, tasks, d):
    start, end = week_range(d) if kind == "week" else month_range(d)
    source = f"plan-{kind}"
    with conn() as c:
        c.execute(
            "DELETE FROM tasks WHERE source=? AND status='todo' AND due>=? AND due<=? AND due>=?",
            (source, start.isoformat(), end.isoformat(), d.isoformat()),
        )
    for t in tasks:
        if t["day"] < d:
            continue
        add_task(t["text"], t["day"], t["weight"], t["tag"], source)


def understand(text, rows):
    listing = "\n".join(f"{r['id']}: {r['text']}" for r in rows) or "(ochiq vazifa yo'q)"
    system = (
        "Sen Abdulning planner xodimisan. Foydalanuvchi xabarini bugungi ochiq vazifalar bilan solishtirib, "
        "amallarni JSON qilib qaytar. Faqat JSON: "
        "{\"reply\":\"qisqa o'zbekcha javob\",\"actions\":[{\"op\":\"done|postpone|cancel|add\",\"id\":12,\"text\":\"...\",\"weight\":1}]}. "
        "id faqat done, postpone, cancel uchun va faqat ro'yxatdagi id'lardan. add uchun text va weight (1-3). "
        "Vazifa matnini foydalanuvchi aytganidek saqla. Aniq bo'lmasa actions bo'sh bo'lsin va reply'da savol ber."
    )
    return parse_json(ask_claude(system, f"Ochiq vazifalar:\n{listing}\n\nXabar: {text}", max_tokens=800))


# ---------------------------------------------------------------- buyruqlar
def owner_only(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not OWNER_ID or not user or user.id != OWNER_ID:
            return
        return await fn(update, ctx)

    return wrapper


async def cmd_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Sizning Telegram ID: {update.effective_user.id}")


HELP = (
    "Buyruqlar:\n"
    "/bugun - bugungi rejani qayta yuborish\n"
    "/hisobot - hozirgi hisobot\n"
    "/hafta [reja] - haftalik reja berish yoki holatni ko'rish\n"
    "/oy [reja] - oylik reja berish yoki holatni ko'rish\n\n"
    "Vazifa qo'shish: '+ vazifa' (muhimroq bo'lsa '++' yoki '+++', Abu Bakr bilan bo'lsa matnga #abubakr yozing).\n"
    "Oddiy matn ham yozsangiz bo'ladi, masalan: 'Kundur hooklarini ertaga qoldir'."
)


@owner_only
async def cmd_start(update: Update, ctx):
    await update.message.reply_text("Planner tayyor.\n\n" + HELP)


@owner_only
async def cmd_help(update: Update, ctx):
    await update.message.reply_text(HELP)


@owner_only
async def cmd_today(update: Update, ctx):
    await send_morning(ctx.bot)


@owner_only
async def cmd_report(update: Update, ctx):
    text, data = build_report(today())
    await update.message.reply_text(text)


async def plan_command(update: Update, ctx, kind):
    body = " ".join(ctx.args).strip() if ctx.args else ""
    d = today()
    start, end = week_range(d) if kind == "week" else month_range(d)
    label = "Hafta" if kind == "week" else "Oy"
    if not body:
        await update.message.reply_text(stat_line(label, period_stats(start, end, d)))
        return
    if not claude_client():
        await update.message.reply_text("ANTHROPIC_API_KEY o'rnatilmagan, rejani bo'lib bera olmayman.")
        return
    await update.message.reply_text("Rejani vazifalarga bo'lyapman...")
    try:
        tasks = await asyncio.to_thread(split_plan, kind, body, d)
    except Exception:
        log.exception("reja bo'linmadi")
        tasks = None
    if not tasks:
        await update.message.reply_text("Rejani tushuna olmadim. Qisqaroq yoki aniqroq qilib qayta yuboring.")
        return
    await asyncio.to_thread(save_plan, kind, tasks, d)
    by_day = {}
    for t in tasks:
        if t["day"] >= d:
            by_day.setdefault(t["day"], []).append(t["text"])
    lines = [f"{label} rejasi saqlandi: {sum(len(v) for v in by_day.values())} ta vazifa."]
    for day in sorted(by_day):
        lines.append(f"{fmt_date(day)}: " + "; ".join(by_day[day]))
    lines.append("\nNoto'g'ri bo'lsa, tuzatilgan rejani qayta yuboring, eskisi almashadi.")
    await update.message.reply_text("\n".join(lines)[:4000])


@owner_only
async def cmd_week(update: Update, ctx):
    await plan_command(update, ctx, "week")


@owner_only
async def cmd_month(update: Update, ctx):
    await plan_command(update, ctx, "month")


@owner_only
async def on_text(update: Update, ctx):
    text = (update.message.text or "").strip()
    if not text:
        return
    d = today()
    if text.startswith("+"):
        weight = min(len(text) - len(text.lstrip("+")), 3)
        body = text.lstrip("+").strip()
        tag = ""
        if re.search(r"#abu\s?bakr|abu\s?bakr bilan", body, re.I):
            tag = "Abu Bakr"
            body = re.sub(r"#abu\s?bakr", "", body, flags=re.I).strip()
        if not body:
            await update.message.reply_text("Vazifa matnini yozing: + vazifa")
            return
        tid = add_task(body, d, weight, tag, "manual")
        await update.message.reply_text(f"Qo'shildi: {body}", reply_markup=keyboard(tid))
        return
    if not claude_client():
        await update.message.reply_text("Vazifa qo'shish uchun '+ vazifa' deb yozing. Erkin matnni tushunish uchun ANTHROPIC_API_KEY kerak.")
        return
    rows = visible(d)
    try:
        res = await asyncio.to_thread(understand, text, rows)
    except Exception:
        log.exception("matn tushunilmadi")
        res = None
    if not res:
        await update.message.reply_text("Tushunmadim. Vazifa qo'shish uchun '+ vazifa' deb yozing.")
        return
    valid = {r["id"] for r in rows}
    for a in res.get("actions", []):
        op = a.get("op")
        if op == "add" and a.get("text"):
            add_task(str(a["text"]), d, a.get("weight", 1), "", "manual")
        elif a.get("id") in valid:
            if op == "done":
                set_status(a["id"], "done")
            elif op == "postpone":
                postpone(a["id"])
            elif op == "cancel":
                set_status(a["id"], "cancel")
    await update.message.reply_text(str(res.get("reply") or "Bajarildi."))
    await maybe_report(ctx.bot)


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not OWNER_ID or q.from_user.id != OWNER_ID:
        await q.answer()
        return
    try:
        op, raw = q.data.split(":")
        tid = int(raw)
    except ValueError:
        await q.answer()
        return
    row = get_task(tid)
    if not row:
        await q.answer("Vazifa topilmadi")
        return
    if op == "d":
        set_status(tid, "done")
        mark = "Bajarildi:"
    elif op == "t":
        postpone(tid)
        mark = "Ertaga:"
    elif op == "x":
        set_status(tid, "cancel")
        mark = "Bekor qilindi:"
    else:
        await q.answer()
        return
    await q.answer()
    await q.edit_message_text(f"{mark} {row['text']}")
    await maybe_report(ctx.bot)


def main():
    if not TOKEN:
        raise SystemExit("TELEGRAM_TOKEN o'rnatilmagan")
    init_db()
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler(["help", "yordam"], cmd_help))
    app.add_handler(CommandHandler("bugun", cmd_today))
    app.add_handler(CommandHandler("hisobot", cmd_report))
    app.add_handler(CommandHandler("hafta", cmd_week))
    app.add_handler(CommandHandler("oy", cmd_month))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    jq = app.job_queue
    jq.run_daily(job_morning, MORNING, name="morning")
    jq.run_daily(job_evening, EVENING, name="evening")
    jq.run_daily(job_remind, REMIND, name="remind")
    jq.run_daily(job_final, FINAL, name="final")
    if not OWNER_ID:
        log.warning("OWNER_ID o'rnatilmagan: bot faqat /id ga javob beradi")
    app.run_polling()


if __name__ == "__main__":
    main()
