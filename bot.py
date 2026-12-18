#!/usr/bin/env python3
"""Star Cineplex ticket availability monitor & Telegram DM notifier."""

import argparse
from collections import defaultdict
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import signal
import sys
import time
from typing import Dict, List, Optional, Tuple

from starcineplex import (
    DHAKA_TZ,
    ShowInfo,
    fetch_branch_shows,
    filter_shows,
)
from state_sync import StateSyncClient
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
STATE_REPO_DIR = BASE_DIR / ".state_git"
DEPLOY_KEY_PATH = BASE_DIR / ".deploy_key"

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


def load_state(state_path: Path = STATE_PATH) -> Tuple[Dict[str, dict], Optional[str], bool]:
    if not state_path.exists():
        return {}, None, True
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        notified = data.get("notified")
        hb = data.get("mac_heartbeat_at")
        if isinstance(notified, dict):
            return notified, hb if isinstance(hb, str) else None, False
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not read state.json (%s); starting fresh.", exc)
    return {}, None, True


def serialize_state(
    notified: Dict[str, dict],
    mac_heartbeat_at: Optional[str] = None,
    now: Optional[datetime] = None,
) -> str:
    current = now or datetime.now(DHAKA_TZ)
    cutoff_date = (current - timedelta(days=1)).strftime("%Y-%m-%d")
    pruned = {
        sid: meta
        for sid, meta in notified.items()
        if (meta.get("date") or "9999-99-99") >= cutoff_date
    }
    doc: Dict[str, object] = {"notified": pruned}
    if mac_heartbeat_at:
        doc["mac_heartbeat_at"] = mac_heartbeat_at
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def save_state(
    notified: Dict[str, dict],
    state_path: Path = STATE_PATH,
    mac_heartbeat_at: Optional[str] = None,
    now: Optional[datetime] = None,
) -> str:
    payload = serialize_state(notified, mac_heartbeat_at=mac_heartbeat_at, now=now)
    if state_path.exists():
        try:
            if state_path.read_text(encoding="utf-8") == payload:
                return payload
        except OSError:
            pass
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, state_path)
    return payload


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
        "state_remote_url": os.environ.get("STATE_REMOTE_URL", "").strip(),
        "heartbeat_push_interval": max(60, int(os.environ.get("HEARTBEAT_PUSH_INTERVAL_SECONDS", "120"))),
        "mac_heartbeat_ttl": max(60, int(os.environ.get("MAC_HEARTBEAT_TTL_SECONDS", "240"))),
        "skip_if_mac_active": os.environ.get("SKIP_IF_MAC_ACTIVE", "false").strip().lower()
        in ("1", "true", "yes", "on"),
        "is_github_actions": os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true",
    }


def _is_mac_heartbeat_fresh(mac_heartbeat_at: Optional[str], ttl_seconds: int, now: datetime) -> Optional[int]:
    if not mac_heartbeat_at:
        return None
    try:
        hb_dt = datetime.fromisoformat(mac_heartbeat_at)
        if hb_dt.tzinfo is None:
            hb_dt = hb_dt.replace(tzinfo=DHAKA_TZ)
        age = int((now - hb_dt).total_seconds())
        if -60 <= age <= ttl_seconds:
            return max(0, age)
    except ValueError:
        return None
    return None


def _build_sync_client(cfg: dict) -> Optional[StateSyncClient]:
    if cfg["is_github_actions"] or not cfg["state_remote_url"]:
        return None
    key_path = DEPLOY_KEY_PATH if DEPLOY_KEY_PATH.exists() else None
    return StateSyncClient(
        repo_dir=STATE_REPO_DIR,
        remote_url=cfg["state_remote_url"],
        deploy_key_path=key_path,
    )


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


