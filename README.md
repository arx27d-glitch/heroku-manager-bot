# Heroku Manager Telegram Bot

Control your **entire Heroku account from Telegram**, 24/7. You never need to open the Heroku dashboard again.

- **New App wizard**: name, region, GitHub repo, branch, environment variables, then one tap to create, build, deploy and start.
- **Deploy from GitHub** into any existing app.
- **Config vars**: paste `KEY=value` lines or send a `.env` file; view, edit, delete.
- Restart, redeploy, logs, scale dynos, stop/start, maintenance mode.
- Releases and rollback, add-ons, custom domains, stack and buildpacks, rename and delete apps.
- Auto-restart of crashed dynos with a notification.
- Premium-looking UI: colored buttons and **Telegram Premium custom emojis** (normal emojis when the owner has no Premium).

The bot uses the official Heroku Platform API with an **API key**. It never needs your email, password or OTP, and it never has to re-login.

## 1. Required variables

| Variable | Where to get it |
|---|---|
| `BOT_TOKEN` | Telegram, @BotFather, `/newbot` |
| `OWNER_ID` | Telegram, message @userinfobot (or send `/id` to your bot) |
| `HEROKU_API_KEY` | `heroku authorizations:create -d "Telegram bot"` (token does not expire) or Dashboard, Account settings, API Key |

## 2. Deploy

1. Upload **all files** (including the hidden `.python-version` and `.gitignore`) to the **root** of a GitHub repo.
2. Heroku: New app, stack **heroku-26**, Settings, Config Vars: add the 3 required variables (plus `SELF_APP_NAME` = your app name).
3. Deploy tab: Deploy Branch.
4. Resources tab: turn **worker** ON.
5. Send `/start` to your bot.

CLI alternative:
```bash
heroku create my-heroku-manager-bot --stack heroku-26
heroku config:set BOT_TOKEN=xxx HEROKU_API_KEY=xxx OWNER_ID=123 SELF_APP_NAME=my-heroku-manager-bot
git push heroku main && heroku ps:scale worker=1
```

## 3. All variables

| Variable | Default | Purpose |
|---|---|---|
| `BOT_TOKEN`, `HEROKU_API_KEY`, `OWNER_ID` | required | See above. Several owners: `111,222` |
| `SELF_APP_NAME` | empty | App the bot runs on. Protects it from stop, delete, rename and scale-to-0 |
| `GITHUB_TOKEN` | empty | Only for deploying **private** repos (needs repo read access) |
| `DEFAULT_REGION` | `us` | `us` or `eu` for new apps |
| `DEFAULT_STACK` | `heroku-26` | Stack for new apps |
| `PREMIUM_MODE` | `auto` | `auto` detects the owner's Premium, `on` forces, `off` disables custom emojis |
| `AUTO_RESTART_CRASHED` | `true` | Restart crashed dynos |
| `MONITOR_INTERVAL` | `5` | Minutes between crash checks |
| `WATCH_APPS` | all | Comma separated apps to monitor |
| `LOG_LINES` | `100` | Default log lines |
| `STARTUP_NOTIFY` | `true` | Message the owner when the bot starts |

## 4. Using the bot

Send `/start` and use the buttons.

- **New App**: follow the 5 steps. Paste your variables as `KEY=value` lines, or send a `.env` file. Your messages with secrets are deleted automatically.
- **My Apps**, then pick an app: every action is a button (Restart, Redeploy, Deploy from GitHub, Logs, Dynos/Scale, Config Vars, Releases, Add-ons, Domains, Maintenance, Stack/Buildpacks, Stop/Start All, Rename, Delete).
- Dangerous actions (delete, stop, rollback, remove add-on) always ask for confirmation.
- Commands: `/start` `/apps` `/new` `/logs app [lines]` `/cancel` `/id`.

## 5. Premium emojis and colored buttons

- Colored buttons (blue, green, red) use Bot API 9.4+ and work for everyone.
- Custom emojis in bot messages and on buttons only render when the **bot owner (the Telegram account that created the bot) has Telegram Premium**. The bot detects it automatically from your messages. Send `/start` once so it knows.
- If Telegram rejects the custom emojis, the bot falls back to normal emojis by itself.
- Your emoji IDs are in `premium_emojis.json`. Edit the `NAMES` table in `ui.py` to change which emoji is used where.

## 6. Troubleshooting

| In the logs | Meaning |
|---|---|
| Nothing from `bot.py` | Worker is OFF (Resources tab) |
| `[CONFIG ERROR]` | Fix the variable it names |
| `Connected to Telegram as @name` | Running. Make sure you message that bot |
| `Non-owner message from user_id=...` | `OWNER_ID` is wrong |
| `CONFLICT` | The same token is running elsewhere |
| `Heroku API key problem` | Regenerate `HEROKU_API_KEY` |
| Build failed | Files must be in the repo root; check `.python-version` exists |

## 7. Security

- Only `OWNER_ID` users can use the bot; everyone else only gets their own ID.
- The Heroku API key gives full account access. Keep it only in Config Vars. Revoke with `heroku authorizations:revoke`.
- Treat the bot token like a password.
