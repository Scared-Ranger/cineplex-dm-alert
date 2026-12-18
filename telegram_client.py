"""Minimal Telegram Bot API client using Python standard library."""

import html
import json
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.request

from starcineplex import ShowInfo

TELEGRAM_API_BASE = "https://api.telegram.org"


class TelegramError(RuntimeError):
    """Raised when the Telegram Bot API returns an error."""


def _call_api(token: str, method: str, payload: Optional[Dict[str, Any]] = None, timeout: int = 20) -> Any:
    url = f"{TELEGRAM_API_BASE}/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise TelegramError(f"Telegram HTTP {exc.code} on {method}: {err_body}") from exc
    except urllib.error.URLError as exc:
        raise TelegramError(f"Telegram network error on {method}: {exc.reason}") from exc

    if not body.get("ok"):
        raise TelegramError(f"Telegram API error on {method}: {body}")
    return body.get("result")


def get_me(token: str) -> Dict[str, Any]:
    return _call_api(token, "getMe")


def get_updates(token: str, offset: Optional[int] = None, timeout: int = 25) -> List[Dict[str, Any]]:
    payload: Dict[str, Any] = {"timeout": timeout}
    if offset is not None:
        payload["offset"] = offset
    return _call_api(token, "getUpdates", payload, timeout=timeout + 10)


def send_message(
    token: str,
    chat_id: str,
    text: str,
    parse_mode: str = "HTML",
    disable_web_page_preview: bool = False,
) -> Dict[str, Any]:
    return _call_api(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": disable_web_page_preview,
        },
    )


def send_photo(
    token: str,
    chat_id: str,
    photo_url: str,
    caption: str,
    parse_mode: str = "HTML",
) -> Dict[str, Any]:
    return _call_api(
        token,
        "sendPhoto",
        {
            "chat_id": chat_id,
            "photo": photo_url,
            "caption": caption,
            "parse_mode": parse_mode,
        },
    )


def format_show_group_html(shows: List[ShowInfo]) -> str:
    """Format one or more shows (same movie, date, and hall) as HTML."""
    first = shows[0]
    movie_title = html.escape(first.movie_title)
    venue_name = html.escape(first.venue_name)
    date_str = html.escape(first.formatted_date)
    hall_label = first.hall_name
    if first.hall_tier and first.hall_tier.lower() not in hall_label.lower():
        hall_label = f"{hall_label} {first.hall_tier}"
    hall_label_esc = html.escape(hall_label)

    lines = [
        "🎬 <b>TICKETS AVAILABLE!</b>",
        "",
        f"🍿 <b>Movie:</b> <i>{movie_title}</i>",
        "",
        f"📍 {venue_name}",
        f"📅 {date_str} 👇",
    ]

    if len(shows) == 1:
        s = shows[0]
        seat_word = "seat" if s.available_seats == 1 else "seats"
        lines.append(f"🍿 <b>{hall_label_esc}</b> - {s.available_seats} {seat_word} Live")
        fmt = f" ({html.escape(s.format)})" if s.format else ""
        lines.append(
            f'  ▪️ {html.escape(s.formatted_time)}{fmt} '
            f'<a href="{html.escape(s.booking_url, quote=True)}">Book Now</a>'
        )
    else:
        lines.append(f"🍿 <b>{hall_label_esc}</b>")
        for s in shows:
            seat_word = "seat" if s.available_seats == 1 else "seats"
            fmt = f" ({html.escape(s.format)})" if s.format else ""
            lines.append(
                f'  ▪️ {html.escape(s.formatted_time)}{fmt} - {s.available_seats} {seat_word} '
                f'<a href="{html.escape(s.booking_url, quote=True)}">Book Now</a>'
            )

    return "\n".join(lines)


def notify_show_group(token: str, chat_id: str, shows: List[ShowInfo]) -> None:
    """Send a Telegram notification with poster photo when possible, falling back to text."""
    caption = format_show_group_html(shows)
    poster_url = shows[0].poster_url

    if poster_url and len(caption) <= 1024:
        try:
            send_photo(token, chat_id, poster_url, caption, parse_mode="HTML")
            return
        except TelegramError:
            # Fallback to text message if Telegram cannot fetch the remote image URL.
            pass

    send_message(token, chat_id, caption, parse_mode="HTML", disable_web_page_preview=False)
