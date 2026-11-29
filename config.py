"""
Color Trading Bot — single file build.
Run:  python main.py
"""

import asyncio
import datetime
import os
import random
import time

import aiosqlite
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          MessageHandler, ContextTypes, filters)

# ─────────────────────────── CONFIG ───────────────────────────
TOKEN = os.getenv("BOT_TOKEN", "9186575707:AAFGd6lhUbcmfRpPlsCPQLIg6om65S4Is5g")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "8256575759").split(",") if x]

DB_PATH = os.getenv("DB_PATH", "bot.db")
MIN_BET = 1.0
MAX_BET = 1000.0
PERIOD_SECONDS = 30
COOLDOWN = 1.5
MAX_OPEN_BETS = 3

PAYOUT = {"BIG": 1.9, "SMALL": 1.9, "RED": 2.0, "GREEN": 2.0, "VIOLET": 4.5, "NUM": 8.5}
EDGE = {"BIG": 0.02, "SMALL": 0.02, "RED": 0.06, "GREEN": 0.06, "VIOLET": 0.10, "NUM": 0.02}

# Digit weights: 1-4 heavy, 9-0 light → SMALL punished less, BIG bleeds
WEIGHTS = [100, 104, 104, 104, 104, 98, 98, 98, 98, 92]
FORCE_NEXT = None

SIDES = [("🔴 Red", "RED"), ("🟢 Green", "GREEN"), ("🟣 Violet", "VIOLET"),
         ("🔵 Big", "BIG"), ("⚪ Small", "SMALL")]
PENDING = {}   # uid -> (round_id, side) | (None, "DEP")

# ─────────────────────────── DB ───────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  uid INTEGER PRIMARY KEY, uname TEXT, balance REAL DEFAULT 0,
  ref_by INTEGER, deposited REAL DEFAULT 0, last_bet REAL DEFAULT 0,
  created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS rounds(
  id INTEGER PRIMARY KEY AUTOINCREMENT, period TEXT, result INTEGER,
  bigsmall TEXT, colour TEXT, status TEXT DEFAULT 'open',
  created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS bets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, round_id INTEGER, uid INTEGER,
  side TEXT, stake REAL, won INTEGER DEFAULT 0, payout REAL DEFAULT 0,
  settled INTEGER DEFAULT 0, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS deposits(
  id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, amount REAL,
  status TEXT DEFAULT 'pending', created TEXT DEFAULT CURRENT_TIMESTAMP);
"""


async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def ensure_user(uid, uname):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO users(uid,uname) VALUES(?,?)", (uid, uname))
        await db.commit()


async def get_balance(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT balance FROM users WHERE uid=?", (uid,))
        r = await cur.fetchone()
        return r[0] if r else 0.0


async def add_balance(uid, amt):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET balance = balance + ? WHERE uid=?", (amt, uid))
        await db.commit()


async def last_bet(uid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT last_bet FROM users WHERE uid=?", (uid,))
        r = await cur.fetchone()
        return r[0] if r else 0.0


async def open_round(period):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("INSERT INTO rounds(period,status) VALUES(?,'open')", (period,))
        await db.commit()
        return cur.lastrowid


async def round_open(rid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT status FROM rounds WHERE id=?", (rid,))
        r = await cur.fetchone()
        return bool(r) and r[0] == "open"


async def open_bet_count(rid, uid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM bets WHERE round_id=? AND uid=?", (rid, uid))
        return (await cur.fetchone())[0]


async def place_bet(rid, uid, side, stake):
    """Atomic deduct + insert. False if balance short."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE users SET balance = balance - ?, last_bet = ? WHERE uid=? AND balance >= ?",
            (stake, time.time(), uid, stake))
        if cur.rowcount == 0:
            await db.rollback()
            return False
        await db.execute("INSERT INTO bets(round_id,uid,side,stake) VALUES(?,?,?,?)",
                         (rid, uid, side, stake))
        await db.commit()
        return True


async def round_bets(rid):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id,uid,side,stake FROM bets WHERE round_id=? AND settled=0", (rid,))
        return await cur.fetchall()


async def mark_settled(bet_id, won, payout):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE bets SET settled=1, won=?, payout=? WHERE id=?",
                         (1 if won else 0, payout, bet_id))
        await db.commit()


