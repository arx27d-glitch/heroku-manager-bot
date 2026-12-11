# 🤖 Heroku Manager Telegram Bot

Telegram se apna **poora Heroku account** 24/7 control karo: restart, redeploy, logs, config vars, scaling, rollback. Agar koi dyno crash ho jaye to bot use **khud restart** karke aapko batata hai.

Bot Heroku ke **official Platform API** se kaam karta hai. Isliye email, password ya OTP dene ki zaroorat nahi hai, aur roz re-login bhi nahi karna padta. Ek baar API key daal do, phir bot hamesha chalta rahega.

---

## 1. Teen cheezein chahiye

| Variable | Kahan se milega |
|---|---|
| `BOT_TOKEN` | Telegram par **@BotFather** → `/newbot` |
| `OWNER_ID` | Telegram par **@userinfobot** ko message karo, woh aapka numeric ID batayega |
| `HEROKU_API_KEY` | Neeche dekho 👇 |

### Heroku API key kaise nikale (expire nahi hoti)

**Tarika A — Heroku CLI (recommended):**
```bash
heroku login
heroku authorizations:create -d "Telegram Manager Bot"
```
Output mein `Token:` wali value hi aapki `HEROKU_API_KEY` hai.

**Tarika B — Dashboard:**
Heroku Dashboard → **Account Settings** → **API Key** → *Reveal*.

> Ye key kisi ko mat dena. Agar leak ho jaye to `heroku authorizations:revoke <id>` karo ya Dashboard se regenerate karo.

---

## 2. Heroku par deploy karo

> **Stack:** Ye bot **heroku-26** stack par chalta hai (Python 3.13). Agar aapka app abhi heroku-24 par hai, to Dashboard → Settings → Stack mein upgrade karo, ya `heroku stack:set heroku-26 -a <app>` chalao, phir dobara deploy karo.

### Option 1 — Heroku CLI
```bash
git init && git add . && git commit -m "heroku manager bot"
heroku create my-heroku-manager-bot --stack heroku-26
heroku config:set BOT_TOKEN=xxx HEROKU_API_KEY=xxx OWNER_ID=123456789 SELF_APP_NAME=my-heroku-manager-bot
git push heroku main
heroku ps:scale worker=1
heroku logs --tail
```

### Option 2 — GitHub + Dashboard
1. Ye folder apne GitHub repo mein upload karo.
2. Heroku Dashboard → **New → Create new app**.
3. **Settings → Config Vars** mein upar wale variables daalo.
4. **Deploy → GitHub** connect karke **Deploy Branch** dabao.
5. **Resources** tab mein `worker` dyno ko **ON** karo (web dyno ki zaroorat nahi hai).

Phir Telegram par apne bot ko `/start` bhejo.

> **24/7 note:** Bot `worker` dyno par chalta hai, jo sleep nahi hota. Eco plan mein ek worker poore mahine (~744 ghante) ke liye kaafi hai, lekin ye eco hours aapke dusre eco apps ke saath share hote hain. Heroku har dyno ko roz ek baar khud restart karta hai. Bot 30–40 second mein wapas aa jaata hai, aur API key par iska koi asar nahi padta.

---

## 3. Saare Variables

| Variable | Zaroori? | Default | Kaam |
|---|---|---|---|
| `BOT_TOKEN` | ✅ | — | Telegram bot token |
| `HEROKU_API_KEY` | ✅ | — | Heroku API key |
| `OWNER_ID` | ✅ | — | Aapka Telegram ID. Kai ho to comma se alag: `111,222` |
| `SELF_APP_NAME` | ❌ | — | Jis app par bot chal raha hai. Isse bot galti se khud ko band nahi karta |
| `AUTO_RESTART_CRASHED` | ❌ | `true` | Crashed dynos ko auto-restart karna hai ya nahi |
| `MONITOR_INTERVAL` | ❌ | `5` | Kitne minute mein crash check ho |
| `WATCH_APPS` | ❌ | saare | Sirf in apps ko monitor karo: `app1,app2` |
| `LOG_LINES` | ❌ | `100` | `/logs` mein default kitni lines aayein |
| `STARTUP_NOTIFY` | ❌ | `true` | Bot start hone par aapko message aaye ya nahi |