def check_once(
    cfg: dict,
    dry_run: bool = False,
    sync_client: Optional[StateSyncClient] = None,
    pull_remote: bool = False,
    force_push: bool = False,
    send_heartbeat: bool = True,
) -> Tuple[bool, bool]:
    """Run one ticket check cycle. Returns `(pulled_ok, pushed_ok)`."""
    now = datetime.now(DHAKA_TZ)

    if not dry_run and cfg["skip_if_mac_active"]:
        _, mac_hb, _ = load_state()
        age = _is_mac_heartbeat_fresh(mac_hb, cfg["mac_heartbeat_ttl"], now)
        if age is not None:
            log.info("Mac monitor is active (heartbeat %ds ago); skipping cloud check.", age)
            return True, False

    pulled_ok = not (not dry_run and sync_client and pull_remote)
    if not dry_run and sync_client and pull_remote:
        try:
            remote = sync_client.pull_state()
            pulled_ok = True
        except Exception as exc:
            # Retry once after a short delay (e.g. Wi-Fi reconnecting after Mac wake)
            log.warning("Remote state pull failed (%s); retrying in 5s...", exc)
            time.sleep(5)
            try:
                remote = sync_client.pull_state()
                pulled_ok = True
            except Exception as retry_exc:
                log.warning("Remote state pull retry failed (%s); using local state for now.", retry_exc)
                remote = None
        if remote is not None:
            remote_notified, remote_hb = remote
            save_state(remote_notified, mac_heartbeat_at=remote_hb, now=now)
            log.info("Synced %d show(s) from GitHub bot-state branch.", len(remote_notified))

    all_shows = fetch_branch_shows(cfg["branch_slug"], now=now)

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
            return pulled_ok, False
        for idx, grp in enumerate(groups, start=1):
            print(f"\n--- Preview Message #{idx} (Poster: {grp[0].poster_url}) ---")
            print(format_show_group_html(grp))
        return pulled_ok, False

    notified, _, is_first_run = load_state()
    prev_notified_snapshot = json.dumps(notified, sort_keys=True)
    heartbeat_value = (
        now.isoformat() if (send_heartbeat and not cfg["is_github_actions"]) else None
    )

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
        payload = save_state(notified, mac_heartbeat_at=heartbeat_value, now=now)
        log.info(
            "First run baseline saved (%d active shows in %s / %s). Watching for new releases...",
            len(bookable_shows),
            cfg["branch_slug"],
            cfg["hall_name"] or "ALL",
        )
        pushed_ok = bool(sync_client and sync_client.push_state(payload))
        return pulled_ok, pushed_ok

    if not new_shows:
        log.info(
            "Checked %s (%s): %d bookable show(s), 0 new.",
            cfg["branch_slug"],
            cfg["hall_name"] or "ALL",
            len(bookable_shows),
        )
    else:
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

    notified_changed = json.dumps(notified, sort_keys=True) != prev_notified_snapshot
    payload = save_state(notified, mac_heartbeat_at=heartbeat_value, now=now)

    if sync_client and (notified_changed or force_push):
        return pulled_ok, sync_client.push_state(payload)
    return pulled_ok, False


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

    sync_client = _build_sync_client(cfg)

    if args.once:
        check_once(
            cfg,
            dry_run=False,
            sync_client=sync_client,
            pull_remote=True,
            force_push=True,
            send_heartbeat=False,
        )
        return 0

    stop_requested = False

    def _handle_stop(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        log.info("Received signal %s; shutting down cleanly...", signum)

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    log.info(
        "Starting monitor: branch=%s, hall=%s, movie=%s, interval=%ss, cloud_sync=%s",
        cfg["branch_slug"],
        cfg["hall_name"] or "ALL",
        cfg["movie_filter"] or "ALL",
        cfg["poll_interval"],
        "enabled" if sync_client else "disabled",
    )

    last_wall_ts = 0.0
    last_push_wall_ts = 0.0
    pending_pull = bool(sync_client)

    while not stop_requested:
        now_wall = time.time()
        woke_from_sleep = last_wall_ts > 0 and (now_wall - last_wall_ts) > (cfg["poll_interval"] * 2)
        if woke_from_sleep:
            log.info("Detected sleep/resume gap; syncing latest state from GitHub before checking...")
            pending_pull = bool(sync_client)

        need_heartbeat_push = (
            woke_from_sleep
            or last_push_wall_ts == 0.0
            or (now_wall - last_push_wall_ts) >= cfg["heartbeat_push_interval"]
        )

        try:
            pulled_ok, pushed_ok = check_once(
                cfg,
                dry_run=False,
                sync_client=sync_client,
                pull_remote=pending_pull,
                force_push=need_heartbeat_push,
            )
            if pulled_ok:
                pending_pull = False
            if pushed_ok:
                last_push_wall_ts = time.time()
        except Exception as exc:
            log.exception("Check cycle failed: %s", exc)

        last_wall_ts = time.time()

        # Sleep in 1s chunks so SIGTERM/SIGINT exits promptly
        deadline = time.monotonic() + cfg["poll_interval"]
        while not stop_requested and time.monotonic() < deadline:
            time.sleep(min(1.0, max(0.1, deadline - time.monotonic())))

    if sync_client:
        notified, _, _ = load_state()
        payload = save_state(notified, mac_heartbeat_at=None)
        sync_client.push_state(payload)
        log.info("Cleared Mac heartbeat on GitHub bot-state so cloud monitor takes over.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