async def close_round(rid, result):
    colour = "VIOLET" if result == 0 else ("RED" if result % 2 else "GREEN")
    bs = "SMALL" if result <= 4 else "BIG"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE rounds SET status='closed', result=?, bigsmall=?, colour=? WHERE id=?",
                         (result, bs, colour, rid))
        await db.commit()
    return colour, bs


async def history(limit=10):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT period,result,bigsmall,colour FROM rounds WHERE status='closed' ORDER BY id DESC LIMIT ?",
            (limit,))
        return await cur.fetchall()


async def new_deposit(uid, amount):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("INSERT INTO deposits(uid,amount) VALUES(?,?)", (uid, amount))
        await db.commit()
        return cur.lastrowid


async def approve_deposit(dep_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT uid,amount FROM deposits WHERE id=? AND status='pending'", (dep_id,))
        r = await cur.fetchone()
        if not r:
            return None
        uid, amount = r
        await db.execute("UPDATE deposits SET status='paid' WHERE id=?", (dep_id,))
        await db.execute("UPDATE users SET balance = balance + ?, deposited = deposited + ? WHERE uid=?",
                         (amount, amount, uid))
        await db.commit()
        return r


async def pending_deposits():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id,uid,amount FROM deposits WHERE status='pending' ORDER BY id")
        return await cur.fetchall()


async def all_uids():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT uid FROM users")
        return [r[0] for r in await cur.fetchall()]


async def stats_row():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("""SELECT
            (SELECT COUNT(*) FROM users) u,
            (SELECT COALESCE(SUM(stake),0) FROM bets) st,
            (SELECT COALESCE(SUM(payout),0) FROM bets WHERE won=1) po,
            (SELECT COUNT(*) FROM rounds WHERE status='closed') rd""")
        return await cur.fetchone()

# ─────────────────────────── ENGINE ───────────────────────────
def weighted_result():
    global FORCE_NEXT
    if FORCE_NEXT is not None:
        r, FORCE_NEXT = FORCE_NEXT, None
        return r
    return random.choices(range(10), weights=WEIGHTS, k=1)[0]


def settle(side, stake, result):
    """Returns (won, payout_including_stake)."""
    bs = "SMALL" if result <= 4 else "BIG"
    colour = "VIOLET" if result == 0 else ("RED" if result % 2 else "GREEN")

    if side in ("BIG", "SMALL"):
        won, rate, edge = side == bs, PAYOUT[side], EDGE[side]
    elif side in ("RED", "GREEN"):
        won, rate, edge = side == colour, PAYOUT[side], EDGE[side]
    elif side == "VIOLET":
        won, rate, edge = result in (0, 5), PAYOUT["VIOLET"], EDGE["VIOLET"]
    elif side.startswith("NUM_"):
        won, rate, edge = int(side[4:]) == result, PAYOUT["NUM"], EDGE["NUM"]
    else:
        return False, 0.0

    if not won:
        return False, 0.0
    return True, round(stake + stake * (rate - 1) * (1 - edge), 2)

# ─────────────────────────── UI ───────────────────────────
def side_kb(rid):
    rows, row = [], []
    for label, code in SIDES:
        row.append(InlineKeyboardButton(label, callback_data=f"bet|{rid}|{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    row.append(InlineKeyboardButton("🔢 Number 0-9", callback_data=f"bet|{rid}|NUM"))
    rows.append(row)
    rows.append([InlineKeyboardButton("📊 History", callback_data="hist")])
    return InlineKeyboardMarkup(rows)


def main_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🟢 Play now", callback_data="play")],
        [InlineKeyboardButton("💰 Balance", callback_data="bal"),
         InlineKeyboardButton("📥 Deposit", callback_data="dep")],
        [InlineKeyboardButton("📊 History", callback_data="hist")],
    ])

# ─────────────────────────── HANDLERS ───────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    await ensure_user(u.id, u.username or u.first_name)
    await update.message.reply_text(
        f"👋 Welcome {u.first_name}\n"
        f"Balance: `{await get_balance(u.id):.2f}` USDT\n\n"
        f"Bet Big/Small, Red/Green, Violet or a number. Result har {PERIOD_SECONDS}s.",
        reply_markup=main_kb(), parse_mode="Markdown")


async def cmd_balance(update, ctx):
    await update.message.reply_text(f"💰 `{await get_balance(update.effective_user.id):.2f}` USDT",
                                    parse_mode="Markdown")


async def cmd_deposit(update, ctx):
    await ensure_user(update.effective_user.id, update.effective_user.first_name)
    PENDING[update.effective_user.id] = (None, "DEP")
    await update.message.reply_text(
        "Transfer USDT (TRC20) to:\n`TXXXXXXXXXXXXXXXXXXXXXXXXX`\n\n"
        "Phir yahan amount bhejo, e.g. `20`.", parse_mode="Markdown")


async def on_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    d = q.data.split("|")
    uid = q.from_user.id
    await ensure_user(uid, q.from_user.first_name)

    if d[0] == "bal":
        return await q.message.reply_text(f"💰 `{await get_balance(uid):.2f}` USDT", parse_mode="Markdown")

    if d[0] == "dep":
        PENDING[uid] = (None, "DEP")
        return await q.message.reply_text(
            "Transfer USDT (TRC20) to:\n`TXXXXXXXXXXXXXXXXXXXXXXXXX`\n\nPhir amount bhejo, e.g. `20`.",
            parse_mode="Markdown")

    if d[0] == "hist":
        rows = await history()
        txt = "\n".join(f"{p} → {r} {bs} {c}" for p, r, bs, c in rows) or "no rounds yet"
        return await q.message.reply_text(f"📊 Last results:\n```\n{txt}\n```", parse_mode="Markdown")

    if d[0] == "play":
        rid = ctx.bot_data.get("current_round")
        if not rid:
            return await q.message.reply_text("⏳ Koi round nahi chal raha, 2 second ruko.")
        return await q.message.reply_text("Pick a side:", reply_markup=side_kb(rid))

    if d[0] == "bet":
        rid, side = int(d[1]), d[2]
        if not await round_open(rid):
            return await q.message.reply_text("⏱ Round band ho gaya. Agla try karo.")
        if await open_bet_count(rid, uid) >= MAX_OPEN_BETS:
            return await q.message.reply_text(f"Max {MAX_OPEN_BETS} bets per round.")
        if time.time() - await last_bet(uid) < COOLDOWN:
            return await q.message.reply_text("🐢 Ek second ruko.")
        PENDING[uid] = (rid, "NUM_" if side == "NUM" else side)
        if side == "NUM":
            return await q.message.reply_text("Digit bhejo (0-9):")
        await q.message.reply_text(f"*{side}* — stake bhejo (min {MIN_BET}, max {MAX_BET}):", parse_mode="Markdown")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    text = update.message.text.strip()

    if uid in PENDING and PENDING[uid][1] == "DEP":
        PENDING.pop(uid)
        try:
            amt = float(text)
            assert amt > 0
        except Exception:
            return await update.message.reply_text("Valid amount bhejo, e.g. `20`", parse_mode="Markdown")
        dep_id = await new_deposit(uid, amt)
        for a in ADMIN_IDS:
            await ctx.bot.send_message(a, f"💰 Deposit #{dep_id} — {uid} — {amt:.2f} USDT\n/approve {dep_id}")
        return await update.message.reply_text(f"🧾 #{dep_id} recorded: {amt:.2f} USDT. Admin confirm karega.")

    if uid not in PENDING:
        return

    try:
        amount = float(text)
    except ValueError:
        return await update.message.reply_text("Number bhejo, e.g. `5`", parse_mode="Markdown")

    rid, side = PENDING.pop(uid)

    if side == "NUM_":
        if not (0 <= amount <= 9) or amount != int(amount):
            PENDING[uid] = (rid, "NUM_")
            return await update.message.reply_text("Digit 0-9 bhejo.")
        PENDING[uid] = (rid, f"NUM_{int(amount)}")
        return await update.message.reply_text(f"Digit *{int(amount)}* — ab stake bhejo:", parse_mode="Markdown")

    if amount < MIN_BET:
        return await update.message.reply_text(f"Min stake {MIN_BET}")
    if amount > MAX_BET:
        return await update.message.reply_text(f"Max stake {MAX_BET}")
    if not await round_open(rid):
        return await update.message.reply_text("⏱ Round band. Agla try karo.")

    if not await place_bet(rid, uid, side, amount):
        return await update.message.reply_text(f"❌ Balance kam: `{await get_balance(uid):.2f}`", parse_mode="Markdown")

    await update.message.reply_text(
        f"✅ {side} — {amount:.2f} USDT locked\nBalance: `{await get_balance(uid):.2f}`",
        parse_mode="Markdown")

# ─────────────────────────── ADMIN ───────────────────────────
def admin_only(fn):
    async def wrap(update, ctx):
        if update.effective_user.id not in ADMIN_IDS:
            return await update.message.reply_text("Admin only.")
        return await fn(update, ctx)
    return wrap


@admin_only
async def cmd_approve(update, ctx):
    if not ctx.args:
        return await update.message.reply_text("Usage: /approve <id>")
    r = await approve_deposit(int(ctx.args[0]))
    if not r:
        return await update.message.reply_text("Pending deposit nahi mila.")
    uid, amt = r
    await update.message.reply_text(f"✅ {amt:.2f} credited to {uid}")
    try:
        await ctx.bot.send_message(uid, f"💰 Deposit confirmed: {amt:.2f} USDT.")
    except Exception:
        pass


@admin_only
async def cmd_pending(update, ctx):
    rows = await pending_deposits()
    if not rows:
        return await update.message.reply_text("Koi pending deposit nahi.")
    await update.message.reply_text("\n".join(f"#{i} — {u} — {a:.2f}" for i, u, a in rows))


@admin_only
async def cmd_setbal(update, ctx):
    if len(ctx.args) < 2:
        return await update.message.reply_text("Usage: /setbal <uid> <amount>")
    await add_balance(int(ctx.args[0]), float(ctx.args[1]))
    await update.message.reply_text("Done.")


@admin_only
async def cmd_force(update, ctx):
    global FORCE_NEXT
    if not ctx.args or not (0 <= int(ctx.args[0]) <= 9):
        return await update.message.reply_text("Usage: /force <0-9>")
    FORCE_NEXT = int(ctx.args[0])
    await update.message.reply_text(f"Next result forced: {FORCE_NEXT}")


@admin_only
async def cmd_stats(update, ctx):
    r = await stats_row()
    await update.message.reply_text(
        f"Users: {r['u']}\nRounds: {r['rd']}\nTurnover: {r['st']:.2f}\nPaid: {r['po']:.2f}\n"
        f"House: {r['st'] - r['po']:.2f}")

# ─────────────────────────── ROUND LOOP ───────────────────────────
async def run_rounds(app: Application):
    n = 0
    while True:
        n += 1
        period = datetime.datetime.utcnow().strftime("%Y%m%d") + f"-{n:04d}"
        rid = await open_round(period)
        app.bot_data["current_round"] = rid

        msg = (f"⏳ *Round {period}* — {PERIOD_SECONDS}s\n"
               f"Big/Small, Red/Green, Violet ya number pick karo.")
        for u in await all_uids():
            try:
                await app.bot.send_message(u, msg, reply_markup=side_kb(rid), parse_mode="Markdown")
            except Exception:
                pass

        await asyncio.sleep(PERIOD_SECONDS)

        result = weighted_result()
        colour, bs = await close_round(rid, result)

        losers = 0
        for bet_id, uid, side, stake in await round_bets(rid):
            won, payout = settle(side, stake, result)
            await mark_settled(bet_id, won, payout)
            if won:
                await add_balance(uid, payout)
                try:
                    await app.bot.send_message(uid, f"🎉 WIN {payout:.2f} USDT\nResult: {result} — {bs} {colour}")
                except Exception:
                    pass
            else:
                losers += 1
            await asyncio.sleep(0.05)

        for a in ADMIN_IDS:
            try:
                await app.bot.send_message(a, f"✅ {period} → {result} {bs} {colour} | {losers} loser")
            except Exception:
                pass
        await asyncio.sleep(3)


async def post_init(app: Application):
    asyncio.create_task(run_rounds(app))

# ─────────────────────────── MAIN ───────────────────────────
def main():
    if TOKEN.startswith("PUT_"):
        raise SystemExit("BOT_TOKEN set karo (env var ya file ke top pe).")
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("bal", cmd_balance))
    app.add_handler(CommandHandler("deposit", cmd_deposit))
    app.add_handler(CommandHandler("approve", cmd_approve))
    app.add_handler(CommandHandler("pending", cmd_pending))
    app.add_handler(CommandHandler("setbal", cmd_setbal))
    app.add_handler(CommandHandler("force", cmd_force))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CallbackQueryHandler(on_cb))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    print("Bot running.")
    app.run_polling()


if __name__ == "__main__":
    asyncio.run(db_init())
    main()