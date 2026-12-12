"""Environment-variable configuration with clear error messages."""
import base64
import hashlib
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
    return int(v) if v.lstrip("-").isdigit() else default


# ---- Required ----
BOT_TOKEN = _req("BOT_TOKEN")
if not re.fullmatch(r"\d+:[\w-]{30,}", BOT_TOKEN):
    _fail("BOT_TOKEN format is wrong. Paste the full token from @BotFather (like 123456:ABC...).")

MONGODB_URI = _req("MONGODB_URI")
if not MONGODB_URI.startswith(("mongodb://", "mongodb+srv://")):
    _fail("MONGODB_URI must start with mongodb:// or mongodb+srv://")

OWNER_IDS: list[int] = []
for _x in [p for p in re.split(r"[,\s]+", os.environ.get("OWNER_ID", "")) if p] or [_req("OWNER_ID")]:
    if not re.fullmatch(r"-?\d+", _x):
        _fail(f"OWNER_ID '{_x}' is invalid. It must be a number (get it from @userinfobot), not a @username.")
    OWNER_IDS.append(int(_x))

# ---- Encryption key for stored Heroku API keys ----
_k = os.environ.get("ENCRYPTION_KEY", "").strip()
if _k:
    try:
        assert len(base64.urlsafe_b64decode(_k.encode())) == 32
    except Exception:
        _fail("ENCRYPTION_KEY is invalid. Generate one with: "
              "python -c \"from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())\"")
    ENC_KEY = _k
else:
    ENC_KEY = base64.urlsafe_b64encode(hashlib.sha256(BOT_TOKEN.encode()).digest()).decode()
    print("[CONFIG WARNING] ENCRYPTION_KEY not set: deriving it from BOT_TOKEN. "
          "If you ever change the bot token, users must re-link their Heroku keys. "
          "Set ENCRYPTION_KEY to avoid this.", flush=True)

# ---- Optional ----
HEROKU_API_KEY = os.environ.get("HEROKU_API_KEY", "").strip()   # optional: auto-links the owner's account
LOG_GROUP_ID = _int("LOG_GROUP_ID", 0)                          # logger group (or use /setlogger in the group)
MAX_ADMINS = max(0, _int("MAX_ADMINS", 5))                      # co-admins per Heroku account
SELF_APP = os.environ.get("SELF_APP_NAME", "").strip()
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
DEFAULT_REGION = os.environ.get("DEFAULT_REGION", "us").strip() or "us"
DEFAULT_STACK = os.environ.get("DEFAULT_STACK", "heroku-26").strip() or "heroku-26"
PREMIUM_MODE = os.environ.get("PREMIUM_MODE", "auto").strip().lower()  # auto | on | off
AUTO_RESTART_CRASHED = _bool("AUTO_RESTART_CRASHED", True)      # default for newly linked accounts
MONITOR_INTERVAL = max(1, _int("MONITOR_INTERVAL", 5))          # minutes
DEFAULT_LOG_LINES = _int("LOG_LINES", 100)
STARTUP_NOTIFY = _bool("STARTUP_NOTIFY", True)

print(f"[CONFIG OK] owners={OWNER_IDS} log_group={LOG_GROUP_ID or '-'} premium_mode={PREMIUM_MODE}", flush=True)
