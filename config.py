import os
import re
import sys


def _fail(msg: str):
    print(f"[CONFIG ERROR] {msg}", flush=True)
    sys.exit(1)


def _req(name: str) -> str:
    val = os.environ.get(name, "").strip().strip('"').strip("'")
    if not val:
        _fail(f"Variable '{name}' set nahi hai. Heroku > Settings > Config Vars mein daalo.")
    return val


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    v = os.environ.get(name, "").strip()
    return int(v) if v.isdigit() else default


def _list(name: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,\s]+", os.environ.get(name, "")) if x.strip()]


# ---- Zaroori ----
BOT_TOKEN = _req("BOT_TOKEN")
if not re.fullmatch(r"\d+:[\w-]{30,}", BOT_TOKEN):
    _fail("BOT_TOKEN ka format galat hai. @BotFather wala poora token daalo (jaise 123456:ABC...).")

HEROKU_API_KEY = _req("HEROKU_API_KEY")

OWNER_IDS = []
for x in _list("OWNER_ID") or [_req("OWNER_ID")]:
    if not re.fullmatch(r"-?\d+", x):
        _fail(f"OWNER_ID '{x}' galat hai. Sirf number chahiye (@userinfobot se), @username nahi.")
    OWNER_IDS.append(int(x))

# ---- Optional ----
SELF_APP = os.environ.get("SELF_APP_NAME", "").strip()
AUTO_RESTART_CRASHED = _bool("AUTO_RESTART_CRASHED", True)
MONITOR_INTERVAL = max(1, _int("MONITOR_INTERVAL", 5))
WATCH_APPS = _list("WATCH_APPS")
DEFAULT_LOG_LINES = _int("LOG_LINES", 100)
STARTUP_NOTIFY = _bool("STARTUP_NOTIFY", True)

print(f"[CONFIG OK] owners={OWNER_IDS} self_app={SELF_APP or '-'} "
      f"monitor={AUTO_RESTART_CRASHED}/{MONITOR_INTERVAL}min", flush=True)