---

## 4. Saare Commands

| Command | Kaam |
|---|---|
| `/apps` | Saare apps buttons ke saath dikhaye. Tap karke Restart / Redeploy / Logs / Maintenance |
| `/app <app>` | App ki info aur control menu |
| `/restart <app>` | Saare dynos restart |
| `/restart <app> web.1` | Sirf ek dyno restart |
| `/redeploy <app>` | Current code dobara deploy (nayi release) |
| `/deploy <app> <user/repo> [branch]` | Public GitHub repo ka latest code build karke deploy |
| `/builds <app>` | Last 5 builds ka status |
| `/logs <app> [lines]` | Logs. Lambe hon to .txt file aati hai |
| `/dynos <app>` | Dynos ka status (🟢 up, 🔴 crashed...) |
| `/scale <app> <type> <qty>` | Jaise `/scale myapp worker 1` |
| `/stop <app> [type]` | App band karo (scale 0) |
| `/startapp <app> [type] [qty]` | App chalu karo |
| `/maintenance <app> on\|off` | Maintenance mode |
| `/config <app>` | Config vars (values chhupi rehti hain) |
| `/getvar <app> <KEY>` | Ek variable ki poori value |
| `/setvar <app> <KEY> <VALUE>` | Variable set karo. Aapka message chat se delete ho jaata hai |
| `/delvar <app> <KEY>` | Variable delete karo |
| `/releases <app>` | Last 10 releases |
| `/rollback <app> <version>` | Purani release par wapas jao, jaise `/rollback myapp v42` |
| `/account` | Heroku account info |
| `/monitor on\|off\|status` | Crash auto-restart ON/OFF |
| `/help` | Saare commands |

---

## 5. Bot reply nahi de raha? (Troubleshooting)

1. **Worker ON hai?** Resources tab → `worker python bot.py` ka toggle ON hona chahiye. GitHub se deploy karne par Heroku ise khud ON nahi karta.
2. **Logs dekho:** Dashboard → More → View logs (ya `heroku logs --tail`).

| Logs mein ye dikhe | Matlab / Fix |
|---|---|
| Kuch bhi `bot.py` ka nahi | Worker OFF hai, upar step 1 dekho |
| `[CONFIG ERROR] ...` | Jo variable likha hai use sahi karo |
| `✅ Telegram se connect ho gaya: @xyz` | Bot chal raha hai. Check karo ki aap **@xyz** ko hi message kar rahe ho |
| `Non-owner message from user_id=...` | `OWNER_ID` galat hai. Logs wala number daalo |
| `CONFLICT` | Same token kahin aur bhi chal raha hai, wahan band karo |
| `Unauthorized` / `InvalidToken` | `BOT_TOKEN` galat hai |
| `Heroku API key mein problem` | `HEROKU_API_KEY` dobara banao |
| `Build failed` | Saari files (Procfile, requirements.txt) repo ke **root** mein honi chahiye, kisi folder ke andar nahi |

`/id` command sabke liye kaam karta hai. Isse apna Telegram ID dekh sakte ho.

## 6. Security

- Bot **sirf `OWNER_ID`** wale users ki baat sunta hai. Baaki logon ko sirf unka ID dikhta hai.
- `/config` mein values masked dikhti hain.
- Bot apne hi app ko `/stop` ya scale 0 nahi karta (agar `SELF_APP_NAME` set hai).
- Apni API key kabhi chat mein ya GitHub par public mat karna. Use sirf Config Vars mein rakho.

## Files

```
bot.py          → Telegram commands, buttons, 24/7 monitor
heroku_api.py   → Heroku Platform API client
config.py       → Environment variables
requirements.txt, Procfile, .python-version, app.json, .env.example
```
