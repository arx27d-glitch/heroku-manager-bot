"""Heroku Manager Telegram Bot — apna poora Heroku account Telegram se 24/7 control karo."""
import asyncio
import html
import io
import logging
import sys
import time

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, filters

import config
from heroku_api import Heroku, HerokuError

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("heroku-bot")

hk = Heroku(config.HEROKU_API_KEY)
OWNER = filters.User(user_id=config.OWNER_IDS)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

COMMANDS = [
    ("help", "Saare commands"),
    ("apps", "Saare apps (buttons ke saath)"),
    ("app", "<app> — app info + control menu"),
    ("restart", "<app> [dyno] — restart"),
    ("redeploy", "<app> — current code dobara deploy"),
    ("deploy", "<app> <user/repo> [branch] — GitHub se deploy"),
    ("logs", "<app> [lines] — logs"),
    ("dynos", "<app> — dyno status"),
    ("scale", "<app> <type> <qty> — dyno scale"),
    ("stop", "<app> [type] — app band (scale 0)"),
    ("startapp", "<app> [type] [qty] — app chalu"),
    ("maintenance", "<app> on|off"),
    ("config", "<app> — config vars (masked)"),
    ("getvar", "<app> <KEY> — ek var ki value"),
    ("setvar", "<app> <KEY> <VALUE> — var set"),
    ("delvar", "<app> <KEY> — var delete"),
    ("releases", "<app> — last 10 releases"),
    ("rollback", "<app> <version> — purani release par wapas"),
    ("builds", "<app> — last 5 builds"),
    ("account", "Heroku account info"),
    ("monitor", "on|off|status — crashed dyno auto-restart"),
]


# ------------------------------------------------------------------ helpers
def esc(x) -> str:
    return html.escape(str(x))


def mask(v) -> str:
    v = str(v)
    return "•" * len(v) if len(v) <= 6 else f"{v[:3]}•••{v[-2:]}"


def ftime(s) -> str:
    return f"{s[:16].replace('T', ' ')} UTC" if s else "-"


async def send(update: Update, text: str, **kw):
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW, **kw
    )


def heroku_cmd(usage: str = "", min_args: int = 0):
    """Args check + Heroku errors ko chat mein dikhane wala decorator."""
    def deco(fn):
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if len(context.args) < min_args:
                await send(update, f"Usage: <code>{esc(usage)}</code>")
                return
            try:
                await fn(update, context)
            except HerokuError as e:
                await send(update, f"❌ Heroku error:\n<code>{esc(e)}</code>")
        return wrapper
    return deco


