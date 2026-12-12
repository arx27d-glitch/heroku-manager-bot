"""Heroku Manager Telegram Bot.

Control your whole Heroku account from Telegram: create/deploy apps from GitHub, set config vars,
restart, scale, logs, add-ons, domains, rollback, auto-restart of crashed dynos. 24/7.
"""
import asyncio
import contextvars
import html
import io
import logging
import re
import secrets
import sys
import time

from telegram import BotCommand, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Conflict
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, TypeHandler, filters)

import config
import db as dbm
from heroku_api import (Heroku, HerokuError, github_default_branch, github_tarball, norm_repo)
from ui import Ui

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("heroku-bot")

store = dbm.DB(config.MONGODB_URI, config.ENC_KEY)
OWNER = filters.User(user_id=config.OWNER_IDS)

# Per-request context: which Telegram user, which Heroku workspace, which Heroku client.
_uid = contextvars.ContextVar("uid", default=0)
_ws = contextvars.ContextVar("ws", default=None)
_nws = contextvars.ContextVar("nws", default=0)
_who = contextvars.ContextVar("who", default="?")
_cur_hk = contextvars.ContextVar("hk", default=None)


class _HKProxy:
    """`hk.something()` always talks to the Heroku account of the current workspace."""

    def __getattr__(self, name):
        c = _cur_hk.get()
        if c is None:
            raise HerokuError("No Heroku account linked. Open the menu and link your API key.")
        return getattr(c, name)


hk = _HKProxy()
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
APP_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,29}$")
VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PAGE_SIZE = 10


# =============================================================== helpers
def esc(x) -> str:
    return html.escape(str(x))


def mask(v) -> str:
    v = str(v)
    return "•" * len(v) if len(v) <= 6 else f"{v[:3]}•••{v[-2:]}"


def ftime(s) -> str:
    return f"{s[:16].replace('T', ' ')} UTC" if s else "-"


def is_self(app: str) -> bool:
    return bool(config.SELF_APP) and app == config.SELF_APP


def parse_vars(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:]
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if VAR_KEY_RE.match(k):
            out[k] = v
    return out


# ------------------------------------------------------------- rendering with safe fallbacks
def _premium(ctx, uid) -> bool:
    mode = config.PREMIUM_MODE
    if mode == "on":
        return True
    if mode == "off":
        return False
    return bool(ctx.application.bot_data.get("prem", {}).get(uid))


def _attempts(ctx, uid):
    bd = ctx.application.bot_data
    emoji = _premium(ctx, uid) and not bd.get("emoji_broken")
    styled = not bd.get("style_broken")
    out = []
    for s_ in [(emoji, styled), (False, styled), (False, False)]:
        if s_ not in out:
            out.append(s_)
    return out


async def emit(ctx, builder, sender, uid):
    """builder(ui) -> (text, rows). sender(text, markup) sends/edits. Retries without fancy features."""
    last = None
    for emoji, styled in _attempts(ctx, uid):
        ui = Ui(emoji, styled)
        text, rows = builder(ui)
        markup = InlineKeyboardMarkup(rows) if rows else None
        try:
            return await sender(text, markup)
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return None
            last = e
            log.warning("Send failed (emoji=%s styled=%s): %s", emoji, styled, e)
            bd = ctx.application.bot_data
            if emoji:
                bd["emoji_broken"] = True
            elif styled:
                bd["style_broken"] = True
    raise last


async def show(update: Update, ctx, builder, edit: bool = False):
    """Reply with a screen (or edit the message the button was on)."""
    q = update.callback_query
    chat = update.effective_chat

    async def sender(text, markup):
        if edit and q and q.message:
            try:
                return await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                                 link_preview_options=NO_PREVIEW)
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    return None
                if "no text in the message" not in str(e).lower():
                    raise
        return await ctx.bot.send_message(chat.id, text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                          link_preview_options=NO_PREVIEW)

    return await emit(ctx, builder, sender, update.effective_user.id)


async def post(ctx, chat_id: int, builder):
    async def sender(text, markup):
        return await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                          link_preview_options=NO_PREVIEW)
    return await emit(ctx, builder, sender, chat_id)


async def update_msg(ctx, msg, builder):
    async def sender(text, markup):
        return await ctx.bot.edit_message_text(text, chat_id=msg.chat_id, message_id=msg.message_id,
                                               parse_mode=ParseMode.HTML, reply_markup=markup,
                                               link_preview_options=NO_PREVIEW)
    return await emit(ctx, builder, sender, msg.chat_id)


# ------------------------------------------------------------- auth, workspaces, logger group
_clients: dict[int, tuple[str, Heroku]] = {}


def client_for(ws: dict) -> Heroku:
    c = _clients.get(ws["_id"])
    if c and c[0] == ws["key"]:
        return c[1]
    try:
        key = store.dec(ws["key"])
    except Exception:
        raise HerokuError("Stored API key cannot be decrypted. Please link your Heroku API key again.")
    cli = Heroku(key)
    _clients[ws["_id"]] = (ws["key"], cli)
    return cli


def who_html(u) -> str:
    uname = f" @{u.username}" if u.username else ""
    return f"{html.escape(u.full_name)}{uname} (<code>{u.id}</code>)"


async def glog(bot, text: str):
    """Send an event to the logger group (never contains secrets)."""
    chat = await store.logger_chat() or config.LOG_GROUP_ID
    if not chat:
        return
    try:
        await bot.send_message(chat, text, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW)
    except Exception as e:
        log.warning("Logger group message failed: %s", e)


async def bind(u, user: dict | None = None):
    """Resolve the Heroku workspace this user is currently working on and set the context."""
    user = user or await store.get_user(u.id) or {}
    wss = await store.workspaces_for(u.id)
    ws = None
    if wss:
        active = user.get("active")
        ws = (next((w for w in wss if w["_id"] == active), None)
              or next((w for w in wss if w["_id"] == u.id), None) or wss[0])
    _uid.set(u.id)
    _nws.set(len(wss))
    _who.set(who_html(u))
    _cur_hk.set(None)
    if ws:
        try:
            _cur_hk.set(client_for(ws))
        except HerokuError:
            ws = None
    _ws.set(ws)
    return ws


