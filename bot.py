#!/usr/bin/env python3
"""Star Cineplex ticket availability monitor & multi-subscriber Telegram notifier."""

import argparse
import base64
from collections import defaultdict
from datetime import datetime, timedelta
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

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

ALLOWED_UPDATES = ["message", "channel_post", "my_chat_member"]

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


def _normalize_state(data: Any, is_first_run: bool = False) -> Dict[str, Any]:
    if not isinstance(data, dict):
        data = {}
    notified = data.get("notified")
    subscribers = data.get("subscribers")
    last_update_id = data.get("last_update_id")
    hb = data.get("mac_heartbeat_at")

    return {
        "notified": notified if isinstance(notified, dict) else {},
        "subscribers": subscribers if isinstance(subscribers, dict) else {},
        "last_update_id": int(last_update_id) if isinstance(last_update_id, int) else None,
        "mac_heartbeat_at": hb if isinstance(hb, str) else None,
        "is_first_run": is_first_run,
    }


def load_state(state_path: Path = STATE_PATH) -> Dict[str, Any]:
    if not state_path.exists():
        return _normalize_state({}, is_first_run=True)
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return _normalize_state(data, is_first_run=False)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not read state.json (%s); starting fresh.", exc)
    return _normalize_state({}, is_first_run=True)


