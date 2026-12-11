import os
import sys


def _req(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        sys.exit(f"[config] Variable '{name}' set nahi hai. Heroku > Settings > Config Vars mein daalo.")
    return val


def _bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _list(name: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, "").split(",") if x.strip()]


# ---- Zaroori ----
BOT_TOKEN = _req("BOT_TOKEN")                 # @BotFather se
HEROKU_API_KEY = _req("HEROKU_API_KEY")       # heroku authorizations:create
OWNER_IDS = [int(x) for x in _list("OWNER_ID")] or sys.exit("[config] OWNER_ID set nahi hai.")

# ---- Optional ----
SELF_APP = os.environ.get("SELF_APP_NAME", "").strip()        # jis app par ye bot chal raha hai
AUTO_RESTART_CRASHED = _bool("AUTO_RESTART_CRASHED", True)    # crashed dyno khud restart
MONITOR_INTERVAL = int(os.environ.get("MONITOR_INTERVAL", "5"))  # minutes
WATCH_APPS = _list("WATCH_APPS")                              # khali = saare apps
DEFAULT_LOG_LINES = int(os.environ.get("LOG_LINES", "100"))
STARTUP_NOTIFY = _bool("STARTUP_NOTIFY", True)