def app_menu(app: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardButton
    return InlineKeyboardMarkup([
        [b("ℹ️ Info", callback_data=f"x:info:{app}"), b("⚙️ Dynos", callback_data=f"x:dynos:{app}")],
        [b("🔄 Restart", callback_data=f"x:restart:{app}"), b("🚀 Redeploy", callback_data=f"x:redeploy:{app}")],
        [b("📜 Logs", callback_data=f"x:logs:{app}")],
        [b("🛠 Maint ON", callback_data=f"x:mon:{app}"), b("✅ Maint OFF", callback_data=f"x:moff:{app}")],
        [b("« Saare apps", callback_data="list")],
    ])


async def apps_keyboard():
    apps = sorted(a["name"] for a in await hk.apps())
    rows, row = [], []
    for name in apps:
        row.append(InlineKeyboardButton(name, callback_data=f"m:{name}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return apps, InlineKeyboardMarkup(rows)


# ------------------------------------------------------------------ text builders
async def text_info(app: str) -> str:
    a = await hk.app(app)
    dynos = await hk.dynos(app)
    up = sum(1 for d in dynos if d["state"] == "up")
    return (
        f"📦 <b>{esc(a['name'])}</b>\n"
        f"URL: {esc(a.get('web_url') or '-')}\n"
        f"Region: {esc(a['region']['name'])} | Stack: {esc(a['stack']['name'])}\n"
        f"Owner: {esc(a['owner']['email'])}\n"
        f"Maintenance: {'🛠 ON' if a['maintenance'] else 'OFF'}\n"
        f"Last release: {ftime(a.get('released_at'))}\n"
        f"Dynos: {up}/{len(dynos)} up"
    )


async def text_dynos(app: str) -> str:
    dynos = await hk.dynos(app)
    if not dynos:
        return f"<b>{esc(app)}</b>: koi dyno nahi chal raha (scale 0 ya stopped)."
    icon = {"up": "🟢", "starting": "🟡", "restarting": "🟡", "crashed": "🔴", "idle": "⚪", "down": "⚫"}
    lines = [f"⚙️ <b>{esc(app)}</b> dynos:"]
    for d in dynos:
        lines.append(f"{icon.get(d['state'], '•')} <code>{esc(d['name'])}</code> "
                     f"{esc(d['state'])} ({esc(d['size'])}) — {ftime(d.get('updated_at'))}")
    return "\n".join(lines)


async def warn_self(update: Update, app: str):
    if config.SELF_APP and app == config.SELF_APP:
        await send(update, "♻️ Ye wahi app hai jis par main chal raha hoon. "
                           "Main restart ho raha hoon, 20–40 sec mein wapas aa jaunga.")


async def do_restart(update: Update, app: str, dyno: str | None = None) -> str:
    await warn_self(update, app)
    if dyno:
        await hk.restart_dyno(app, dyno)
        return f"🔄 <b>{esc(app)}</b> ka dyno <code>{esc(dyno)}</code> restart ho gaya."
    await hk.restart_all(app)
    return f"🔄 <b>{esc(app)}</b> ke saare dynos restart ho gaye."


async def do_redeploy(update: Update, app: str) -> str:
    await warn_self(update, app)
    r = await hk.redeploy(app)
    return (f"🚀 <b>{esc(app)}</b> redeploy ho gaya.\n"
            f"Nayi release: v{r['version']} — {esc(r['description'])}")


async def send_logs(update: Update, app: str, lines: int):
    text = (await hk.logs(app, lines)).strip() or "(logs khali hain)"
    msg = update.effective_message
    if len(text) > 3500:
        f = io.BytesIO(text.encode())
        f.name = f"{app}-logs.txt"
        await msg.reply_document(f, caption=f"📜 {app} — last {lines} lines")
    else:
        await msg.reply_text(f"📜 <b>{esc(app)}</b>\n<pre>{esc(text)}</pre>", parse_mode=ParseMode.HTML)


# ------------------------------------------------------------------ commands
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, "👋 <b>Heroku Manager Bot</b> ready hai.\n"
                       "/apps dabao apps dekhne ke liye, ya /help saare commands ke liye.")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["<b>Commands</b>"] + [f"/{c} {esc(d)}" for c, d in COMMANDS]
    await send(update, "\n".join(lines))


async def not_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id if update.effective_user else "?"
    log.warning("Non-owner message from user_id=%s (OWNER_ID=%s)", uid, config.OWNER_IDS)
    await send(update, f"⛔ Aap is bot ke owner nahi ho.\n"
                       f"Aapka Telegram ID: <code>{uid}</code>\n\n"
                       f"Agar ye aapka bot hai to Heroku Config Vars mein "
                       f"<code>OWNER_ID={uid}</code> set karo.")


async def id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send(update, f"🆔 Aapka Telegram ID: <code>{update.effective_user.id}</code>")


async def log_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Har aane wala message logs mein dikhe (debugging ke liye)."""
    u = update.effective_user
    m = update.effective_message
    if u and m and m.text:
        log.info("Message from %s (id=%s): %s", u.username or u.first_name, u.id, m.text[:50])


@heroku_cmd()
async def account(update, context):
    a = await hk.account()
    await send(update,
               f"👤 <b>{esc(a.get('name') or '-')}</b>\n"
               f"Email: {esc(a['email'])}\n"
               f"Verified: {a.get('verified')} | 2FA: {a.get('two_factor_authentication')}\n"
               f"Created: {ftime(a.get('created_at'))}")


@heroku_cmd()
async def apps(update, context):
    names, kb = await apps_keyboard()
    await send(update, f"📦 Aapke <b>{len(names)}</b> apps — kisi par tap karo:", reply_markup=kb)


@heroku_cmd("/app <app>", 1)
async def app_cmd(update, context):
    app = context.args[0]
    await send(update, await text_info(app), reply_markup=app_menu(app))


@heroku_cmd("/dynos <app>", 1)
async def dynos(update, context):
    await send(update, await text_dynos(context.args[0]))


@heroku_cmd("/restart <app> [dyno]", 1)
async def restart(update, context):
    dyno = context.args[1] if len(context.args) > 1 else None
    await send(update, await do_restart(update, context.args[0], dyno))


@heroku_cmd("/redeploy <app>", 1)
async def redeploy(update, context):
    await send(update, await do_redeploy(update, context.args[0]))


@heroku_cmd("/deploy <app> <user/repo> [branch]", 2)
async def deploy(update, context):
    app, repo = context.args[0], context.args[1]
    branch = context.args[2] if len(context.args) > 2 else "main"
    await warn_self(update, app)
    b = await hk.deploy_github(app, repo, branch)
    await send(update, f"🏗 <b>{esc(app)}</b> ka build shuru ho gaya ({esc(repo)}@{esc(branch)}).\n"
                       f"Build ID: <code>{esc(b['id'])}</code>\n"
                       f"Status dekhne ke liye: /builds {esc(app)}")


@heroku_cmd("/builds <app>", 1)
async def builds(update, context):
    app = context.args[0]
    icon = {"succeeded": "✅", "failed": "❌", "pending": "⏳"}
    lines = [f"🏗 <b>{esc(app)}</b> builds:"]
    for b in await hk.builds(app, 5):
        lines.append(f"{icon.get(b['status'], '•')} {esc(b['status'])} — {ftime(b['created_at'])} "
                     f"({esc((b.get('source_blob') or {}).get('version') or '-')})")
    await send(update, "\n".join(lines))


@heroku_cmd("/logs <app> [lines]", 1)
async def logs(update, context):
    n = int(context.args[1]) if len(context.args) > 1 and context.args[1].isdigit() else config.DEFAULT_LOG_LINES
    await send_logs(update, context.args[0], min(n, 1500))


@heroku_cmd("/scale <app> <type> <qty>", 3)
async def scale(update, context):
    app, typ, qty = context.args[0], context.args[1], int(context.args[2])
    if app == config.SELF_APP and qty == 0:
        await send(update, "⚠️ Isse bot khud band ho jayega. Ye Heroku dashboard se karo.")
        return
    await hk.scale(app, [{"type": typ, "quantity": qty}])
    await send(update, f"📐 <b>{esc(app)}</b>: {esc(typ)} = {qty}")


@heroku_cmd("/stop <app> [type]", 1)
async def stop(update, context):
    app = context.args[0]
    if app == config.SELF_APP:
        await send(update, "⚠️ Isse bot khud band ho jayega. Ye Heroku dashboard se karo.")
        return
    types = context.args[1:] or [f["type"] for f in await hk.formation(app)]
    await hk.scale(app, [{"type": t, "quantity": 0} for t in types])
    await send(update, f"⏹ <b>{esc(app)}</b> band: {esc(', '.join(types))} = 0")


@heroku_cmd("/startapp <app> [type] [qty]", 1)
async def startapp(update, context):
    app = context.args[0]
    qty = int(context.args[2]) if len(context.args) > 2 else 1
    types = [context.args[1]] if len(context.args) > 1 else [f["type"] for f in await hk.formation(app)]
    await hk.scale(app, [{"type": t, "quantity": qty} for t in types])
    await send(update, f"▶️ <b>{esc(app)}</b> chalu: {esc(', '.join(types))} = {qty}")


@heroku_cmd("/maintenance <app> on|off", 2)
async def maintenance(update, context):
    app, on = context.args[0], context.args[1].lower() in ("on", "true", "1")
    await hk.set_maintenance(app, on)
    await send(update, f"🛠 <b>{esc(app)}</b> maintenance: {'ON' if on else 'OFF'}")


@heroku_cmd("/config <app>", 1)
async def config_cmd(update, context):
    app = context.args[0]
    cfg = await hk.config(app)
    if not cfg:
        await send(update, f"<b>{esc(app)}</b> mein koi config var nahi hai.")
        return
    lines = [f"🔐 <b>{esc(app)}</b> config vars ({len(cfg)}):"]
    lines += [f"<code>{esc(k)}</code> = {esc(mask(v))}" for k, v in sorted(cfg.items())]
    lines.append("\nPoori value: /getvar &lt;app&gt; &lt;KEY&gt;")
    await send(update, "\n".join(lines))


@heroku_cmd("/getvar <app> <KEY>", 2)
async def getvar(update, context):
    app, key = context.args[0], context.args[1]
    cfg = await hk.config(app)
    if key not in cfg:
        await send(update, f"<code>{esc(key)}</code> nahi mila.")
        return
    await send(update, f"<code>{esc(key)}</code> =\n<code>{esc(cfg[key])}</code>")


@heroku_cmd("/setvar <app> <KEY> <VALUE>", 3)
async def setvar(update, context):
    app, key, value = context.args[0], context.args[1], " ".join(context.args[2:])
    await warn_self(update, app)
    try:  # secret value chat mein na rahe
        await update.effective_message.delete()
    except Exception:
        pass
    await hk.set_config(app, {key: value})
    await update.effective_chat.send_message(
        f"✅ <b>{esc(app)}</b>: <code>{esc(key)}</code> set ho gaya (app restart hoga).",
        parse_mode=ParseMode.HTML)


@heroku_cmd("/delvar <app> <KEY>", 2)
async def delvar(update, context):
    app, key = context.args[0], context.args[1]
    await warn_self(update, app)
    await hk.set_config(app, {key: None})
    await send(update, f"🗑 <b>{esc(app)}</b>: <code>{esc(key)}</code> delete ho gaya.")


@heroku_cmd("/releases <app>", 1)
async def releases(update, context):
    app = context.args[0]
    lines = [f"🧾 <b>{esc(app)}</b> releases:"]
    for r in await hk.releases(app, 10):
        cur = " ⭐ current" if r.get("current") else ""
        lines.append(f"v{r['version']} — {esc(r['description'])} [{esc(r['status'])}] "
                     f"{ftime(r['created_at'])}{cur}")
    lines.append("\nWapas jaane ke liye: /rollback &lt;app&gt; &lt;version&gt;")
    await send(update, "\n".join(lines))


@heroku_cmd("/rollback <app> <version>", 2)
async def rollback(update, context):
    app, ver = context.args[0], context.args[1].lstrip("vV")
    await warn_self(update, app)
    rel = await hk.release(app, ver)
    new = await hk.rollback(app, rel["id"])
    await send(update, f"⏪ <b>{esc(app)}</b> v{esc(ver)} par rollback. Nayi release: v{new['version']}")


async def monitor_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = (context.args[0].lower() if context.args else "status")
    if arg in ("on", "off"):
        context.bot_data["monitor"] = arg == "on"
    on = context.bot_data.get("monitor", config.AUTO_RESTART_CRASHED)
    watch = ", ".join(config.WATCH_APPS) or "saare apps"
    await send(update, f"👁 Auto-restart monitor: <b>{'ON' if on else 'OFF'}</b>\n"
                       f"Har {config.MONITOR_INTERVAL} min check | Apps: {esc(watch)}")


# ------------------------------------------------------------------ buttons
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in config.OWNER_IDS:
        await q.answer("⛔ Not allowed", show_alert=True)
        return
    await q.answer()
    data = q.data
    try:
        if data == "list":
            names, kb = await apps_keyboard()
            await q.edit_message_text(f"📦 Aapke <b>{len(names)}</b> apps — kisi par tap karo:",
                                      parse_mode=ParseMode.HTML, reply_markup=kb)
        elif data.startswith("m:"):
            app = data[2:]
            await q.edit_message_text(await text_info(app), parse_mode=ParseMode.HTML,
                                      reply_markup=app_menu(app), link_preview_options=NO_PREVIEW)
        elif data.startswith("x:"):
            _, action, app = data.split(":", 2)
            if action == "info":
                await send(update, await text_info(app))
            elif action == "dynos":
                await send(update, await text_dynos(app))
            elif action == "restart":
                await send(update, await do_restart(update, app))
            elif action == "redeploy":
                await send(update, await do_redeploy(update, app))
            elif action == "logs":
                await send_logs(update, app, config.DEFAULT_LOG_LINES)
            elif action in ("mon", "moff"):
                await hk.set_maintenance(app, action == "mon")
                await send(update, f"🛠 <b>{esc(app)}</b> maintenance: {'ON' if action == 'mon' else 'OFF'}")
    except HerokuError as e:
        await send(update, f"❌ Heroku error:\n<code>{esc(e)}</code>")


# ------------------------------------------------------------------ 24/7 monitor
async def monitor_job(context: ContextTypes.DEFAULT_TYPE):
    if not context.bot_data.get("monitor", config.AUTO_RESTART_CRASHED):
        return
    last = context.bot_data.setdefault("last_restart", {})
    try:
        names = config.WATCH_APPS or [a["name"] for a in await hk.apps()]
    except HerokuError as e:
        log.warning("Monitor: apps list fail: %s", e)
        return
    for app in names:
        try:
            crashed = [d for d in await hk.dynos(app) if d["state"] == "crashed"]
            for d in crashed:
                key = f"{app}/{d['name']}"
                if time.time() - last.get(key, 0) < 15 * 60:  # restart loop se bachne ke liye
                    continue
                await hk.restart_dyno(app, d["name"])
                last[key] = time.time()
                for uid in config.OWNER_IDS:
                    await context.bot.send_message(
                        uid, f"🔴➡️🟢 <b>{esc(app)}</b> ka dyno <code>{esc(d['name'])}</code> crash "
                             f"hua tha, maine auto-restart kar diya.", parse_mode=ParseMode.HTML)
        except HerokuError as e:
            log.warning("Monitor %s: %s", app, e)


# ------------------------------------------------------------------ startup
async def post_init(application: Application):
    me = await application.bot.get_me()
    log.info("✅ Telegram se connect ho gaya: @%s (id=%s)", me.username, me.id)
    try:
        a = await hk.account()
        log.info("✅ Heroku API key sahi hai: %s", a["email"])
    except HerokuError as e:
        log.error("❌ Heroku API key mein problem: %s", e)
    await application.bot.set_my_commands([BotCommand(c, d[:256]) for c, d in COMMANDS])
    if config.STARTUP_NOTIFY:
        for uid in config.OWNER_IDS:
            try:
                await application.bot.send_message(uid, "✅ Heroku Manager Bot online hai. /apps")
            except Exception as e:
                log.warning("Startup message fail (%s): pehle bot ko /start bhejo.", e)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    from telegram.error import Conflict
    if isinstance(context.error, Conflict):
        log.error("❌ CONFLICT: Yahi BOT_TOKEN kahin aur bhi chal raha hai (dusra Heroku app, "
                  "PC ya VPS). Wahan bot band karo, sirf ek jagah chalna chahiye.")
        return
    log.error("Unhandled error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(f"⚠️ Error: {context.error}")
        except Exception:
            pass


def main():
    app = Application.builder().token(config.BOT_TOKEN).post_init(post_init).build()

    from telegram.ext import MessageHandler
    app.add_handler(MessageHandler(filters.ALL, log_update), group=-1)  # sirf logging
    app.add_handler(CommandHandler("id", id_cmd))

    handlers = {
        "start": start, "help": help_cmd, "account": account, "apps": apps, "app": app_cmd,
        "dynos": dynos, "restart": restart, "redeploy": redeploy, "deploy": deploy,
        "builds": builds, "logs": logs, "scale": scale, "stop": stop, "startapp": startapp,
        "maintenance": maintenance, "config": config_cmd, "getvar": getvar, "setvar": setvar,
        "delvar": delvar, "releases": releases, "rollback": rollback, "monitor": monitor_cmd,
    }
    for name, fn in handlers.items():
        app.add_handler(CommandHandler(name, fn, filters=OWNER))
    app.add_handler(MessageHandler(filters.COMMAND & ~OWNER, not_owner))  # baaki logon ke liye
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_error_handler(on_error)

    app.job_queue.run_repeating(monitor_job, interval=config.MONITOR_INTERVAL * 60, first=60)

    log.info("Bot start ho raha hai... (Python %s)", sys.version.split()[0])
    # Python 3.14+ mein default event loop nahi hota, isliye khud banate hain
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