def authed(fn):
    """Every user may use the bot with THEIR OWN Heroku account. Banned users are blocked."""
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        u = update.effective_user
        if not u:
            return
        user, is_new = await store.touch_user(u)
        ctx.application.bot_data.setdefault("prem", {})[u.id] = bool(getattr(u, "is_premium", False))
        if is_new:
            await glog(ctx.bot, f"🆕 <b>New user</b>: {who_html(u)}")
        if user.get("banned") and u.id not in config.OWNER_IDS:
            if update.callback_query:
                await update.callback_query.answer("You are banned.", show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text("You are banned from using this bot.")
            return
        await bind(u, user)
        return await fn(update, ctx)
    return wrapper


def is_bot_owner() -> bool:
    return _uid.get() in config.OWNER_IDS


def txt(text: str, rows=None):
    """Builder for a plain text screen."""
    return lambda ui: (ui.t(text), rows(ui) if callable(rows) else rows)


def back_row(ui, to: str = "home", label: str = "Back"):
    return [ui.b(label, to, "back")]


# =============================================================== screens
def scr_onboard(ui: Ui):
    text = ui.t(
        ":star: <b>Welcome to Heroku Control Center</b>\n\n"
        "Link your Heroku account once, then manage everything from Telegram: create and deploy apps, "
        "variables, restart, scale, logs and more.\n\n"
        "<b>How to get your Heroku API key</b>\n"
        "1. Open dashboard.heroku.com/account and tap <b>Reveal</b> next to API Key\n"
        "    (or run <code>heroku authorizations:create</code> in the CLI)\n"
        "2. Tap the button below and paste the key here\n\n"
        ":cfg: Your key is stored <b>encrypted</b>. Only you (and admins you add) can use it. "
        "Your message with the key is deleted right away.")
    rows = [[ui.b("Link Heroku API key", "link", "key", "success")], [ui.b("Help", "help", "info")]]
    return text, rows


def scr_home(ui: Ui):
    ws, uid = _ws.get(), _uid.get()
    if not ws:
        return scr_onboard(ui)
    mine = ws["_id"] == uid
    whose = "your Heroku account" if mine else f"{esc(ws.get('owner_name', '?'))}'s Heroku account"
    text = ui.t(
        ":star: <b>Heroku Control Center</b>\n\n"
        f"Working on {whose}\n<code>{esc(ws.get('email', ''))}</code>\n\n"
        "Create apps, deploy from GitHub, edit variables, restart, scale and more. No need to open Heroku.")
    rows = [
        [ui.b("My Apps", "apps:0", "apps", "primary"), ui.b("New App", "new", "new", "success")],
        [ui.b("Account", "acct", "acct"), ui.b("Auto-Restart", "mon", "mon")],
        [ui.b("Admins", "adm", "ghost"), ui.b("Help", "help", "info")],
    ]
    if _nws.get() > 1:
        rows.append([ui.b("Switch Heroku account", "ws", "net")])
    if mine:
        rows.append([ui.b("Replace API key", "link", "key"), ui.b("Unlink", "unlink", "del", "danger")])
    if is_bot_owner():
        rows.append([ui.b("Owner Panel", "own", "alert", "primary")])
    return text, rows


def scr_help(ui: Ui):
    text = ui.t(
        ":info: <b>Help</b>\n\n"
        ":key: Link <b>your own</b> Heroku API key. Only you can use your account.\n"
        ":new: <b>New App</b> - wizard: name, region, GitHub repo, variables, deploy.\n"
        ":apps: <b>My Apps</b> - every Heroku action is a button.\n"
        ":cfg: <b>Config Vars</b> - paste <code>KEY=value</code> lines or send a .env file.\n"
        ":ghost: <b>Admins</b> - give people access to your Heroku through this bot.\n"
        ":mon: <b>Auto-Restart</b> - crashed dynos are restarted automatically.\n\n"
        "<b>Commands</b>\n"
        "/start - menu | /apps | /new | /logs &lt;app&gt; [lines] | /cancel | /id\n"
        "/addadmin &lt;id or @username&gt; | /rmadmin &lt;id&gt; | /admins")
    return text, [back_row(ui)]


def scr_admins(ui: Ui, ws: dict, mine: bool, infos: dict):
    ids = ws.get("admins", [])
    lines = [f":ghost: <b>Admins of this Heroku account</b>",
             f"Owner: {esc(ws.get('owner_name', '?'))} (<code>{ws['_id']}</code>)"]
    rows = []
    if ids:
        lines.append("\nAdmins (full access to this Heroku account):")
    for i in ids:
        d = infos.get(i, {})
        label = d.get("name") or str(i)
        un = f" @{d['username']}" if d.get("username") else ""
        lines.append(f"- {esc(label)}{esc(un)} (<code>{i}</code>)")
        if mine:
            rows.append([ui.b(f"Remove {label}"[:40], f"admx:{i}", "del", "danger")])
    if not ids:
        lines.append("\nNo admins yet.")
    if mine:
        rows.insert(0, [ui.b("Add admin", "admadd", "new", "success")])
        lines.append(f"\nLimit: {config.MAX_ADMINS}. Only the owner can add or remove admins.")
    rows.append(back_row(ui))
    return ui.t("\n".join(lines)), rows


def scr_workspaces(ui: Ui, wss: list, current: int):
    lines = [":net: <b>Choose a Heroku account</b>"]
    rows = []
    for w in wss:
        tag = "yours" if w["_id"] == _uid.get() else f"{w.get('owner_name', '?')}'s"
        lines.append(f"- {esc(tag)}: <code>{esc(w.get('email', ''))}</code>" + (" (active)" if w["_id"] == current else ""))
        rows.append([ui.b(f"{tag}: {w.get('email', '')}"[:45], f"wss:{w['_id']}", "check")])
    rows.append(back_row(ui))
    return ui.t("\n".join(lines)), rows


def scr_owner(ui: Ui, st: dict):
    text = ui.t(f":alert: <b>Owner Panel</b>\n\nUsers: <b>{st['users']}</b>\nLinked Heroku accounts: "
                f"<b>{st['workspaces']}</b>\nBanned: <b>{st['banned']}</b>\n\n"
                "Commands: /ban &lt;id&gt; | /unban &lt;id&gt; | /broadcast &lt;text&gt; | /setlogger (inside your log group)")
    return text, [[ui.b("Users", "usr:0", "apps", "primary")], back_row(ui)]


def scr_users(ui: Ui, users: list, wsids: set, page: int, total: int, size: int):
    lines = [f":apps: <b>Users</b> ({total}) - page {page + 1}"]
    for d in users:
        un = f" @{d['username']}" if d.get("username") else ""
        flag = " [Heroku]" if d["_id"] in wsids else ""
        ban = " [BANNED]" if d.get("banned") else ""
        lines.append(f"- {esc(d.get('name', '?'))}{esc(un)} <code>{d['_id']}</code>{flag}{ban}")
    nav = []
    if page > 0:
        nav.append(ui.b("Prev", f"usr:{page - 1}", "back"))
    if (page + 1) * size < total:
        nav.append(ui.b("Next", f"usr:{page + 1}", "up"))
    rows = ([nav] if nav else []) + [[ui.b("Owner Panel", "own", "alert")]]
    return ui.t("\n".join(lines)), rows


def scr_apps(ui: Ui, names: list[str], page: int):
    total = len(names)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = names[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    rows, row = [], []
    for n in chunk:
        row.append(ui.b(n, f"app:{n}", "apps"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    nav = []
    if page > 0:
        nav.append(ui.b("Prev", f"apps:{page - 1}", "back"))
    if page < pages - 1:
        nav.append(ui.b("Next", f"apps:{page + 1}", "up"))
    if nav:
        rows.append(nav)
    rows.append([ui.b("New App", "new", "new", "success"), ui.b("Home", "home", "back")])
    head = f":apps: <b>Your apps</b> ({total})"
    if pages > 1:
        head += f" - page {page + 1}/{pages}"
    if not total:
        head += "\n\nYou have no apps yet. Tap <b>New App</b> to create one."
    return ui.t(head), rows


def scr_app(ui: Ui, a: dict, dynos: list):
    up = sum(1 for d in dynos if d["state"] == "up")
    maint = a.get("maintenance")
    text = ui.t(
        f":apps: <b>{esc(a['name'])}</b>\n"
        f":web: {esc(a.get('web_url') or '-')}\n"
        f":dyno: Dynos: <b>{up}/{len(dynos)}</b> up\n"
        f":stack: Stack: {esc(a['stack']['name'])} | Region: {esc(a['region']['name'])}\n"
        f":time: Last release: {ftime(a.get('released_at'))}\n"
        f":maint: Maintenance: <b>{'ON' if maint else 'OFF'}</b>")
    n = a["name"]
    rows = [
        [ui.b("Restart", f"rs:{n}", "restart", "primary"), ui.b("Redeploy", f"rd:{n}", "deploy", "success")],
        [ui.b("Deploy from GitHub", f"gh:{n}", "bolt", "primary")],
        [ui.b("Logs", f"lg:{n}", "logs"), ui.b("Dynos / Scale", f"dy:{n}", "dyno")],
        [ui.b("Config Vars", f"cf:{n}", "cfg"), ui.b("Releases", f"rl:{n}", "rel")],
        [ui.b("Add-ons", f"ad:{n}", "addon"), ui.b("Domains", f"dm:{n}", "domain")],
        [ui.b("Maintenance " + ("OFF" if maint else "ON"), f"mt:{n}:{0 if maint else 1}", "maint"),
         ui.b("Stack / Buildpacks", f"sk:{n}", "stack")],
        [ui.b("Stop All", f"so:{n}", "stop", "danger"), ui.b("Start All", f"sa:{n}", "start", "success")],
        [ui.b("Rename", f"rn:{n}", "rename"), ui.b("Delete App", f"del:{n}", "del", "danger")],
        [ui.b("All apps", "apps:0", "back")],
    ]
    return text, rows


def scr_dynos(ui: Ui, app: str, dynos: list, formation: list):
    icon = {"up": "🟢", "starting": "🟡", "restarting": "🟡", "crashed": "🔴", "idle": "⚪", "down": "⚫"}
    lines = [f":dyno: <b>{esc(app)}</b> dynos"]
    if dynos:
        for d in dynos:
            lines.append(f"{icon.get(d['state'], '•')} <code>{esc(d['name'])}</code> {esc(d['state'])} "
                         f"({esc(d['size'])})")
    else:
        lines.append("No dynos running.")
    lines.append("\n<b>Scale process types</b> (tap a number):")
    rows = []
    for f in formation:
        t = f["type"]
        qty = f["quantity"]
        rows.append([ui.b(f"{t} [{qty}] ->", "noop")] +
                    [ui.b(str(q), f"sc:{app}:{t}:{q}", None, "success" if q else "danger") for q in (0, 1, 2)])
    rows.append([ui.b("Refresh", f"dy:{app}", "restart"), ui.b("Back", f"app:{app}", "back")])
    return ui.t("\n".join(lines)), rows


def scr_config(ui: Ui, app: str, cfg: dict):
    keys = sorted(cfg)
    lines = [f":cfg: <b>{esc(app)}</b> config vars ({len(keys)})", "Tap a variable to view, edit or delete it."]
    rows, row = [], []
    for i, k in enumerate(keys[:40]):
        row.append(ui.b(k[:28], f"ck:{app}:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([ui.b("Add / Paste Vars", f"cfa:{app}", "new", "success")])
    rows.append([ui.b("Back", f"app:{app}", "back")])
    return ui.t("\n".join(lines)), rows


def scr_var(ui: Ui, app: str, idx: int, key: str, value: str):
    text = ui.t(f":cfg: <b>{esc(app)}</b>\n<code>{esc(key)}</code> =\n<code>{esc(value)}</code>")
    rows = [[ui.b("Edit", f"cfe:{app}:{idx}", "rename", "primary"),
             ui.b("Delete", f"cfd:{app}:{idx}", "del", "danger")],
            [ui.b("Back", f"cf:{app}", "back")]]
    return text, rows


def scr_releases(ui: Ui, app: str, rels: list):
    lines = [f":rel: <b>{esc(app)}</b> releases - tap one to roll back"]
    rows = []
    for r in rels[:8]:
        cur = " (current)" if r.get("current") else ""
        lines.append(f"v{r['version']} - {esc(r['description'])[:60]} [{esc(r['status'])}]{cur}")
        if not r.get("current") and r["status"] == "succeeded":
            rows.append([ui.b(f"Roll back to v{r['version']}", f"rb:{app}:{r['version']}", "rel")])
    rows.append([ui.b("Back", f"app:{app}", "back")])
    return ui.t("\n".join(lines)), rows


def scr_addons(ui: Ui, app: str, addons: list):
    lines = [f":addon: <b>{esc(app)}</b> add-ons ({len(addons)})"]
    rows = []
    for i, a in enumerate(addons):
        lines.append(f"- <code>{esc(a['name'])}</code> ({esc(a['plan']['name'])})")
        rows.append([ui.b(f"Remove {a['plan']['name']}"[:40], f"adx:{app}:{i}", "del", "danger")])
    rows.insert(0, [ui.b("Add add-on", f"ada:{app}", "new", "success")])
    rows.append([ui.b("Back", f"app:{app}", "back")])
    return ui.t("\n".join(lines)), rows


def scr_domains(ui: Ui, app: str, domains: list):
    lines = [f":domain: <b>{esc(app)}</b> domains"]
    rows = [[ui.b("Add domain", f"dma:{app}", "new", "success")]]
    for i, d in enumerate(domains):
        kind = "default" if d.get("kind") == "heroku" else "custom"
        lines.append(f"- <code>{esc(d['hostname'])}</code> ({kind})")
        if d.get("kind") == "custom":
            rows.append([ui.b(f"Remove {d['hostname']}"[:40], f"dmx:{app}:{i}", "del", "danger")])
    rows.append([ui.b("Back", f"app:{app}", "back")])
    return ui.t("\n".join(lines)), rows


def scr_stack(ui: Ui, app: str, a: dict, bps: list):
    urls = [b["buildpack"]["url"] for b in bps]
    text = ui.t(f":stack: <b>{esc(app)}</b>\nCurrent stack: <b>{esc(a['stack']['name'])}</b>\n"
                f"Buildpacks: {esc(', '.join(urls) or 'auto-detected')}\n\n"
                "Changing the stack applies on the next deploy.")
    rows = [[ui.b("heroku-26", f"stk:{app}:heroku-26", None, "primary"),
             ui.b("heroku-24", f"stk:{app}:heroku-24")],
            [ui.b("Set buildpacks", f"bp:{app}", "cfg")],
            [ui.b("Back", f"app:{app}", "back")]]
    return text, rows


def scr_confirm(text: str, yes_cb: str, back_cb: str, yes_label: str = "Yes, do it"):
    return lambda ui: (ui.t(text), [[ui.b(yes_label, yes_cb, "check", "danger"), ui.b("Cancel", back_cb, "back")]])


def scr_prompt(text: str, extra_rows=None):
    def b(ui: Ui):
        rows = (extra_rows(ui) if extra_rows else []) + [[ui.b("Cancel", "cancel", "fail", "danger")]]
        return ui.t(text), rows
    return b


# =============================================================== wizard screens
def wz_summary(ui: Ui, f: dict):
    new = not f.get("app")
    vars_ = f.get("vars", {})
    lines = [":bolt: <b>Ready to deploy</b>\n"]
    lines.append(f"App: <b>{esc(f.get('app') or f.get('name') or 'random name')}</b>" + (" (new)" if new else ""))
    if new:
        lines.append(f"Region: {esc(f['region'])} | Stack: {esc(config.DEFAULT_STACK)}")
    lines.append(f"Repo: <code>{esc(f['repo'])}</code> @ <code>{esc(f['branch'])}</code>")
    if vars_:
        lines.append("Variables: " + ", ".join(f"<code>{esc(k)}</code>" for k in vars_))
    lines.append(f"Start dynos after build: <b>{'YES' if f.get('start', True) else 'NO'}</b>")
    rows = [[ui.b("Deploy now", "wz:go", "deploy", "success")],
            [ui.b("Start dynos: " + ("ON" if f.get("start", True) else "OFF"), "wz:toggle", "start")],
            [ui.b("Cancel", "cancel", "fail", "danger")]]
    return ui.t("\n".join(lines)), rows


def wz_vars_screen(ui: Ui, f: dict):
    vars_ = f.get("vars", {})
    lines = [":cfg: <b>Environment variables</b>",
             "Paste <code>KEY=value</code> lines (one or many messages) or send a <code>.env</code> file. "
             "Your messages are deleted after saving.\n"]
    if vars_:
        lines.append("Added: " + ", ".join(f"<code>{esc(k)}</code>" for k in vars_))
    else:
        lines.append("None added yet.")
    rows = [[ui.b("Done / Skip", "wz:varsdone", "check", "success")], [ui.b("Cancel", "cancel", "fail", "danger")]]
    return ui.t("\n".join(lines)), rows


# =============================================================== data-fetching openers
async def open_home(update, ctx, edit=True):
    await show(update, ctx, scr_home, edit=edit)


async def open_apps(update, ctx, page=0, edit=True):
    names = sorted(a["name"] for a in await hk.apps())
    await show(update, ctx, lambda ui: scr_apps(ui, names, page), edit=edit)


async def open_app(update, ctx, app, edit=True):
    a, dynos = await hk.app(app), await hk.dynos(app)
    await show(update, ctx, lambda ui: scr_app(ui, a, dynos), edit=edit)


async def open_dynos(update, ctx, app, edit=True):
    dynos, formation = await hk.dynos(app), await hk.formation(app)
    await show(update, ctx, lambda ui: scr_dynos(ui, app, dynos, formation), edit=edit)


async def open_config(update, ctx, app, edit=True):
    cfg = await hk.config(app)
    await show(update, ctx, lambda ui: scr_config(ui, app, cfg), edit=edit)


async def open_releases(update, ctx, app, edit=True):
    rels = await hk.releases(app, 10)
    await show(update, ctx, lambda ui: scr_releases(ui, app, rels), edit=edit)


async def open_addons(update, ctx, app, edit=True):
    ad = await hk.addons(app)
    await show(update, ctx, lambda ui: scr_addons(ui, app, ad), edit=edit)


async def open_domains(update, ctx, app, edit=True):
    dm = await hk.domains(app)
    await show(update, ctx, lambda ui: scr_domains(ui, app, dm), edit=edit)


async def open_stack(update, ctx, app, edit=True):
    a, bps = await hk.app(app), await hk.buildpacks(app)
    await show(update, ctx, lambda ui: scr_stack(ui, app, a, bps), edit=edit)


async def say(update, ctx, text: str, rows=None):
    await show(update, ctx, txt(text, rows))


def self_warn(app: str) -> str:
    return "\n:warn: This is the app the bot runs on. The bot will restart and be back in ~30 seconds." \
        if is_self(app) else ""


def block_self(app: str) -> str | None:
    if is_self(app):
        return ":warn: This is the app the bot itself runs on. Do this from the Heroku dashboard instead."
    return None


# =============================================================== flows (text input)
def set_flow(ctx, **kw):
    ctx.user_data["flow"] = kw


def get_flow(ctx) -> dict | None:
    return ctx.user_data.get("flow")


async def ask(update, ctx, text: str, edit=True, extra_rows=None, **flow):
    set_flow(ctx, **flow)
    await show(update, ctx, scr_prompt(text, extra_rows), edit=edit)


async def start_new_wizard(update, ctx, edit=True):
    await ask(update, ctx,
              ":new: <b>New app - step 1/5</b>\nSend the app name (lowercase letters, numbers, dashes, 3-30 chars).",
              edit=edit, extra_rows=lambda ui: [[ui.b("Random name", "wz:rand", "star", "primary")]],
              k="new", step="name", name=None, region=config.DEFAULT_REGION, repo=None, branch=None,
              vars={}, start=True, app=None)


async def wz_after_name(update, ctx, edit=False):
    f = get_flow(ctx)
    f["step"] = "region"
    await show(update, ctx, lambda ui: (ui.t(":new: <b>Step 2/5 - Region</b>\nWhere should the app run?"),
                                        [[ui.b("United States", "wz:region:us", "web", "primary"),
                                          ui.b("Europe", "wz:region:eu", "web", "primary")],
                                         [ui.b("Cancel", "cancel", "fail", "danger")]]), edit=edit)


async def wz_ask_repo(update, ctx, edit=False):
    f = get_flow(ctx)
    f["step"] = "repo"
    n = "3/5" if f["k"] == "new" else "1/2"
    await show(update, ctx, scr_prompt(f":link: <b>Step {n} - GitHub repository</b>\n"
                                       "Send <code>username/repo</code> or the full GitHub URL."), edit=edit)


async def wz_ask_branch(update, ctx):
    f = get_flow(ctx)
    f["step"] = "branch"
    n = "4/5" if f["k"] == "new" else "2/2"
    br = f["branch"]
    await show(update, ctx, scr_prompt(
        f":link: <b>Step {n} - Branch</b>\nSend a branch name, or use the default.",
        lambda ui: [[ui.b(f"Use default ({br})", "wz:branchdef", "check", "success")]]))


async def wz_after_branch(update, ctx):
    f = get_flow(ctx)
    if f["k"] == "new":
        f["step"] = "vars"
        await show(update, ctx, lambda ui: wz_vars_screen(ui, f))
    else:
        f["step"] = "confirm"
        await show(update, ctx, lambda ui: wz_summary(ui, f))


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    f = get_flow(ctx)
    msg = update.effective_message
    text = (msg.text or "").strip()
    if not f:
        await show(update, ctx, scr_home)
        return
    try:
        await handle_flow_text(update, ctx, f, text)
    except HerokuError as e:
        await say(update, ctx, f":fail: <b>Heroku error</b>\n<code>{esc(e)}</code>",
                  lambda ui: [[ui.b("Cancel", "cancel", "fail", "danger")]])


async def handle_flow_text(update, ctx, f, text: str):
    msg = update.effective_message
    k, step = f.get("k"), f.get("step")

    async def drop():  # remove the user's message (may contain secrets)
        try:
            await msg.delete()
        except Exception:
            pass

    if k in ("new", "dep") and step == "name":
        name = text.lower()
        if not APP_NAME_RE.match(name):
            await say(update, ctx, ":warn: Invalid name. Use lowercase letters, numbers and dashes (3-30), starting with a letter.")
            return
        f["name"] = name
        await wz_after_name(update, ctx)
    elif k in ("new", "dep") and step == "repo":
        repo = norm_repo(text)
        if repo.count("/") != 1:
            await say(update, ctx, ":warn: Send it like <code>username/repo</code>.")
            return
        f["repo"] = repo
        f["branch"] = await github_default_branch(repo, config.GITHUB_TOKEN)
        await wz_ask_branch(update, ctx)
    elif k in ("new", "dep") and step == "branch":
        f["branch"] = text.split()[0]
        await wz_after_branch(update, ctx)
    elif k == "new" and step == "vars":
        await drop()
        f["vars"].update(parse_vars(text))
        await show(update, ctx, lambda ui: wz_vars_screen(ui, f))
    elif k == "setvars":
        await drop()
        v = parse_vars(text)
        if not v:
            await say(update, ctx, ":warn: I found no <code>KEY=value</code> lines. Try again or cancel.",
                      lambda ui: [[ui.b("Cancel", "cancel", "fail", "danger")]])
            return
        await hk.set_config(f["app"], v)
        ctx.user_data.pop("flow", None)
        await say(update, ctx, f":ok: Saved {len(v)} variable(s) on <b>{esc(f['app'])}</b>: "
                                + ", ".join(f"<code>{esc(x)}</code>" for x in v) + self_warn(f["app"]),
                  lambda ui: [[ui.b("Config Vars", f"cf:{f['app']}", "cfg"), ui.b("App", f"app:{f['app']}", "apps")]])
    elif k == "editvar":
        await drop()
        await hk.set_config(f["app"], {f["key"]: text})
        ctx.user_data.pop("flow", None)
        await say(update, ctx, f":ok: <code>{esc(f['key'])}</code> updated." + self_warn(f["app"]),
                  lambda ui: [[ui.b("Config Vars", f"cf:{f['app']}", "cfg")]])
    elif k == "domain":
        host = text.lower().strip()
        d = await hk.add_domain(f["app"], host)
        ctx.user_data.pop("flow", None)
        await say(update, ctx, f":ok: Domain added. Point a DNS <b>CNAME</b> for <code>{esc(host)}</code> to:\n"
                                f"<code>{esc(d.get('cname') or '-')}</code>",
                  lambda ui: [[ui.b("Domains", f"dm:{f['app']}", "domain")]])
    elif k == "addon":
        a = await hk.create_addon(f["app"], text.strip())
        ctx.user_data.pop("flow", None)
        await say(update, ctx, f":ok: Add-on <code>{esc(a['name'])}</code> ({esc(a['plan']['name'])}) created.",
                  lambda ui: [[ui.b("Add-ons", f"ad:{f['app']}", "addon")]])
    elif k == "rename":
        new = text.lower()
        if not APP_NAME_RE.match(new):
            await say(update, ctx, ":warn: Invalid name. Try again.")
            return
        await hk.rename_app(f["app"], new)
        ctx.user_data.pop("flow", None)
        await say(update, ctx, f":ok: Renamed to <b>{esc(new)}</b>.", lambda ui: [[ui.b("Open app", f"app:{new}", "apps")]])
    elif k == "buildpack":
        urls = [u for u in re.split(r"[\s,]+", text) if u]
        await hk.set_buildpacks(f["app"], urls)
        ctx.user_data.pop("flow", None)
        await say(update, ctx, f":ok: Buildpacks set ({len(urls)}). Applies on next deploy.",
                  lambda ui: [[ui.b("Back", f"sk:{f['app']}", "back")]])
    elif k == "setkey":
        await drop()
        key = text.strip()
        if not re.fullmatch(r"[A-Za-z0-9._\-]{20,250}", key):
            await say(update, ctx, ":warn: That does not look like a Heroku API key. Try again or cancel.",
                      lambda ui: [[ui.b("Cancel", "cancel", "fail", "danger")]])
            return
        tmp = Heroku(key)
        try:
            acct = await tmp.account()
        finally:
            await tmp.close()
        u = update.effective_user
        await store.set_workspace(u.id, key, acct["email"], u.full_name, config.AUTO_RESTART_CRASHED)
        await store.set_user(u.id, active=u.id)
        _clients.pop(u.id, None)
        ctx.user_data.pop("flow", None)
        await bind(u)
        await glog(ctx.bot, f"🔗 <b>Heroku linked</b> by {who_html(u)}\nAccount: <code>{esc(acct['email'])}</code>")
        await say(update, ctx, ":ok: <b>Heroku account linked!</b> Your key is stored encrypted.")
        await show(update, ctx, scr_home)
    elif k == "addadmin":
        res = await do_add_admin(ctx, update.effective_user, text)
        ctx.user_data.pop("flow", None)
        await say(update, ctx, res, lambda ui: [[ui.b("Admins", "adm", "ghost")]])
    else:
        await say(update, ctx, ":info: Please use the buttons, or /cancel.")


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """A .env file sent while adding variables."""
    f = get_flow(ctx)
    if not f or not ((f.get("k") == "new" and f.get("step") == "vars") or f.get("k") == "setvars"):
        return
    doc = update.effective_message.document
    if doc.file_size and doc.file_size > 200_000:
        await say(update, ctx, ":warn: File too large.")
        return
    data = bytes(await (await doc.get_file()).download_as_bytearray()).decode("utf-8", "replace")
    vars_ = parse_vars(data)
    try:
        await update.effective_message.delete()
    except Exception:
        pass
    if f["k"] == "new":
        f["vars"].update(vars_)
        await show(update, ctx, lambda ui: wz_vars_screen(ui, f))
    else:
        if not vars_:
            await say(update, ctx, ":warn: No <code>KEY=value</code> lines found in that file.")
            return
        await hk.set_config(f["app"], vars_)
        ctx.user_data.pop("flow", None)
        await say(update, ctx, f":ok: Imported {len(vars_)} variable(s) into <b>{esc(f['app'])}</b>.",
                  lambda ui: [[ui.b("Config Vars", f"cf:{f['app']}", "cfg")]])


# =============================================================== deploy engine
async def run_deploy(ctx, chat_id: int, f: dict):
    """Create app (if new), set vars, build from GitHub, wait, scale up. Reports live progress."""
    done: list[str] = []          # finished steps (already HTML-safe)
    msg = await post(ctx, chat_id, txt(":bolt: <b>Deploying...</b>"))
    app = f.get("app")
    await glog(ctx.bot, f"🔥 <b>Deploy started</b> by {_who.get()}\nRepo: <code>{esc(f['repo'])}</code>")

    async def working(line: str):
        body = "\n".join(f":ok: {d}" for d in done) + (f"\n:time: {line}" if line else "")
        await update_msg(ctx, msg, txt(f":bolt: <b>Deploying</b>\n\n{body}"))

    try:
        if not app:
            await working("Creating app...")
            created = await hk.create_app(f.get("name"), f["region"], config.DEFAULT_STACK)
            app = created["name"]
            done.append(f"Created app <b>{esc(app)}</b>")
        if f.get("vars"):
            await working("Saving variables...")
            await hk.set_config(app, f["vars"])
            done.append(f"Saved {len(f['vars'])} variable(s)")
        await working("Fetching code from GitHub...")
        url = await github_tarball(f["repo"], f["branch"], config.GITHUB_TOKEN)
        done.append(f"Code ready: {esc(f['repo'])}@{esc(f['branch'])}")
        await working("Building on Heroku (usually 1-3 minutes)...")
        b = await hk.create_build(app, url, f["branch"])
        started, status = time.time(), "pending"
        while time.time() - started < 20 * 60:
            await asyncio.sleep(6)
            b = await hk.build(app, b["id"])
            status = b["status"]
            if status != "pending":
                break
        if status != "succeeded":
            tail = ""
            try:
                tail = "\n".join((await hk.build_result(app, b["id"])).strip().splitlines()[-25:])
            except HerokuError:
                pass
            raise HerokuError(f"Build {status}.\n{tail}".strip())
        done.append("Build succeeded")
        await glog(ctx.bot, f"✅ <b>Deployed</b> <code>{esc(app)}</code> for {_who.get()}")
        if f.get("start", True):
            await working("Starting dynos...")
            formation = []
            for _ in range(3):
                formation = await hk.formation(app)
                if formation:
                    break
                await asyncio.sleep(3)
            ups = [{"type": x["type"], "quantity": 1} for x in formation if x["quantity"] == 0]
            if ups:
                await hk.scale(app, ups)
            done.append("Dynos running: " + (", ".join(u["type"] for u in ups) or "already on"))
        body = "\n".join(f":ok: {d}" for d in done)
        await update_msg(ctx, msg, lambda ui: (
            ui.t(f":ok: <b>{esc(app)} is live!</b>\n\n{body}"),
            [[ui.b("Open app", f"app:{app}", "apps", "primary"), ui.b("Logs", f"lg:{app}", "logs")],
             [ui.b("Home", "home", "back")]]))
    except HerokuError as e:
        body = "\n".join(f":ok: {d}" for d in done)
        await update_msg(ctx, msg, lambda ui: (
            ui.t(f":fail: <b>Deploy failed</b>\n\n{body}\n\n<pre>{esc(str(e))[:1500]}</pre>"),
            ([[ui.b("Open app", f"app:{app}", "apps")]] if app else []) + [[ui.b("Home", "home", "back")]]))
    except Exception as e:  # never let a background task die silently
        log.exception("deploy crashed")
        await post(ctx, chat_id, txt(f":fail: Unexpected error: <code>{esc(e)}</code>"))


# =============================================================== commands
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("flow", None)
    await show(update, ctx, scr_home)


async def cmd_help(update, ctx):
    await show(update, ctx, scr_help)


async def cmd_apps(update, ctx):
    if not _ws.get():
        return await show(update, ctx, scr_onboard)
    try:
        await open_apps(update, ctx, 0, edit=False)
    except HerokuError as e:
        await say(update, ctx, f":fail: <code>{esc(e)}</code>")


async def cmd_new(update, ctx):
    if not _ws.get():
        return await show(update, ctx, scr_onboard)
    await start_new_wizard(update, ctx, edit=False)


async def cmd_cancel(update, ctx):
    ctx.user_data.pop("flow", None)
    await say(update, ctx, ":ok: Cancelled.", lambda ui: [[ui.b("Home", "home", "back")]])


async def cmd_logs(update, ctx):
    if not ctx.args:
        await say(update, ctx, "Usage: <code>/logs app-name [lines]</code>")
        return
    n = int(ctx.args[1]) if len(ctx.args) > 1 and ctx.args[1].isdigit() else config.DEFAULT_LOG_LINES
    try:
        await send_logs(update, ctx, ctx.args[0], min(n, 1500))
    except HerokuError as e:
        await say(update, ctx, f":fail: <code>{esc(e)}</code>")


async def cmd_id(update, ctx):
    await update.effective_message.reply_text(f"Your Telegram ID: {update.effective_user.id}")


async def do_add_admin(ctx, u, raw: str) -> str:
    ws = _ws.get()
    if not ws or ws["_id"] != u.id:
        return ":warn: Only the person who linked this Heroku account can add admins."
    raw = raw.strip().split()[0] if raw.strip() else ""
    if not raw:
        return ":warn: Send a Telegram user ID or @username."
    if raw.lstrip("@").isdigit() and not raw.startswith("@"):
        target = int(raw)
    else:
        d = await store.find_username(raw)
        if not d:
            return ":warn: I do not know that username yet. Ask them to open this bot once, or use their numeric ID."
        target = d["_id"]
    if target == u.id:
        return ":warn: You are already the owner."
    if target in ws.get("admins", []):
        return ":info: That user is already an admin."
    if len(ws.get("admins", [])) >= config.MAX_ADMINS:
        return f":warn: Admin limit reached ({config.MAX_ADMINS})."
    await store.add_admin(u.id, target)
    ws.setdefault("admins", []).append(target)
    await glog(ctx.bot, f"➕ <b>Admin added</b>\nOwner: {who_html(u)}\nNew admin ID: <code>{target}</code>")
    try:
        await ctx.bot.send_message(target, f"You were added as an admin of {html.escape(u.full_name)}'s Heroku "
                                           "account. Send /start to open the control panel.")
    except Exception:
        pass
    return f":ok: Added <code>{target}</code> as admin."


async def cmd_addadmin(update, ctx):
    if not ctx.args:
        return await say(update, ctx, "Usage: <code>/addadmin 123456789</code> or <code>/addadmin @username</code>")
    await say(update, ctx, await do_add_admin(ctx, update.effective_user, ctx.args[0]))


async def cmd_rmadmin(update, ctx):
    ws, u = _ws.get(), update.effective_user
    if not ws or ws["_id"] != u.id:
        return await say(update, ctx, ":warn: Only the account owner can remove admins.")
    if not ctx.args or not ctx.args[0].isdigit():
        return await say(update, ctx, "Usage: <code>/rmadmin 123456789</code>")
    await store.remove_admin(u.id, int(ctx.args[0]))
    await glog(ctx.bot, f"➖ <b>Admin removed</b>\nOwner: {who_html(u)}\nAdmin ID: <code>{ctx.args[0]}</code>")
    await say(update, ctx, ":ok: Removed.")


async def cmd_admins(update, ctx):
    await open_admins(update, ctx, edit=False)


async def open_admins(update, ctx, edit=True):
    ws = _ws.get()
    if not ws:
        return await show(update, ctx, scr_onboard, edit=edit)
    infos = await store.get_users(ws.get("admins", []))
    mine = ws["_id"] == _uid.get()
    await show(update, ctx, lambda ui: scr_admins(ui, ws, mine, infos), edit=edit)


async def open_owner(update, ctx, edit=True):
    if not is_bot_owner():
        return
    st = await store.stats()
    await show(update, ctx, lambda ui: scr_owner(ui, st), edit=edit)


async def cmd_owner(update, ctx):
    await open_owner(update, ctx, edit=False)


async def cmd_ban(update, ctx, ban: bool = True):
    if not is_bot_owner():
        return
    if not ctx.args or not ctx.args[0].isdigit():
        return await say(update, ctx, f"Usage: <code>/{'ban' if ban else 'unban'} 123456789</code>")
    uid = int(ctx.args[0])
    if uid in config.OWNER_IDS:
        return await say(update, ctx, ":warn: You cannot ban an owner.")
    await store.set_user(uid, banned=ban)
    await glog(ctx.bot, f"{'🚫 <b>Banned</b>' if ban else '✅ <b>Unbanned</b>'} user <code>{uid}</code>")
    await say(update, ctx, f":ok: User <code>{uid}</code> {'banned' if ban else 'unbanned'}.")


async def cmd_unban(update, ctx):
    await cmd_ban(update, ctx, ban=False)


async def cmd_broadcast(update, ctx):
    if not is_bot_owner():
        return
    msg = update.effective_message
    text = (msg.text or "").partition(" ")[2].strip()
    if not text:
        return await say(update, ctx, "Usage: <code>/broadcast your message</code>")
    sent = failed = 0
    for uid in await store.all_user_ids():
        try:
            await ctx.bot.send_message(uid, text)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    await glog(ctx.bot, f"📢 <b>Broadcast</b> sent={sent} failed={failed}")
    await say(update, ctx, f":ok: Broadcast done. Sent: {sent}, failed: {failed}.")


async def cmd_setlogger(update, ctx):
    """Owner sends /setlogger inside the log group."""
    u, chat = update.effective_user, update.effective_chat
    if u.id not in config.OWNER_IDS:
        return
    if chat.type == "private":
        return await update.effective_message.reply_text(
            "Add me to your log group as admin, then send /setlogger inside that group.")
    await store.set_logger_chat(chat.id)
    await update.effective_message.reply_text(f"Logger group set. Chat ID: {chat.id}")
    await glog(ctx.bot, "✅ <b>Logger group connected.</b> New users, linked accounts, admins and deploys will appear here.")


async def send_logs(update, ctx, app: str, lines: int):
    text = (await hk.logs(app, lines)).strip() or "(no logs)"
    chat = update.effective_chat
    if len(text) > 3500:
        f = io.BytesIO(text.encode())
        f.name = f"{app}-logs.txt"
        await ctx.bot.send_document(chat.id, f, caption=f"Logs: {app} (last {lines} lines)")
    else:
        await ctx.bot.send_message(chat.id, f"<b>{esc(app)}</b> logs\n<pre>{esc(text)}</pre>", parse_mode=ParseMode.HTML)


# =============================================================== buttons
async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    p = q.data.split(":")
    try:
        await route(update, ctx, p[0], p[1:])
    except HerokuError as e:
        await show(update, ctx, txt(f":fail: <b>Heroku error</b>\n<code>{esc(e)}</code>",
                                    lambda ui: [[ui.b("Home", "home", "back")]]))
    except BadRequest as e:
        log.warning("BadRequest in button handler: %s", e)


async def route(update, ctx, v: str, a: list[str]):
    app = a[0] if a else ""
    chat_id = update.effective_chat.id

    if v == "noop":
        return
    if v not in ("home", "help", "cancel", "link", "own", "usr") and not _ws.get():
        return await show(update, ctx, scr_onboard, edit=True)
    if v == "home":
        ctx.user_data.pop("flow", None)
        return await open_home(update, ctx)
    if v == "help":
        return await show(update, ctx, scr_help, edit=True)
    if v == "cancel":
        ctx.user_data.pop("flow", None)
        return await show(update, ctx, scr_home, edit=True)
    if v == "apps":
        return await open_apps(update, ctx, int(a[0]) if a else 0)
    if v == "app":
        ctx.user_data.pop("flow", None)
        return await open_app(update, ctx, app)
    if v == "acct":
        ac = await hk.account()
        return await say(update, ctx,
                         f":acct: <b>{esc(ac.get('name') or '-')}</b>\n{esc(ac['email'])}\n"
                         f"2FA: {ac.get('two_factor_authentication')} | Verified: {ac.get('verified')}\n"
                         f"Created: {ftime(ac.get('created_at'))}", lambda ui: [back_row(ui)])
    if v == "mon":
        ws = _ws.get()
        if a and a[0] in ("0", "1"):
            await store.set_monitor(ws["_id"], a[0] == "1")
            ws["monitor"] = a[0] == "1"
        on = ws.get("monitor", True)
        return await show(update, ctx, lambda ui: (
            ui.t(f":mon: <b>Auto-restart crashed dynos</b>: <b>{'ON' if on else 'OFF'}</b>\n"
                 f"Checked every {config.MONITOR_INTERVAL} min for all apps in this Heroku account."),
            [[ui.b("Turn " + ("OFF" if on else "ON"), f"mon:{0 if on else 1}", "mon", "danger" if on else "success")],
             back_row(ui)]), edit=True)

    # ---- account linking / admins / workspaces ----
    if v == "link":
        ws = _ws.get()
        if ws and ws["_id"] != _uid.get():
            return await say(update, ctx, ":warn: You are an admin of someone else's account. Switch to your own first.")
        return await ask(update, ctx, ":key: <b>Send your Heroku API key now.</b>\nI will delete your message right after "
                                      "reading it and store the key encrypted.", k="setkey")
    if v == "unlink":
        return await show(update, ctx, scr_confirm(
            ":del: Unlink your Heroku account? Your stored key and all your admins are removed. "
            "Your apps on Heroku are NOT touched.", "unlinkc", "home", "Yes, unlink"), edit=True)
    if v == "unlinkc":
        uid = _uid.get()
        await store.delete_workspace(uid)
        _clients.pop(uid, None)
        await glog(ctx.bot, f"🔌 <b>Heroku unlinked</b> by {_who.get()}")
        _ws.set(None)
        _cur_hk.set(None)
        return await show(update, ctx, scr_home, edit=True)
    if v == "adm":
        return await open_admins(update, ctx)
    if v == "admadd":
        ws = _ws.get()
        if ws["_id"] != _uid.get():
            return await say(update, ctx, ":warn: Only the account owner can add admins.")
        return await ask(update, ctx, ":ghost: Send the new admin's <b>Telegram ID</b> or <b>@username</b>.\n"
                                      "They get full control of your Heroku through this bot.", k="addadmin")
    if v == "admx":
        ws = _ws.get()
        if ws["_id"] != _uid.get():
            return
        await store.remove_admin(ws["_id"], int(a[0]))
        ws["admins"] = [i for i in ws.get("admins", []) if i != int(a[0])]
        await glog(ctx.bot, f"➖ <b>Admin removed</b> by {_who.get()}: <code>{a[0]}</code>")
        return await open_admins(update, ctx)
    if v == "ws":
        wss = await store.workspaces_for(_uid.get())
        cur = _ws.get()["_id"]
        return await show(update, ctx, lambda ui: scr_workspaces(ui, wss, cur), edit=True)
    if v == "wss":
        await store.set_user(_uid.get(), active=int(a[0]))
        await bind(update.effective_user)
        return await show(update, ctx, scr_home, edit=True)
    if v == "own":
        return await open_owner(update, ctx)
    if v == "usr":
        if not is_bot_owner():
            return
        page, size = int(a[0]), 15
        users = await store.users_page(page, size)
        total = (await store.stats())["users"]
        wsids = await store.workspace_owner_ids()
        return await show(update, ctx, lambda ui: scr_users(ui, users, wsids, page, total, size), edit=True)

    # ---- new app wizard ----
    if v == "new":
        return await start_new_wizard(update, ctx)
    if v == "wz":
        return await wizard_button(update, ctx, a)

    # ---- per-app actions ----
    if v == "rs":
        if a and is_self(app):
            await say(update, ctx, ":restart: Restarting myself... back in ~30 seconds.")
        await hk.restart_all(app)
        return await say(update, ctx, f":restart: <b>{esc(app)}</b> restarted.",
                         lambda ui: [[ui.b("Back", f"app:{app}", "back")]])
    if v == "rd":
        r = await hk.redeploy(app)
        return await say(update, ctx, f":deploy: <b>{esc(app)}</b> redeployed (v{r['version']})." + self_warn(app),
                         lambda ui: [[ui.b("Back", f"app:{app}", "back")]])
    if v == "lg":
        return await send_logs(update, ctx, app, config.DEFAULT_LOG_LINES)
    if v == "dy":
        return await open_dynos(update, ctx, app)
    if v == "sc":
        typ, qty = a[1], int(a[2])
        if qty == 0 and is_self(app):
            return await say(update, ctx, block_self(app), lambda ui: [[ui.b("Back", f"dy:{app}", "back")]])
        await hk.scale(app, [{"type": typ, "quantity": qty}])
        return await open_dynos(update, ctx, app)
    if v == "so":
        if block_self(app):
            return await say(update, ctx, block_self(app), lambda ui: [[ui.b("Back", f"app:{app}", "back")]])
        return await show(update, ctx, scr_confirm(f":stop: Stop <b>all dynos</b> of <b>{esc(app)}</b>?",
                                                   f"soc:{app}", f"app:{app}", "Yes, stop"), edit=True)
    if v == "soc":
        types = [f["type"] for f in await hk.formation(app)]
        if types:
            await hk.scale(app, [{"type": t, "quantity": 0} for t in types])
        return await say(update, ctx, f":stop: <b>{esc(app)}</b> stopped.", lambda ui: [[ui.b("Back", f"app:{app}", "back")]])
    if v == "sa":
        fm = await hk.formation(app)
        await hk.scale(app, [{"type": x["type"], "quantity": max(1, x["quantity"])} for x in fm])
        return await say(update, ctx, f":start: <b>{esc(app)}</b> started.", lambda ui: [[ui.b("Back", f"app:{app}", "back")]])
    if v == "mt":
        on = a[1] == "1"
        if on and block_self(app):
            return await say(update, ctx, block_self(app), lambda ui: [[ui.b("Back", f"app:{app}", "back")]])
        await hk.set_maintenance(app, on)
        return await open_app(update, ctx, app)

    # ---- config vars ----
    if v == "cf":
        return await open_config(update, ctx, app)
    if v == "cfa":
        return await ask(update, ctx,
                         f":cfg: <b>Add variables to {esc(app)}</b>\nPaste <code>KEY=value</code> lines (many allowed) "
                         "or send a <code>.env</code> file. Your message is deleted after saving.",
                         k="setvars", app=app)
    if v in ("ck", "cfe", "cfd"):
        cfg = await hk.config(app)
        keys = sorted(cfg)
        idx = int(a[1])
        if idx >= len(keys):
            return await open_config(update, ctx, app)
        key = keys[idx]
        if v == "ck":
            return await show(update, ctx, lambda ui: scr_var(ui, app, idx, key, cfg[key]), edit=True)
        if v == "cfe":
            return await ask(update, ctx, f":cfg: Send the new value for <code>{esc(key)}</code>.",
                             k="editvar", app=app, key=key)
        return await show(update, ctx, scr_confirm(f":del: Delete <code>{esc(key)}</code> from <b>{esc(app)}</b>?",
                                                   f"cfdc:{app}:{idx}", f"cf:{app}", "Yes, delete"), edit=True)
    if v == "cfdc":
        keys = sorted(await hk.config(app))
        await hk.set_config(app, {keys[int(a[1])]: None})
        return await open_config(update, ctx, app)

    # ---- releases ----
    if v == "rl":
        return await open_releases(update, ctx, app)
    if v == "rb":
        return await show(update, ctx, scr_confirm(f":rel: Roll back <b>{esc(app)}</b> to v{esc(a[1])}?",
                                                   f"rbc:{app}:{a[1]}", f"rl:{app}", "Yes, roll back"), edit=True)
    if v == "rbc":
        rel = await hk.release(app, a[1])
        new = await hk.rollback(app, rel["id"])
        return await say(update, ctx, f":ok: Rolled back. New release v{new['version']}." + self_warn(app),
                         lambda ui: [[ui.b("Back", f"app:{app}", "back")]])

    # ---- add-ons ----
    if v == "ad":
        return await open_addons(update, ctx, app)
    if v == "ada":
        return await ask(update, ctx, f":addon: Send the add-on plan, e.g. <code>heroku-postgresql:essential-0</code> "
                                      f"or <code>heroku-redis:mini</code>.", k="addon", app=app)
    if v == "adx":
        ad = await hk.addons(app)
        x = ad[int(a[1])]
        return await show(update, ctx, scr_confirm(f":del: Remove add-on <code>{esc(x['name'])}</code>? Its data is lost.",
                                                   f"adxc:{app}:{a[1]}", f"ad:{app}", "Yes, remove"), edit=True)
    if v == "adxc":
        x = (await hk.addons(app))[int(a[1])]
        await hk.delete_addon(app, x["id"])
        return await open_addons(update, ctx, app)

    # ---- domains ----
    if v == "dm":
        return await open_domains(update, ctx, app)
    if v == "dma":
        return await ask(update, ctx, ":domain: Send the domain name, e.g. <code>www.example.com</code>", k="domain", app=app)
    if v == "dmx":
        d = (await hk.domains(app))[int(a[1])]
        await hk.remove_domain(app, d["id"])
        return await open_domains(update, ctx, app)

    # ---- stack / buildpacks ----
    if v == "sk":
        return await open_stack(update, ctx, app)
    if v == "stk":
        await hk.set_stack(app, a[1])
        return await open_stack(update, ctx, app)
    if v == "bp":
        return await ask(update, ctx, ":cfg: Send buildpack URLs (space or comma separated), e.g. <code>heroku/python</code>",
                         k="buildpack", app=app)

    # ---- rename / delete ----
    if v == "rn":
        if block_self(app):
            return await say(update, ctx, block_self(app), lambda ui: [[ui.b("Back", f"app:{app}", "back")]])
        return await ask(update, ctx, f":rename: Send the new name for <b>{esc(app)}</b>.", k="rename", app=app)
    if v == "del":
        if block_self(app):
            return await say(update, ctx, block_self(app), lambda ui: [[ui.b("Back", f"app:{app}", "back")]])
        return await show(update, ctx, scr_confirm(
            f":alert: <b>Delete {esc(app)} permanently?</b>\nAll its data and add-ons are lost. This cannot be undone.",
            f"delc:{app}", f"app:{app}", "Yes, delete forever"), edit=True)
    if v == "delc":
        if block_self(app):
            return
        await hk.delete_app(app)
        await glog(ctx.bot, f"💀 <b>App deleted</b> <code>{esc(app)}</code> by {_who.get()}")
        return await say(update, ctx, f":ok: <b>{esc(app)}</b> deleted.", lambda ui: [[ui.b("My Apps", "apps:0", "apps")]])

    # ---- deploy existing app from GitHub ----
    if v == "gh":
        return await ask(update, ctx,
                         f":link: <b>Deploy to {esc(app)}</b>\nSend the GitHub repo: <code>username/repo</code> or URL.",
                         k="dep", step="repo", app=app, name=None, region="us", repo=None, branch=None, vars={}, start=False)


async def wizard_button(update, ctx, a: list[str]):
    f = get_flow(ctx)
    if not f:
        return await show(update, ctx, scr_home, edit=True)
    act = a[0]
    if act == "rand":
        f["name"] = None
        return await wz_after_name(update, ctx, edit=True)
    if act == "region":
        f["region"] = a[1]
        return await wz_ask_repo(update, ctx, edit=True)
    if act == "branchdef":
        return await wz_after_branch_cb(update, ctx, f)
    if act == "varsdone":
        f["step"] = "confirm"
        return await show(update, ctx, lambda ui: wz_summary(ui, f), edit=True)
    if act == "toggle":
        f["start"] = not f.get("start", True)
        return await show(update, ctx, lambda ui: wz_summary(ui, f), edit=True)
    if act == "go":
        ctx.user_data.pop("flow", None)
        await show(update, ctx, txt(":bolt: Starting deployment..."), edit=True)
        ctx.application.create_task(run_deploy(ctx, update.effective_chat.id, f))


async def wz_after_branch_cb(update, ctx, f):
    if f["k"] == "new":
        f["step"] = "vars"
        await show(update, ctx, lambda ui: wz_vars_screen(ui, f), edit=True)
    else:
        f["step"] = "confirm"
        await show(update, ctx, lambda ui: wz_summary(ui, f), edit=True)


# =============================================================== 24/7 monitor
async def monitor_job(ctx: ContextTypes.DEFAULT_TYPE):
    """Restart crashed dynos for every linked Heroku account that has auto-restart ON."""
    last = ctx.application.bot_data.setdefault("last_restart", {})
    try:
        workspaces = await store.all_workspaces(monitor_only=True)
    except Exception as e:
        log.warning("Monitor: DB error: %s", e)
        return
    for ws in workspaces:
        try:
            cli = client_for(ws)
        except HerokuError:
            continue
        token = _cur_hk.set(cli)
        try:
            for app in [x["name"] for x in await hk.apps()]:
                for d in [x for x in await hk.dynos(app) if x["state"] == "crashed"]:
                    key = f"{ws['_id']}/{app}/{d['name']}"
                    if time.time() - last.get(key, 0) < 15 * 60:  # avoid restart loops
                        continue
                    await hk.restart_dyno(app, d["name"])
                    last[key] = time.time()
                    for uid in [ws["_id"]] + list(ws.get("admins", [])):
                        user = await store.get_user(uid)
                        ctx.application.bot_data.setdefault("prem", {})[uid] = bool((user or {}).get("premium"))
                        try:
                            await post(ctx, uid, txt(
                                f":alert: <b>{esc(app)}</b> dyno <code>{esc(d['name'])}</code> crashed. "
                                f"I restarted it automatically.",
                                lambda ui, app=app, ws_id=ws["_id"]: [[ui.b("Open app", f"app:{app}", "apps")]]))
                        except Exception as e:
                            log.warning("Monitor notify failed for %s: %s", uid, e)
        except HerokuError as e:
            log.warning("Monitor workspace %s: %s", ws["_id"], e)
        finally:
            _cur_hk.reset(token)


# =============================================================== startup
async def post_init(application: Application):
    me = await application.bot.get_me()
    log.info("Connected to Telegram as @%s (id=%s)", me.username, me.id)
    await store.init()
    log.info("Connected to MongoDB")
    if config.HEROKU_API_KEY:  # backwards compatible: auto-link the first owner's account
        owner = config.OWNER_IDS[0]
        if not await store.get_workspace(owner):
            tmp = Heroku(config.HEROKU_API_KEY)
            try:
                acc = await tmp.account()
                await store.set_user(owner, name="Owner", username="", active=owner)
                await store.set_workspace(owner, config.HEROKU_API_KEY, acc["email"], "Owner", config.AUTO_RESTART_CRASHED)
                log.info("Owner Heroku account linked from HEROKU_API_KEY: %s", acc["email"])
            except HerokuError as e:
                log.error("HEROKU_API_KEY problem: %s", e)
            finally:
                await tmp.close()
    await application.bot.set_my_commands([
        BotCommand("start", "Main menu"), BotCommand("apps", "My apps"), BotCommand("new", "Create & deploy a new app"),
        BotCommand("logs", "Logs: /logs app [lines]"), BotCommand("addadmin", "Add an admin: /addadmin id"),
        BotCommand("admins", "List admins"), BotCommand("cancel", "Cancel current action"),
        BotCommand("id", "Show my Telegram ID")])
    if config.STARTUP_NOTIFY:
        await glog(application.bot, "🟢 <b>Bot started.</b>")
        for uid in config.OWNER_IDS:
            try:
                await application.bot.send_message(uid, "Bot is online. Send /start")
            except Exception as e:
                log.warning("Startup message failed (%s). Send /start to the bot first.", e)


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    if isinstance(ctx.error, Conflict):
        log.error("CONFLICT: this BOT_TOKEN is running somewhere else too (another app, PC or VPS). Stop the other one.")
        return
    log.error("Unhandled error", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(f"Error: {ctx.error}")
        except Exception:
            pass


def main():
    app = Application.builder().token(config.BOT_TOKEN).post_init(post_init).build()
    PRIVATE = filters.ChatType.PRIVATE

    app.add_handler(CommandHandler("id", cmd_id))                                  # everyone, anywhere
    app.add_handler(CommandHandler("setlogger", cmd_setlogger))                    # owner, inside the log group
    cmds = {"start": cmd_start, "menu": cmd_start, "help": cmd_help, "apps": cmd_apps, "new": cmd_new,
            "cancel": cmd_cancel, "logs": cmd_logs, "addadmin": cmd_addadmin, "rmadmin": cmd_rmadmin,
            "admins": cmd_admins, "stats": cmd_owner, "users": cmd_owner, "ban": cmd_ban, "unban": cmd_unban,
            "broadcast": cmd_broadcast}
    for name, fn in cmds.items():
        app.add_handler(CommandHandler(name, authed(fn), filters=PRIVATE))
    app.add_handler(MessageHandler(filters.Document.ALL & PRIVATE, authed(on_document)))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & PRIVATE, authed(on_text)))
    app.add_handler(CallbackQueryHandler(authed(on_button)))
    app.add_error_handler(on_error)

    app.job_queue.run_repeating(monitor_job, interval=config.MONITOR_INTERVAL * 60, first=60)

    log.info("Starting bot... (Python %s)", sys.version.split()[0])
    asyncio.set_event_loop(asyncio.new_event_loop())  # Python 3.14+ has no default loop
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
