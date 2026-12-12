"""Heroku Manager Telegram Bot.

Control your whole Heroku account from Telegram: create/deploy apps from GitHub, set config vars,
restart, scale, logs, add-ons, domains, rollback, auto-restart of crashed dynos. 24/7.
"""
import asyncio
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
from heroku_api import (Heroku, HerokuError, github_default_branch, github_tarball, norm_repo)
from ui import Ui

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("heroku-bot")

hk = Heroku(config.HEROKU_API_KEY)
OWNER = filters.User(user_id=config.OWNER_IDS)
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
def _premium(ctx) -> bool:
    mode = config.PREMIUM_MODE
    if mode == "on":
        return True
    if mode == "off":
        return False
    return bool(ctx.application.bot_data.get("premium"))


def _attempts(ctx):
    bd = ctx.application.bot_data
    emoji = _premium(ctx) and not bd.get("emoji_broken")
    styled = not bd.get("style_broken")
    seq = [(emoji, styled), (False, styled), (False, False)]
    out = []
    for s in seq:
        if s not in out:
            out.append(s)
    return out


async def emit(ctx, builder, sender):
    """builder(ui) -> (text, rows). sender(text, markup) sends/edits. Retries without fancy features."""
    last = None
    for emoji, styled in _attempts(ctx):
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

    return await emit(ctx, builder, sender)


async def post(ctx, chat_id: int, builder):
    async def sender(text, markup):
        return await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, reply_markup=markup,
                                          link_preview_options=NO_PREVIEW)
    return await emit(ctx, builder, sender)


async def update_msg(ctx, msg, builder):
    async def sender(text, markup):
        return await ctx.bot.edit_message_text(text, chat_id=msg.chat_id, message_id=msg.message_id,
                                               parse_mode=ParseMode.HTML, reply_markup=markup,
                                               link_preview_options=NO_PREVIEW)
    return await emit(ctx, builder, sender)


def txt(text: str, rows=None):
    """Builder for a plain text screen."""
    return lambda ui: (ui.t(text), rows(ui) if callable(rows) else rows)


def back_row(ui, to: str = "home", label: str = "Back"):
    return [ui.b(label, to, "back")]


# =============================================================== screens
def scr_home(ui: Ui):
    text = ui.t(
        ":star: <b>Heroku Control Center</b>\n\n"
        "Manage your whole Heroku account from here. Create apps, deploy from GitHub, "
        "edit variables, restart, scale and more. No need to open Heroku.")
    rows = [
        [ui.b("My Apps", "apps:0", "apps", "primary"), ui.b("New App", "new", "new", "success")],
        [ui.b("Account", "acct", "acct"), ui.b("Auto-Restart", "mon", "mon")],
        [ui.b("Help", "help", "info")],
    ]
    return text, rows


def scr_help(ui: Ui):
    text = ui.t(
        ":info: <b>Help</b>\n\n"
        ":new: <b>New App</b> - step-by-step wizard: name, region, GitHub repo, variables, deploy.\n"
        ":apps: <b>My Apps</b> - open any app and control everything with buttons.\n"
        ":cfg: <b>Config Vars</b> - paste <code>KEY=value</code> lines (or send a .env file) and they are saved.\n"
        ":mon: <b>Auto-Restart</b> - crashed dynos are restarted automatically.\n\n"
        "<b>Commands</b>\n"
        "/start or /menu - main menu\n/apps - your apps\n/new - new app wizard\n"
        "/logs &lt;app&gt; [lines] - logs\n/cancel - cancel current action\n/id - your Telegram ID")
    return text, [back_row(ui)]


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
    try:
        await open_apps(update, ctx, 0, edit=False)
    except HerokuError as e:
        await say(update, ctx, f":fail: <code>{esc(e)}</code>")


async def cmd_new(update, ctx):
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


