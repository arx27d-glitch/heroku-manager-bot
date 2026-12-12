# Heroku Manager Telegram Bot

Control your **entire Heroku account from Telegram**, 24/7. You never need to open the Heroku dashboard again.

- **New App wizard**: name, region, GitHub repo, branch, environment variables, then one tap to create, build, deploy and start.
- **Deploy from GitHub** into any existing app.
- **Config vars**: paste `KEY=value` lines or send a `.env` file; view, edit, delete.
- Restart, redeploy, logs, scale dynos, stop/start, maintenance mode.
- Releases and rollback, add-ons, custom domains, stack and buildpacks, rename and delete apps.
- Auto-restart of crashed dynos with a notification.
- Premium-looking UI: colored buttons and **Telegram Premium custom emojis** (normal emojis when the owner has no Premium).

The bot uses the official Heroku Platform API with an **API key**. It never needs anyone's email, password or OTP, and it never has to re-login.

## How multi-user works

- **Every user links their own Heroku API key** (one Heroku account per user). Only that user can control that account.
- The owner of a Heroku account can add **admins** with `/addadmin <id or @username>` or the **Admins** button. Admins get full control of that one Heroku account. Only the account owner can add or remove admins.
- Users who are admins of someone else's account see a **Switch Heroku account** button.
- Keys are stored **encrypted** (Fernet) in **MongoDB**. Nobody, including the bot owner, can read a key through the bot.
- The bot owner (`OWNER_ID`) has an **Owner Panel**: stats, user list, `/ban`, `/unban`, `/broadcast`.
- **Logger group**: new users, linked/unlinked accounts, admin changes, deploys and deletions are posted there. No secrets are ever logged.

## 1. Required variables

| Variable | Where to get it |
|---|---|
| `BOT_TOKEN` | Telegram, @BotFather, `/newbot` |
| `OWNER_ID` | Telegram, message @userinfobot (or send `/id` to your bot) |
| `MONGODB_URI` | Free MongoDB Atlas (M0) cluster, Connect, Drivers, copy the `mongodb+srv://...` string. Allow network access `0.0.0.0/0` (Heroku has no fixed IP) |
| `ENCRYPTION_KEY` | Recommended. Run `python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"`. **Save it**: if you lose it, users must re-link their keys |

## 2. Deploy

1. Upload **all files** (including the hidden `.python-version` and `.gitignore`) to the **root** of a GitHub repo.
2. Heroku: New app, stack **heroku-26**, Settings, Config Vars: add the required variables (plus `SELF_APP_NAME` = your app name).
3. Deploy tab: Deploy Branch. Resources tab: turn **worker** ON.
4. Send `/start` to your bot and link your Heroku API key (or set `HEROKU_API_KEY` once and the owner account is linked automatically).
5. **Logger group**: create a group, add the bot as admin, then send `/setlogger` inside the group. (Or set `LOG_GROUP_ID`.)

## 3. All variables

| Variable | Default | Purpose |
|---|---|---|
| `BOT_TOKEN`, `OWNER_ID`, `MONGODB_URI` | required | See above. Several owners: `OWNER_ID=111,222` |
| `ENCRYPTION_KEY` | derived from token | Encrypts stored Heroku keys |
| `LOG_GROUP_ID` | empty | Logger group chat ID (or use `/setlogger`) |
| `HEROKU_API_KEY` | empty | Optional: auto-links the first owner's account |
| `MAX_ADMINS` | `5` | Max admins per Heroku account |
| `SELF_APP_NAME` | empty | App the bot runs on. Protects it from stop, delete, rename and scale-to-0 |
| `GITHUB_TOKEN` | empty | Only for deploying **private** repos |
| `DEFAULT_REGION` / `DEFAULT_STACK` | `us` / `heroku-26` | Defaults for new apps |
| `PREMIUM_MODE` | `auto` | `auto`, `on` or `off` for custom emojis |
| `AUTO_RESTART_CRASHED` | `true` | Default for newly linked accounts (each user can toggle it) |
| `MONITOR_INTERVAL` | `5` | Minutes between crash checks |
| `LOG_LINES` | `100` | Default log lines |
| `STARTUP_NOTIFY` | `true` | Message the owner and log group on start |

## 4. Using the bot

Send `/start` and use the buttons.

- **New App**: follow the 5 steps. Paste your variables as `KEY=value` lines, or send a `.env` file. Your messages with secrets are deleted automatically.
- **My Apps**, then pick an app: every action is a button (Restart, Redeploy, Deploy from GitHub, Logs, Dynos/Scale, Config Vars, Releases, Add-ons, Domains, Maintenance, Stack/Buildpacks, Stop/Start All, Rename, Delete).
- Dangerous actions (delete, stop, rollback, remove add-on) always ask for confirmation.
- Commands: `/start` `/apps` `/new` `/logs app [lines]` `/addadmin` `/rmadmin` `/admins` `/cancel` `/id`.
- Owner only: `/stats` `/users` `/ban id` `/unban id` `/broadcast text` `/setlogger`.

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
| `Connected to MongoDB` missing / timeout | Check `MONGODB_URI` and Atlas network access (0.0.0.0/0) |
| `CONFLICT` | The same token is running elsewhere |
| `cannot be decrypted` | `ENCRYPTION_KEY` or bot token changed; the user must link the key again |
| Build failed | Files must be in the repo root; check `.python-version` exists |

## 7. Security

- Each user can only reach their own Heroku account (plus accounts that added them as admin). Banned users are blocked.
- A leaked MongoDB URI alone does not expose Heroku keys, because they are encrypted. Keep `ENCRYPTION_KEY` secret too.
- The Heroku API key gives full account access. Keep it only in Config Vars. Revoke with `heroku authorizations:revoke`.
- Treat the bot token like a password.
