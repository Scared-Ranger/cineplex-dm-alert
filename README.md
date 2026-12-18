# Star Cineplex Telegram Ticket Notifier (`TeliBot`)

Monitors a Star Cineplex branch and hall (default: **Sony Square, Mirpur — Hall 1**) and sends instant Telegram DM alerts with movie poster, seat counts, showtimes, and direct **Book Now** links as soon as tickets go live.

Uses only the Python 3 standard library — no `pip install` needed.

## 1. Create a Telegram Bot Token (`@BotFather`)

1. Open Telegram and search for **`@BotFather`** (verified blue checkmark).
2. Send `/newbot`.
3. Choose a display name (e.g., `Sony Hall 1 Ticket Alert`).
4. Choose a username ending in `bot` (e.g., `sony_hall1_ticket_bot`).
5. Copy the HTTP API token BotFather gives you.

## 2. Configure `.env`

```bash
cp .env.example .env
```

Open `.env` and paste your token after `TELEGRAM_BOT_TOKEN=`.

## 3. Auto-detect your Telegram DM Chat ID

Run:

```bash
python3 bot.py --get-chat-id
```

Then open your new bot in Telegram and send **`/start`**. The script will automatically detect your Chat ID, save it to `.env`, and send a confirmation message in Telegram.

## 4. Test & Run

Preview live matching shows without sending Telegram messages:

```bash
python3 bot.py --dry-run
```

Run continuously (checks every 60 seconds by default):

```bash
python3 bot.py
```

Run once (useful for cron):

```bash
python3 bot.py --once
```

## 5. Run 24/7 for Free in the Cloud (GitHub Actions)

You can run this bot 24/7 for **free** (even when your Mac is turned off) using the included workflow [.github/workflows/check-tickets.yml](.github/workflows/check-tickets.yml):

1. Create a new **Public** repository on GitHub (public repositories get unlimited free GitHub Actions minutes; `.env` and `state.json` are gitignored so your token stays private).
2. Push this project to GitHub:
   ```bash
   cd /Users/niloyadhikari/APP/TeliBot
   git remote add origin https://github.com/<YOUR_USERNAME>/<YOUR_REPO>.git
   git push -u origin main
   ```
3. In your GitHub repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `TELEGRAM_BOT_TOKEN` = your BotFather token
   - `TELEGRAM_CHAT_ID` = your Telegram chat ID (`1579242887` etc.)
4. Go to the **Actions** tab → **Check Star Cineplex Tickets** → **Enable workflow** (and click **Run workflow** to test immediately).
   - It automatically runs every ~5 minutes and persists seen shows in a separate `bot-state` branch so you won't get duplicate alerts.

## Configuration Options (`.env`)

- `BRANCH_SLUG`: Branch slug from Star Cineplex URL (default: `sony-square`)
- `HALL_NAME`: Hall name to filter (default: `Hall 1`; leave blank for all halls at the branch)
- `MOVIE_FILTER`: Optional partial movie title filter (leave blank to watch all movies in that hall)
- `POLL_INTERVAL_SECONDS`: Poll interval in seconds (default: `60`, min: `15`)
- `NOTIFY_ON_FIRST_RUN`: `true` sends currently open shows on first run; `false` only notifies when new shows/tickets appear
- `STATE_REMOTE_URL`: Optional Git SSH remote URL (`git@github.com:<USER>/<REPO>.git`) so the local Mac daemon syncs `state.json` and pushes a heartbeat to `bot-state`, automatically pausing GitHub Actions while your Mac is awake and letting GitHub Actions take over when your Mac sleeps or turns off.
- `HEARTBEAT_PUSH_INTERVAL_SECONDS`: How often (seconds) the Mac daemon pushes a heartbeat to `bot-state` (default: `120`).

## 6. Auto-Run on Mac (`LaunchAgent`) + Auto-Handoff with GitHub Actions

Install the macOS LaunchAgent (`~/Library/LaunchAgents/com.telibot.starcineplex.plist`) so `bot.py` runs every 60s automatically whenever your Mac is awake, and automatically hands off to GitHub Actions whenever your Mac sleeps or shuts down.

## 7. Multi-User Alerts & Bot Commands

Share `@sony_hall1_ticket_bot` with friends (either via Telegram's invite/add user flow or by having them press **Start** `/start`), or add the bot to a Telegram group/channel. Subscribers are synced in `bot-state` across both your Mac and GitHub Actions.

- `/start` — Subscribe to ticket alerts and receive currently open showtimes
- `/status` — Check currently bookable showtimes immediately
- `/stop` — Unsubscribe from alerts
- `/subscribers` *(owner only)* — List all active subscribers
- `/remove <chat_id>` *(owner only)* — Remove a subscriber
