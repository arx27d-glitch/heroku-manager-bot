"""Environment-variable configuration with clear error messages."""
import os
import re
import sys


def _fail(msg: str):
    print(f"[CONFIG ERROR] {msg}", flush=True)
    sys.exit(1)


def _req(name: str) -> str:
    val = os.environ.get(name, "").strip().strip('"').strip("'")
    if not val:
        _fail(f"Variable '{name}' is not set. Add it in Heroku > Settings > Config Vars.")
    return val


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    v = os.environ.get(name, "").strip()
    return int(v) if v.isdigit() else default


def _list(name: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,\s]+", os.environ.get(name, "")) if x.strip()]


# ---- Required ----
BOT_TOKEN = _req("BOT_TOKEN")
if not re.fullmatch(r"\d+:[\w-]{30,}", BOT_TOKEN):
    _fail("BOT_TOKEN format is wrong. Paste the full token from @BotFather (like 123456:ABC...).")

HEROKU_API_KEY = _req("HEROKU_API_KEY")

OWNER_IDS: list[int] = []
for _x in _list("OWNER_ID") or [_req("OWNER_ID")]:
    if not re.fullmatch(r"-?\d+", _x):
        _fail(f"OWNER_ID '{_x}' is invalid. It must be a number (get it from @userinfobot), not a @username.")
    OWNER_IDS.append(int(_x))

# ---- Optional ----
SELF_APP = os.environ.get("SELF_APP_NAME", "").strip()          # the Heroku app this bot runs on
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()       # only needed for private repos
DEFAULT_REGION = os.environ.get("DEFAULT_REGION", "us").strip() or "us"
DEFAULT_STACK = os.environ.get("DEFAULT_STACK", "heroku-26").strip() or "heroku-26"
PREMIUM_MODE = os.environ.get("PREMIUM_MODE", "auto").strip().lower()  # auto | on | off
AUTO_RESTART_CRASHED = _bool("AUTO_RESTART_CRASHED", True)
MONITOR_INTERVAL = max(1, _int("MONITOR_INTERVAL", 5))          # minutes
WATCH_APPS = _list("WATCH_APPS")                                # empty = all apps
DEFAULT_LOG_LINES = _int("LOG_LINES", 100)
STARTUP_NOTIFY = _bool("STARTUP_NOTIFY", True)

print(f"[CONFIG OK] owners={OWNER_IDS} self_app={SELF_APP or '-'} premium_mode={PREMIUM_MODE} "
      f"github_token={'yes' if GITHUB_TOKEN else 'no'}", flush=True)
