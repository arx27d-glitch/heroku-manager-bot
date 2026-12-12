"""Premium-looking UI helper: custom (premium) emojis, colored buttons, safe fallbacks.

Custom emojis in bot messages only render when the bot OWNER has Telegram Premium.
For everyone else the same screens fall back to normal emojis automatically.
"""
import json
import os
import re

from telegram import InlineKeyboardButton

NAMES = {
    "ok": "✅", "fail": "❌", "warn": "⚠️", "bolt": "⚡", "apps": "📌", "new": "🆕",
    "acct": "👑", "info": "💡", "cfg": "🔒", "link": "🔗", "dyno": "⚙️", "web": "🌐",
    "restart": "💫", "deploy": "🔥", "logs": "💬", "maint": "🌙", "stop": "⏹",
    "start": "🔋", "del": "💀", "addon": "🧪", "domain": "🪐", "rel": "🎁",
    "mon": "🧠", "time": "⏰", "alert": "🚨", "hi": "👋", "star": "✨", "net": "📶",
    "bell": "🔔", "hot": "🔥", "sparkle": "🌟", "heart": "💙", "ghost": "👻",
    "rename": "📌", "stack": "🪐", "back": "⬅️", "check": "👍", "up": "🔝",
    "build": "⚡", "key": "🔒",
}

_TOKEN = re.compile(r":([a-z_]+):")


def _norm(ch: str) -> str:
    return ch.replace("️", "")


def _load_ids() -> dict[str, str]:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "premium_emojis.json")
    ids: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for pack in data.values():            # first pack wins, first id of each emoji wins
            for ch, lst in pack.items():
                if lst:
                    ids.setdefault(_norm(ch), lst[0])
    except (OSError, ValueError):
        pass
    return ids


IDS = _load_ids()


class Ui:
    """emoji=True  -> use premium custom emojis (owner has Premium)
    styled=True -> use colored buttons (Bot API 9.4+)"""

    def __init__(self, emoji: bool = False, styled: bool = True):
        self.emoji = emoji
        self.styled = styled

    def e(self, name: str) -> str:
        ch = NAMES.get(name, "•")
        cid = IDS.get(_norm(ch)) if self.emoji else None
        if cid:
            return f'<tg-emoji emoji-id="{cid}">{ch}</tg-emoji>'
        return ch

    def t(self, text: str) -> str:
        """Replace :name: tokens with (premium) emojis."""
        return _TOKEN.sub(lambda m: self.e(m.group(1)) if m.group(1) in NAMES else m.group(0), text)

    def b(self, label: str, cb: str, icon: str | None = None, style: str | None = None) -> InlineKeyboardButton:
        """style: 'primary' (blue) | 'success' (green) | 'danger' (red) | None"""
        extra: dict = {}
        if self.styled and style:
            extra["style"] = style
        text = label
        if icon:
            ch = NAMES.get(icon, "")
            cid = IDS.get(_norm(ch)) if self.emoji else None
            if cid:
                extra["icon_custom_emoji_id"] = cid
            elif ch:
                text = f"{ch} {label}"
        return InlineKeyboardButton(text, callback_data=cb, api_kwargs=extra or None)