def serialize_state(
    notified: Dict[str, dict],
    subscribers: Optional[Dict[str, dict]] = None,
    last_update_id: Optional[int] = None,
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
    doc: Dict[str, Any] = {"notified": pruned}
    if subscribers:
        doc["subscribers"] = subscribers
    if last_update_id is not None:
        doc["last_update_id"] = last_update_id
    if mac_heartbeat_at:
        doc["mac_heartbeat_at"] = mac_heartbeat_at
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def save_state(
    notified: Dict[str, dict],
    subscribers: Optional[Dict[str, dict]] = None,
    last_update_id: Optional[int] = None,
    state_path: Path = STATE_PATH,
    mac_heartbeat_at: Optional[str] = None,
    now: Optional[datetime] = None,
) -> str:
    payload = serialize_state(
        notified,
        subscribers=subscribers,
        last_update_id=last_update_id,
        mac_heartbeat_at=mac_heartbeat_at,
        now=now,
    )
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
        "port": int(os.environ["PORT"]) if os.environ.get("PORT", "").strip().isdigit() else None,
        "deploy_key_b64": os.environ.get("DEPLOY_KEY_B64", "").strip(),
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
    if not DEPLOY_KEY_PATH.exists() and cfg.get("deploy_key_b64"):
        try:
            key_bytes = base64.b64decode(cfg["deploy_key_b64"])
            DEPLOY_KEY_PATH.write_bytes(key_bytes)
            os.chmod(DEPLOY_KEY_PATH, 0o600)
        except Exception as exc:
            log.warning("Could not decode DEPLOY_KEY_B64: %s", exc)
    key_path = DEPLOY_KEY_PATH if DEPLOY_KEY_PATH.exists() else None
    return StateSyncClient(
        repo_dir=STATE_REPO_DIR,
        remote_url=cfg["state_remote_url"],
        deploy_key_path=key_path,
    )


def _start_health_server(
    port: int,
    cfg: dict,
    bookable_cache: Dict[str, List[ShowInfo]],
) -> ThreadingHTTPServer:
    """Start a lightweight HTTP health server so Render/cron-job.org can keep the worker awake."""

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.split("?", 1)[0] not in ("/", "/health", "/healthz"):
                self.send_response(404)
                self.end_headers()
                return
            state = load_state()
            body = json.dumps(
                {
                    "status": "ok",
                    "branch": cfg["branch_slug"],
                    "hall": cfg["hall_name"] or "ALL",
                    "bookable_shows": len(bookable_cache.get("shows") or []),
                    "subscribers": len(state["subscribers"]),
                    "timestamp": datetime.now(DHAKA_TZ).isoformat(),
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self) -> None:
            if self.path.split("?", 1)[0] not in ("/", "/health", "/healthz"):
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, name="health-http", daemon=True)
    thread.start()
    log.info("Health HTTP server listening on 0.0.0.0:%d", port)
    return server


def _chat_label(chat: dict) -> str:
    title = (chat.get("title") or "").strip()
    if title:
        return title
    first = (chat.get("first_name") or "").strip()
    last = (chat.get("last_name") or "").strip()
    full = f"{first} {last}".strip()
    username = (chat.get("username") or "").strip()
    if full and username:
        return f"{full} (@{username})"
    return full or (f"@{username}" if username else str(chat.get("id") or "Unknown"))


def _ensure_admin_subscriber(subscribers: Dict[str, dict], admin_chat_id: str, now: datetime) -> None:
    if admin_chat_id and admin_chat_id not in subscribers:
        subscribers[admin_chat_id] = {
            "label": "Owner",
            "type": "private",
            "added_at": now.isoformat(),
        }


def _format_status_summary_html(cfg: dict, bookable_shows: List[ShowInfo]) -> str:
    hall_label = cfg["hall_name"] or "All Halls"
    if not bookable_shows:
        return (
            f"🎬 No tickets currently available for <b>{html.escape(cfg['branch_slug'])}</b> "
            f"(<b>{html.escape(hall_label)}</b>).\n"
            "You'll get an instant alert as soon as tickets open!"
        )

    groups = group_shows(bookable_shows)
    lines = [
        f"🎟 <b>Currently Available — {html.escape(bookable_shows[0].venue_name)} ({html.escape(hall_label)})</b>",
        "",
    ]
    for grp in groups:
        first = grp[0]
        lines.append(f"🍿 <b>{html.escape(first.movie_title)}</b> — {html.escape(first.formatted_date)}")
        for s in grp:
            seat_word = "seat" if s.available_seats == 1 else "seats"
            fmt = f" ({html.escape(s.format)})" if s.format else ""
            lines.append(
                f'  ▪️ {html.escape(s.formatted_time)}{fmt} - {s.available_seats} {seat_word} '
                f'<a href="{html.escape(s.booking_url, quote=True)}">Book Now</a>'
            )
        lines.append("")
    return "\n".join(lines).strip()


def _send_welcome_and_live_shows(
    cfg: dict,
    chat_id: str,
    bookable_shows: List[ShowInfo],
) -> None:
    hall_label = cfg["hall_name"] or "All Halls"
    welcome = (
        "✅ <b>Subscribed to Star Cineplex Ticket Alerts!</b>\n"
        f"📍 Branch: <b>{html.escape(cfg['branch_slug'])}</b> | Hall: <b>{html.escape(hall_label)}</b>\n\n"
        "You will automatically receive alerts here as soon as new tickets open.\n"
        "Commands: /status (check live tickets) • /stop (unsubscribe)"
    )
    send_message(cfg["token"], chat_id, welcome)

    groups = group_shows(bookable_shows)
    if groups:
        for grp in groups[:4]:
            notify_show_group(cfg["token"], chat_id, grp)
        if len(groups) > 4:
            send_message(cfg["token"], chat_id, _format_status_summary_html(cfg, bookable_shows))


def process_telegram_updates(
    cfg: dict,
    subscribers: Dict[str, dict],
    last_update_id: Optional[int],
    bookable_shows: List[ShowInfo],
    now: datetime,
) -> Optional[int]:
    """Poll new Telegram updates, update `subscribers` in-place, and return new `last_update_id`."""
    offset = last_update_id + 1 if last_update_id is not None else None
    try:
        updates = get_updates(
            cfg["token"],
            offset=offset,
            timeout=0,
            allowed_updates=ALLOWED_UPDATES,
        )
    except TelegramError as exc:
        log.warning("Could not fetch Telegram updates: %s", exc)
        return last_update_id

    if not updates:
        return last_update_id

    admin_id = cfg["chat_id"]
    newly_added_labels: List[str] = []
    max_update_id = last_update_id
    now_epoch = int(time.time())

    for upd in updates:
        uid = upd.get("update_id")
        if isinstance(uid, int):
            max_update_id = uid if max_update_id is None else max(max_update_id, uid)

        mcm = upd.get("my_chat_member")
        if isinstance(mcm, dict):
            chat = mcm.get("chat") or {}
            cid = str(chat.get("id") or "")
            if not cid:
                continue
            status = ((mcm.get("new_chat_member") or {}).get("status") or "").lower()
            label = _chat_label(chat)
            ctype = str(chat.get("type") or "group")
            if status in ("member", "administrator"):
                is_new = cid not in subscribers
                subscribers[cid] = {
                    "label": label,
                    "type": ctype,
                    "added_at": now.isoformat(),
                }
                if is_new:
                    log.info("Subscribed chat %s (%s, %s)", cid, label, ctype)
                    if cid != admin_id:
                        newly_added_labels.append(label)
                    try:
                        _send_welcome_and_live_shows(cfg, cid, bookable_shows)
                    except TelegramError as exc:
                        log.warning("Could not send welcome to %s (%s): %s", cid, label, exc)
            elif status in ("left", "kicked") and cid != admin_id:
                if subscribers.pop(cid, None) is not None:
                    log.info("Unsubscribed removed chat %s (%s)", cid, label)
            continue

        msg = upd.get("message") or upd.get("channel_post")
        if not isinstance(msg, dict) or "chat" not in msg:
            continue

        chat = msg["chat"]
        cid = str(chat.get("id") or "")
        if not cid:
            continue
        ctype = str(chat.get("type") or "private")
        label = _chat_label(chat)
        text = (msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        msg_age = now_epoch - int(msg.get("date") or now_epoch)
        has_invite = isinstance(msg.get("write_access_allowed"), dict)

        if has_invite or cmd == "/start":
            is_new = cid not in subscribers
            subscribers[cid] = {
                "label": label,
                "type": ctype,
                "added_at": subscribers.get(cid, {}).get("added_at") or now.isoformat(),
            }
            if is_new:
                log.info("Subscribed %s (%s, %s)", cid, label, ctype)
                if cid != admin_id:
                    newly_added_labels.append(label)
                try:
                    _send_welcome_and_live_shows(cfg, cid, bookable_shows)
                except TelegramError as exc:
                    log.warning("Could not send welcome to %s (%s): %s", cid, label, exc)
            elif cmd == "/start" and msg_age <= 600:
                try:
                    send_message(
                        cfg["token"],
                        cid,
                        "✅ You are already subscribed to Star Cineplex ticket alerts.\n"
                        "Send /status to check current live tickets or /stop to unsubscribe.",
                    )
                except TelegramError as exc:
                    log.warning("Could not reply to /start from %s: %s", cid, exc)

        elif cmd in ("/stop", "/unsubscribe"):
            if cid == admin_id:
                try:
                    send_message(
                        cfg["token"],
                        cid,
                        "ℹ️ Owner chat remains active. Send /subscribers to manage other subscribers.",
                    )
                except TelegramError:
                    pass
            elif subscribers.pop(cid, None) is not None:
                log.info("Unsubscribed %s (%s) by request.", cid, label)
                try:
                    send_message(
                        cfg["token"],
                        cid,
                        "🔕 Unsubscribed from Star Cineplex ticket alerts. Send /start anytime to rejoin.",
                    )
                except TelegramError:
                    pass

        elif cmd in ("/status", "/tickets", "/shows"):
            if msg_age <= 600:
                try:
                    send_message(
                        cfg["token"],
                        cid,
                        _format_status_summary_html(cfg, bookable_shows),
                        disable_web_page_preview=True,
                    )
                except TelegramError as exc:
                    log.warning("Could not reply to /status from %s: %s", cid, exc)

        elif cmd == "/subscribers" and cid == admin_id and msg_age <= 600:
            lines = [f"👥 <b>Active Subscribers ({len(subscribers)}):</b>"]
            for idx, (sub_id, meta) in enumerate(subscribers.items(), start=1):
                sub_label = html.escape(str(meta.get("label") or sub_id))
                tag = " (owner)" if sub_id == admin_id else ""
                lines.append(f"{idx}. {sub_label} — <code>{html.escape(sub_id)}</code>{tag}")
            lines.append("\nRemove someone with: <code>/remove &lt;chat_id&gt;</code>")
            try:
                send_message(cfg["token"], cid, "\n".join(lines))
            except TelegramError as exc:
                log.warning("Could not send /subscribers list: %s", exc)

        elif cmd == "/remove" and cid == admin_id and msg_age <= 600:
            parts = text.split(maxsplit=1)
            target_id = parts[1].strip() if len(parts) > 1 else ""
            if not target_id or target_id == admin_id:
                msg_text = "Usage: <code>/remove &lt;chat_id&gt;</code> (cannot remove owner)."
            elif target_id in subscribers:
                removed = subscribers.pop(target_id)
                msg_text = f"🗑 Removed subscriber: {html.escape(str(removed.get('label') or target_id))}"
                log.info("Owner removed subscriber %s", target_id)
            else:
                msg_text = f"Subscriber <code>{html.escape(target_id)}</code> not found."
            try:
                send_message(cfg["token"], cid, msg_text)
            except TelegramError:
                pass

        elif text and ctype == "private" and cid not in subscribers and msg_age <= 600:
            try:
                send_message(
                    cfg["token"],
                    cid,
                    "Send /start to subscribe to Star Cineplex ticket alerts, or /status to view open shows.",
                )
            except TelegramError:
                pass

    if newly_added_labels and admin_id:
        joined = ", ".join(html.escape(x) for x in newly_added_labels)
        try:
            send_message(
                cfg["token"],
                admin_id,
                f"👥 <b>Added {len(newly_added_labels)} subscriber(s):</b> {joined}\n"
                f"Total active subscribers: <b>{len(subscribers)}</b> (send /subscribers to view).",
            )
        except TelegramError as exc:
            log.warning("Could not notify owner of new subscribers: %s", exc)

    return max_update_id


def broadcast_show_group(
    cfg: dict,
    subscribers: Dict[str, dict],
    grp: List[ShowInfo],
) -> Tuple[int, bool]:
    """Send a show group alert to all active subscribers.

    Returns `(delivered_count, subscribers_modified)`.
    """
    delivered = 0
    subscribers_modified = False
    photo_file_id: Optional[str] = None

    for cid in list(subscribers.keys()):
        try:
            photo_file_id = notify_show_group(
                cfg["token"],
                cid,
                grp,
                photo_file_id=photo_file_id,
            )
            delivered += 1
        except TelegramError as exc:
            if exc.is_permanent_delivery_error and cid != cfg["chat_id"]:
                removed = subscribers.pop(cid, None)
                subscribers_modified = True
                log.info(
                    "Removed unreachable subscriber %s (%s): %s",
                    cid,
                    (removed or {}).get("label") or cid,
                    exc,
                )
            else:
                log.error("Failed to send Telegram alert to %s: %s", cid, exc)

    return delivered, subscribers_modified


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


def poll_commands_once(
    cfg: dict,
    sync_client: Optional[StateSyncClient],
    bookable_shows: List[ShowInfo],
) -> None:
    """Fast-poll Telegram commands between Star Cineplex checks."""
    now = datetime.now(DHAKA_TZ)
    state = load_state()
    notified: Dict[str, dict] = state["notified"]
    subscribers: Dict[str, dict] = state["subscribers"]
    last_update_id: Optional[int] = state["last_update_id"]
    mac_hb: Optional[str] = state["mac_heartbeat_at"]

    prev_subs = json.dumps(subscribers, sort_keys=True)
    prev_uid = last_update_id

    _ensure_admin_subscriber(subscribers, cfg["chat_id"], now)
    new_uid = process_telegram_updates(cfg, subscribers, last_update_id, bookable_shows, now)

    subs_changed = json.dumps(subscribers, sort_keys=True) != prev_subs
    uid_changed = new_uid != prev_uid
    if not subs_changed and not uid_changed:
        return

    payload = save_state(
        notified,
        subscribers=subscribers,
        last_update_id=new_uid,
        mac_heartbeat_at=mac_hb,
        now=now,
    )
    if sync_client and subs_changed:
        sync_client.push_state(payload)


def check_once(
    cfg: dict,
    dry_run: bool = False,
    sync_client: Optional[StateSyncClient] = None,
    pull_remote: bool = False,
    force_push: bool = False,
    send_heartbeat: bool = True,
    bookable_cache: Optional[Dict[str, List[ShowInfo]]] = None,
) -> Tuple[bool, bool]:
    """Run one ticket check cycle. Returns `(pulled_ok, pushed_ok)`."""
    now = datetime.now(DHAKA_TZ)

    if not dry_run and cfg["skip_if_mac_active"]:
        local_state = load_state()
        age = _is_mac_heartbeat_fresh(local_state["mac_heartbeat_at"], cfg["mac_heartbeat_ttl"], now)
        if age is not None:
            log.info("Mac monitor is active (heartbeat %ds ago); skipping cloud check.", age)
            return True, False

    pulled_ok = not (not dry_run and sync_client and pull_remote)
    if not dry_run and sync_client and pull_remote:
        try:
            remote = sync_client.pull_state()
            pulled_ok = True
        except Exception as exc:
            log.warning("Remote state pull failed (%s); retrying in 5s...", exc)
            time.sleep(5)
            try:
                remote = sync_client.pull_state()
                pulled_ok = True
            except Exception as retry_exc:
                log.warning("Remote state pull retry failed (%s); using local state for now.", retry_exc)
                remote = None
        if remote is not None:
            norm = _normalize_state(remote, is_first_run=False)
            save_state(
                norm["notified"],
                subscribers=norm["subscribers"],
                last_update_id=norm["last_update_id"],
                mac_heartbeat_at=norm["mac_heartbeat_at"],
                now=now,
            )
            log.info(
                "Synced %d show(s) and %d subscriber(s) from GitHub bot-state branch.",
                len(norm["notified"]),
                len(norm["subscribers"]),
            )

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
    if bookable_cache is not None:
        bookable_cache["shows"] = bookable_shows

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

    state = load_state()
    notified: Dict[str, dict] = state["notified"]
    subscribers: Dict[str, dict] = state["subscribers"]
    last_update_id: Optional[int] = state["last_update_id"]
    is_first_run: bool = state["is_first_run"]

    prev_snapshot = json.dumps(
        {
            "notified": notified,
            "subscribers": subscribers,
            "last_update_id": last_update_id,
        },
        sort_keys=True,
    )

    _ensure_admin_subscriber(subscribers, cfg["chat_id"], now)
    last_update_id = process_telegram_updates(cfg, subscribers, last_update_id, bookable_shows, now)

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
        payload = save_state(
            notified,
            subscribers=subscribers,
            last_update_id=last_update_id,
            mac_heartbeat_at=heartbeat_value,
            now=now,
        )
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
            "Checked %s (%s): %d bookable show(s), 0 new (%d subscriber(s)).",
            cfg["branch_slug"],
            cfg["hall_name"] or "ALL",
            len(bookable_shows),
            len(subscribers),
        )
    else:
        groups = group_shows(new_shows)
        for grp in groups:
            delivered, _ = broadcast_show_group(cfg, subscribers, grp)
            if delivered == 0 and subscribers:
                continue

            for s in grp:
                notified[s.show_id] = {
                    "movie": s.movie_title,
                    "date": s.date,
                    "time": s.time,
                    "notified_at": now.isoformat(),
                }
            log.info(
                "Sent alert: %s | %s | %d showtime(s) -> %d subscriber(s)",
                grp[0].movie_title,
                grp[0].date,
                len(grp),
                delivered,
            )

    current_snapshot = json.dumps(
        {
            "notified": notified,
            "subscribers": subscribers,
            "last_update_id": last_update_id,
        },
        sort_keys=True,
    )
    state_changed = current_snapshot != prev_snapshot
    payload = save_state(
        notified,
        subscribers=subscribers,
        last_update_id=last_update_id,
        mac_heartbeat_at=heartbeat_value,
        now=now,
    )

    if sync_client and (state_changed or force_push):
        return pulled_ok, sync_client.push_state(payload)
    return pulled_ok, False


def main() -> int:
    parser = argparse.ArgumentParser(description="Star Cineplex Telegram Ticket Notifier")
    parser.add_argument("--dry-run", action="store_true", help="Print live matching alerts without sending")
    parser.add_argument("--get-chat-id", action="store_true", help="Discover your Telegram chat ID and save to .env")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit")
    parser.add_argument("--web", action="store_true", help="Run HTTP health server on PORT (default 8080)")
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
    bookable_cache: Dict[str, List[ShowInfo]] = {"shows": []}

    web_port = cfg["port"] if cfg["port"] is not None else (8080 if args.web else None)
    health_server = _start_health_server(web_port, cfg, bookable_cache) if web_port else None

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
                bookable_cache=bookable_cache,
            )
            if pulled_ok:
                pending_pull = False
            if pushed_ok:
                last_push_wall_ts = time.time()
        except Exception as exc:
            log.exception("Check cycle failed: %s", exc)

        last_wall_ts = time.time()

        # Sleep in 1s chunks for prompt shutdown, and fast-poll Telegram commands every 3s
        deadline = time.monotonic() + cfg["poll_interval"]
        last_cmd_poll = time.monotonic()
        while not stop_requested and time.monotonic() < deadline:
            if (time.monotonic() - last_cmd_poll) >= 3.0:
                last_cmd_poll = time.monotonic()
                try:
                    poll_commands_once(cfg, sync_client, bookable_cache["shows"])
                except Exception as exc:
                    log.warning("Fast command poll error: %s", exc)
            time.sleep(min(1.0, max(0.1, deadline - time.monotonic())))

    if health_server:
        health_server.shutdown()
        health_server.server_close()

    if sync_client:
        state = load_state()
        payload = save_state(
            state["notified"],
            subscribers=state["subscribers"],
            last_update_id=state["last_update_id"],
            mac_heartbeat_at=None,
        )
        sync_client.push_state(payload)
        log.info("Cleared Mac heartbeat on GitHub bot-state so cloud monitor takes over.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
