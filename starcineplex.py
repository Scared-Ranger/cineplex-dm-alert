"""Fetcher and parser for Star Cineplex branch showtimes."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import gzip
import json
import logging
import re
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://starcineplex.com"
API_BASE_URL = "https://api.kichole.com"
DHAKA_TZ = timezone(timedelta(hours=6))

NEXT_F_STRING_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

log = logging.getLogger("telibot")


@dataclass(frozen=True)
class ShowInfo:
    show_id: str
    movie_id: str
    movie_title: str
    movie_slug: str
    poster_url: Optional[str]
    venue_name: str
    venue_address: str
    hall_id: str
    hall_name: str
    hall_tier: Optional[str]
    date: str
    time: str
    format: str
    status: str
    available_seats: int
    total_seats: int
    cutoff_minutes: int
    booking_url: str

    @property
    def show_datetime(self) -> datetime:
        dt = datetime.strptime(f"{self.date} {self.time}", "%Y-%m-%d %H:%M")
        return dt.replace(tzinfo=DHAKA_TZ)

    def is_bookable(self, now: Optional[datetime] = None) -> bool:
        if self.status != "Selling" or self.available_seats <= 0:
            return False
        current = now or datetime.now(DHAKA_TZ)
        cutoff_at = self.show_datetime - timedelta(minutes=max(0, self.cutoff_minutes))
        return current < cutoff_at

    @property
    def formatted_date(self) -> str:
        dt = datetime.strptime(self.date, "%Y-%m-%d")
        return dt.strftime("%d %b, %Y")

    @property
    def formatted_time(self) -> str:
        dt = datetime.strptime(self.time, "%H:%M")
        return dt.strftime("%I:%M %p")


def _http_get_bytes(url: str, headers: Dict[str, str], timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
        if encoding == "gzip":
            raw = gzip.decompress(raw)
        return raw


def _fetch_json(url: str, timeout: int = 20) -> Any:
    raw = _http_get_bytes(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/",
        },
        timeout=timeout,
    )
    return json.loads(raw.decode("utf-8"))


def fetch_branch_html(branch_slug: str, timeout: int = 20) -> str:
    url = f"{BASE_URL}/branches/{urllib.parse.quote(branch_slug)}"
    raw = _http_get_bytes(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip",
        },
        timeout=timeout,
    )
    return raw.decode("utf-8", errors="replace")


def _extract_initial_payload(html_text: str) -> dict:
    chunks = NEXT_F_STRING_RE.findall(html_text)
    if not chunks:
        raise ValueError("Could not find Next.js __next_f payload in page HTML.")

    decoded = "".join(json.loads(chunk) for chunk in chunks)
    for line in decoded.splitlines():
        if '"initial":' in line and '"venue":' in line:
            _, json_part = line.split(":", 1)
            payload = json.loads(json_part)
            if (
                isinstance(payload, list)
                and len(payload) >= 4
                and isinstance(payload[3], dict)
                and "initial" in payload[3]
            ):
                return payload[3]["initial"]

    raise ValueError("Could not locate branch initial JSON payload inside __next_f data.")


def _pick_localized(obj: Optional[dict], fallback: str = "") -> str:
    if not isinstance(obj, dict):
        return fallback
    return (obj.get("en") or obj.get("bn") or fallback).strip()


def _build_shows(
    venue: dict,
    halls: List[dict],
    movies: List[dict],
    raw_shows: List[dict],
) -> List[ShowInfo]:
    venue_name = _pick_localized(venue.get("name"), "Star Cineplex")
    venue_address = _pick_localized(venue.get("address"), "")

    halls_by_id: Dict[str, dict] = {
        h["id"]: h for h in halls if isinstance(h, dict) and h.get("id")
    }
    movies_by_id: Dict[str, dict] = {
        m["id"]: m for m in movies if isinstance(m, dict) and m.get("id")
    }

    shows: List[ShowInfo] = []
    for raw in raw_shows:
        if not isinstance(raw, dict):
            continue
        show_id = raw.get("id")
        movie_id = raw.get("movieId")
        hall_id = raw.get("hallId")
        if not show_id or not movie_id:
            continue

        movie = movies_by_id.get(movie_id) or {}
        hall = halls_by_id.get(hall_id) or {}

        shows.append(
            ShowInfo(
                show_id=show_id,
                movie_id=movie_id,
                movie_title=_pick_localized(movie.get("title"), "Unknown Movie"),
                movie_slug=movie.get("slug") or "",
                poster_url=movie.get("posterUrl") or None,
                venue_name=venue_name,
                venue_address=venue_address,
                hall_id=hall_id or "",
                hall_name=_pick_localized(hall.get("name"), "Hall"),
                hall_tier=hall.get("tier") or None,
                date=raw.get("date") or "",
                time=raw.get("time") or "",
                format=raw.get("format") or "",
                status=raw.get("status") or "",
                available_seats=int(raw.get("availableSeats") or 0),
                total_seats=int(raw.get("totalSeats") or 0),
                cutoff_minutes=int(raw.get("effectiveOnlineSalesCutoffMinutes") or 0),
                booking_url=f"{BASE_URL}/shows/{show_id}/seats",
            )
        )

    shows.sort(key=lambda s: (s.date, s.time, s.hall_name, s.movie_title))
    return shows


def parse_branch_shows(html_text: str) -> List[ShowInfo]:
    initial = _extract_initial_payload(html_text)
    return _build_shows(
        venue=initial.get("venue") or {},
        halls=initial.get("halls") or [],
        movies=initial.get("movies") or [],
        raw_shows=initial.get("shows") or [],
    )


def fetch_shows_from_api(
    branch_slug: str,
    now: Optional[datetime] = None,
    timeout: int = 20,
) -> List[ShowInfo]:
    venue = _fetch_json(
        f"{API_BASE_URL}/catalog/api/venues/{urllib.parse.quote(branch_slug)}",
        timeout=timeout,
    )
    if not isinstance(venue, dict) or not venue.get("id"):
        raise ValueError(f"Unexpected venue API response for slug={branch_slug!r}")

    venue_id = venue["id"]
    org_id = venue.get("ownerOrgId") or venue.get("orgId") or ""

    halls = _fetch_json(
        f"{API_BASE_URL}/catalog/api/halls?venueId={urllib.parse.quote(venue_id)}",
        timeout=timeout,
    )
    movies_url = f"{API_BASE_URL}/catalog/api/movies"
    if org_id:
        movies_url += f"?orgId={urllib.parse.quote(org_id)}"
    movies = _fetch_json(movies_url, timeout=timeout)

    raw_shows = _fetch_json(
        f"{API_BASE_URL}/inventory/api/shows?venueId={urllib.parse.quote(venue_id)}&status=Selling",
        timeout=timeout,
    )
    if not isinstance(halls, list) or not isinstance(movies, list) or not isinstance(raw_shows, list):
        raise ValueError("Unexpected list schema from Star Cineplex API.")

    today_str = (now or datetime.now(DHAKA_TZ)).strftime("%Y-%m-%d")
    upcoming_shows = [
        s for s in raw_shows if isinstance(s, dict) and (s.get("date") or "") >= today_str
    ]
    return _build_shows(venue=venue, halls=halls, movies=movies, raw_shows=upcoming_shows)


def fetch_branch_shows(
    branch_slug: str,
    now: Optional[datetime] = None,
    timeout: int = 20,
) -> List[ShowInfo]:
    try:
        return fetch_shows_from_api(branch_slug, now=now, timeout=timeout)
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError, json.JSONDecodeError) as exc:
        log.warning("Direct API fetch failed (%s); falling back to webpage HTML...", exc)
        html_text = fetch_branch_html(branch_slug, timeout=timeout)
        return parse_branch_shows(html_text)


def filter_shows(
    shows: List[ShowInfo],
    hall_name: str = "",
    movie_filter: str = "",
    only_bookable: bool = True,
    now: Optional[datetime] = None,
) -> List[ShowInfo]:
    hall_needle = hall_name.strip().lower()
    movie_needle = movie_filter.strip().lower()
    result: List[ShowInfo] = []

    for show in shows:
        if hall_needle:
            hall_val = show.hall_name.strip().lower()
            if hall_val != hall_needle and not re.search(rf"\b{re.escape(hall_needle)}\b", hall_val):
                continue
        if movie_needle:
            haystack = f"{show.movie_title} {show.movie_slug}".lower()
            if movie_needle not in haystack:
                continue
        if only_bookable and not show.is_bookable(now=now):
            continue
        result.append(show)

    return result
