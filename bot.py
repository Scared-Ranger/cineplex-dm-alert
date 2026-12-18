#!/usr/bin/env python3
"""Star Cineplex ticket availability monitor & Telegram DM notifier."""

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Dict, List, Tuple

from starcineplex import (
    DHAKA_TZ,
    ShowInfo,
    fetch_branch_html,
    filter_shows,
    parse_branch_shows,
)
from telegram_client import (
    TelegramError,
    format_show_group_html,
    get_me,
    get_updates,
    notify_show_group,
    send_message,
)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
STATE_PATH = BASE_DIR / "state.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("telibot")


def load_env(env_path: Path = ENV_PATH) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def upsert_env_var(key: str, value: str, env_path: Path = ENV_PATH) -> None:
    lines: List[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    elif (BASE_DIR / ".env.example").exists():
        lines = (BASE_DIR / ".env.example").read_text(encoding="utf-8").splitlines()

    updated = False
    new_lines: List[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            if k.strip() == key:
                new_lines.append(f"{key}={value}")
                updated = True
                continue
        new_lines.append(line)

    if not updated:
        new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def load_state(state_path: Path = STATE_PATH) -> Tuple[Dict[str, dict], bool]:
    if not state_path.exists():
        return {}, True
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        notified = data.get("notified")
        if isinstance(notified, dict):
            return notified, False
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not read state.json (%s); starting fresh.", exc)
    return {}, True


def save_state(notified: Dict[str, dict], state_path: Path = STATE_PATH) -> None:
    cutoff_date = (datetime.now(DHAKA_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
    pruned = {
        sid: meta
        for sid, meta in notified.items()
        if (meta.get("date") or "9999-99-99") >= cutoff_date
    }
    payload = json.dumps({"notified": pruned}, indent=2, sort_keys=True) + "\n"
    if state_path.exists():
        try:
            if state_path.read_text(encoding="utf-8") == payload:
                return
        except OSError:
            pass
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, state_path)


def group_shows(shows: List[ShowInfo]) -> List[List[ShowInfo]]:
    grouped: Dict[Tuple[str, str, str], List[ShowInfo]] = defaultdict(list)
    for s in shows:
        grouped[(s.movie_id, s.date, s.hall_id)].append(s)
    groups = list(grouped.values())
    groups.sort(key=lambda g: (g[0].date, g[0].time, g[0].movie_title))
    return groups


def get_config() -> dict:
    return {
        "token": os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        "chat_id": os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        "branch_slug": os.environ.get("BRANCH_SLUG", "sony-square").strip() or "sony-square",
        "hall_name": os.environ.get("HALL_NAME", "Hall 1").strip(),
        "movie_filter": os.environ.get("MOVIE_FILTER", "").strip(),
        "poll_interval": max(15, int(os.environ.get("POLL_INTERVAL_SECONDS", "60"))),
        "notify_on_first_run": os.environ.get("NOTIFY_ON_FIRST_RUN", "true").strip().lower()
        in ("1", "true", "yes", "on"),
    }


def run_get_chat_id(token: str) -> int:
    if not token:
        log.error("TELEGRAM_BOT_TOKEN missing. Set it in .env first.")
        return 1

    try:
        me = get_me(token)
    except TelegramError as exc:
        log.error("Invalid TELEGRAM_BOT_TOKEN: %s", exc)
        return 1

    username = me.get("username")
    log.info("Connected to bot @%s", username)
    print(f"\n1) Open Telegram and send /start (or any message) to @{username}")
    print("2) Waiting for your message...\n")

    offset = None
    while True:
        try:
            updates = get_updates(token, offset=offset, timeout=25)
        except TelegramError as exc:
            log.warning("getUpdates error: %s", exc)
            time.sleep(3)
            continue

        for upd in updates:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or upd.get("channel_post")
            if not msg or "chat" not in msg:
                continue
            chat = msg["chat"]
            chat_id = str(chat["id"])
            chat_label = chat.get("username") or chat.get("title") or chat.get("first_name") or chat_id
            print(f"Found Chat ID: {chat_id} ({chat_label})")
            upsert_env_var("TELEGRAM_CHAT_ID", chat_id)
            print(f"Saved TELEGRAM_CHAT_ID={chat_id} to {ENV_PATH}")
            try:
                send_message(
                    token,
                    chat_id,
                    "✅ <b>Star Cineplex Ticket Bot connected!</b>\n"
                    "You will receive ticket alerts here.",
                )
            except TelegramError as exc:
                log.warning("Could not send confirmation message: %s", exc)
            return 0


def check_once(cfg: dict, dry_run: bool = False) -> None:
    now = datetime.now(DHAKA_TZ)
    html_text = fetch_branch_html(cfg["branch_slug"])
    all_shows = parse_branch_shows(html_text)

    # All shows matching hall & movie (even if 0 seats) so we can detect sold-out -> reopened
    matching_shows = filter_shows(
        all_shows,
        hall_name=cfg["hall_name"],
        movie_filter=cfg["movie_filter"],
        only_bookable=False,
        now=now,
    )
    bookable_shows = [s for s in matching_shows if s.is_bookable(now=now)]

    if dry_run:
        groups = group_shows(bookable_shows)
        print(
            f"[DRY RUN] Branch={cfg['branch_slug']} | Hall={cfg['hall_name'] or 'ALL'} | "
            f"Matching={len(matching_shows)} | Bookable={len(bookable_shows)}"
        )
        if not groups:
            print("No bookable shows currently match your filter.")
            return
        for idx, grp in enumerate(groups, start=1):
            print(f"\n--- Preview Message #{idx} (Poster: {grp[0].poster_url}) ---")
            print(format_show_group_html(grp))
        return

    notified, is_first_run = load_state()

    # Clear sold-out shows from notified map so if seats reopen later, we notify again
    for s in matching_shows:
        if s.show_id in notified and s.available_seats <= 0:
            log.info("Show %s (%s %s) sold out; will alert if tickets reopen.", s.movie_title, s.date, s.time)
            notified.pop(s.show_id, None)

    new_shows = [s for s in bookable_shows if s.show_id not in notified]

    if is_first_run and not cfg["notify_on_first_run"]:
        for s in bookable_shows:
            notified[s.show_id] = {
                "movie": s.movie_title,
                "date": s.date,
                "time": s.time,
                "notified_at": now.isoformat(),
            }
        save_state(notified)
        log.info(
            "First run baseline saved (%d active shows in %s / %s). Watching for new releases...",
            len(bookable_shows),
            cfg["branch_slug"],
            cfg["hall_name"] or "ALL",
        )
        return

    if not new_shows:
        log.info(
            "Checked %s (%s): %d bookable show(s), 0 new.",
            cfg["branch_slug"],
            cfg["hall_name"] or "ALL",
            len(bookable_shows),
        )
        save_state(notified)
        return

    groups = group_shows(new_shows)
    for grp in groups:
        try:
            notify_show_group(cfg["token"], cfg["chat_id"], grp)
        except TelegramError as exc:
            log.error("Failed to send Telegram alert: %s", exc)
            continue

        for s in grp:
            notified[s.show_id] = {
                "movie": s.movie_title,
                "date": s.date,
                "time": s.time,
                "notified_at": now.isoformat(),
            }
        log.info(
            "Sent alert: %s | %s | %d showtime(s)",
            grp[0].movie_title,
            grp[0].date,
            len(grp),
        )

    save_state(notified)


def main() -> int:
    parser = argparse.ArgumentParser(description="Star Cineplex Telegram Ticket Notifier")
    parser.add_argument("--dry-run", action="store_true", help="Print live matching alerts without sending")
    parser.add_argument("--get-chat-id", action="store_true", help="Discover your Telegram chat ID and save to .env")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit")
    args = parser.parse_args()

    load_env()
    cfg = get_config()

    if args.get_chat_id:
        return run_get_chat_id(cfg["token"])

    if args.dry_run:
        check_once(cfg, dry_run=True)
        return 0

    if not cfg["token"] or not cfg["chat_id"]:
        log.error(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required in .env. "
            "Copy .env.example to .env, add your @BotFather token, then run: python3 bot.py --get-chat-id"
        )
        return 1

    if args.once:
        check_once(cfg, dry_run=False)
        return 0

    log.info(
        "Starting monitor: branch=%s, hall=%s, movie=%s, interval=%ss",
        cfg["branch_slug"],
        cfg["hall_name"] or "ALL",
        cfg["movie_filter"] or "ALL",
        cfg["poll_interval"],
    )
    while True:
        try:
            check_once(cfg, dry_run=False)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            log.exception("Check cycle failed: %s", exc)
        try:
            time.sleep(cfg["poll_interval"])
        except KeyboardInterrupt:
            log.info("Stopped by user.")
            return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(0)