async def not_owner(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    uid = u.id if u else "?"
    log.warning("Non-owner message from user_id=%s (OWNER_ID=%s)", uid, config.OWNER_IDS)
    if update.effective_message:
        await update.effective_message.reply_text(
            f"This is a private bot.\nYour Telegram ID: {uid}\n\n"
            f"If this is your bot, set OWNER_ID={uid} in the Heroku Config Vars.")


async def track(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Remember whether the owner has Telegram Premium (needed for custom emojis) + log messages."""
    u = update.effective_user
    if u and u.id in config.OWNER_IDS:
        ctx.application.bot_data["premium"] = bool(getattr(u, "is_premium", False))
    m = update.effective_message
    if u and m and m.text:
        log.info("Message from %s (id=%s): %s", u.username or u.first_name, u.id, m.text[:40])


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
    if q.from_user.id not in config.OWNER_IDS:
        await q.answer("Not allowed", show_alert=True)
        return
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
        if a and a[0] in ("0", "1"):
            ctx.application.bot_data["monitor"] = a[0] == "1"
        on = ctx.application.bot_data.get("monitor", config.AUTO_RESTART_CRASHED)
        return await show(update, ctx, lambda ui: (
            ui.t(f":mon: <b>Auto-restart crashed dynos</b>: <b>{'ON' if on else 'OFF'}</b>\n"
                 f"Checked every {config.MONITOR_INTERVAL} min. Apps: {esc(', '.join(config.WATCH_APPS) or 'all')}"),
            [[ui.b("Turn " + ("OFF" if on else "ON"), f"mon:{0 if on else 1}", "mon", "danger" if on else "success")],
             back_row(ui)]), edit=True)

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
    if not ctx.application.bot_data.get("monitor", config.AUTO_RESTART_CRASHED):
        return
    last = ctx.application.bot_data.setdefault("last_restart", {})
    try:
        names = config.WATCH_APPS or [x["name"] for x in await hk.apps()]
    except HerokuError as e:
        log.warning("Monitor: cannot list apps: %s", e)
        return
    for app in names:
        try:
            for d in [x for x in await hk.dynos(app) if x["state"] == "crashed"]:
                key = f"{app}/{d['name']}"
                if time.time() - last.get(key, 0) < 15 * 60:  # avoid restart loops
                    continue
                await hk.restart_dyno(app, d["name"])
                last[key] = time.time()
                for uid in config.OWNER_IDS:
                    await post(ctx, uid, txt(f":alert: <b>{esc(app)}</b> dyno <code>{esc(d['name'])}</code> crashed. "
                                             f"I restarted it automatically.",
                                             lambda ui: [[ui.b("Open app", f"app:{app}", "apps")]]))
        except HerokuError as e:
            log.warning("Monitor %s: %s", app, e)


# =============================================================== startup
async def post_init(application: Application):
    me = await application.bot.get_me()
    log.info("Connected to Telegram as @%s (id=%s)", me.username, me.id)
    try:
        acc = await hk.account()
        log.info("Heroku API key OK: %s", acc["email"])
    except HerokuError as e:
        log.error("Heroku API key problem: %s", e)
    await application.bot.set_my_commands([
        BotCommand("start", "Main menu"), BotCommand("apps", "My apps"), BotCommand("new", "Create & deploy a new app"),
        BotCommand("logs", "Logs: /logs app [lines]"), BotCommand("cancel", "Cancel current action"),
        BotCommand("id", "Show my Telegram ID")])
    if config.STARTUP_NOTIFY:
        for uid in config.OWNER_IDS:
            try:
                await post_startup(application, uid)
            except Exception as e:
                log.warning("Startup message failed (%s). Send /start to the bot first.", e)


async def post_startup(application: Application, uid: int):
    class _Ctx:  # minimal context for post()
        def __init__(self, app):
            self.application = app
            self.bot = app.bot
    await post(_Ctx(application), uid, lambda ui: (ui.t(":ok: <b>Bot is online.</b>"), [[ui.b("Open menu", "home", "star", "primary")]]))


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

    app.add_handler(TypeHandler(Update, track), group=-2)           # premium detection + logging only
    app.add_handler(CommandHandler("id", cmd_id))                    # works for everyone
    for name, fn in {"start": cmd_start, "menu": cmd_start, "apps": cmd_apps, "new": cmd_new,
                     "cancel": cmd_cancel, "logs": cmd_logs, "help": cmd_help}.items():
        app.add_handler(CommandHandler(name, fn, filters=OWNER))
    app.add_handler(MessageHandler(filters.Document.ALL & OWNER, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & OWNER, on_text))
    app.add_handler(MessageHandler(filters.ALL & ~OWNER & filters.ChatType.PRIVATE, not_owner))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_error_handler(on_error)

    app.job_queue.run_repeating(monitor_job, interval=config.MONITOR_INTERVAL * 60, first=60)

    log.info("Starting bot... (Python %s)", sys.version.split()[0])
    asyncio.set_event_loop(asyncio.new_event_loop())  # Python 3.14+ has no default loop
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
