"""Scrape Shlott upcoming bookings and write an iCalendar file."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://www.shlott.com"
UPCOMING_PATH = "/bookings/up-coming"
PENDING_PATH = "/bookings/pending"
DETAILS_PATH = "/ajax/get-booking-details/{booking_id}"
OUTPUT_DIR = Path("docs")
OUTPUT_FILE = "shlott.ics"
DATA_DIR = Path("data")
STATE_FILE = DATA_DIR / "ical_sequence.json"
GEOCODE_CACHE = DATA_DIR / "geocode.json"
LEGACY_STATE_FILE = OUTPUT_DIR / ".ical_sequence.json"
LEGACY_GEOCODE_CACHE = OUTPUT_DIR / ".geocode.json"
TIMEZONE = "Europe/London"
TZ = ZoneInfo(TIMEZONE)
REQUEST_TIMEOUT = 20
REQUEST_RETRIES = 3
INITIAL_RETRY_DELAY = 1
RETRY_MULTIPLIER = 2
ICAL_LINE_LENGTH = 75
ICAL_NEWLINE = "\r\n"
USER_AGENT = "ShlottCalendarScraper/1.0 (calendar automation)"

RESOURCE_RE = re.compile(r"-\s*(.+?)\s*\(([^)]+)\)\s*$")
FROM_UNTIL_RE = re.compile(
    r"From\s+(.+?)\s+Until\s+(.+)",
    re.IGNORECASE | re.DOTALL,
)


def github_pages_url() -> str:
    explicit = os.environ.get("CALENDAR_SITE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    owner, _, name = repo.partition("/")
    if owner and name:
        return f"https://{owner}.github.io/{name}"
    return ""


CREATED_BY_RE = re.compile(
    r"^(?:Created By\s+)?(.+?)\s+at\s+(\d{1,2}/\d{1,2}/\d{4}(?:\s+\d{1,2}:\d{2}(?:\s*[ap]m)?)?)\s*$",
    re.IGNORECASE,
)
PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
CONFIG_PATH = Path(os.environ.get("SHLOTT_CONFIG", "config.toml"))

DEFAULT_CONFIG: Dict[str, Any] = {
    "calendar_name": "{group_name} Bookings",
    "calendar_color": "#269dd9",
    "title_templates": [
        "{aircraft} · {reason} with {instructors}",
        "{aircraft} · {reason}",
        "{reason} with {instructors}",
        "{reason}",
    ],
    "pending_prefix": "Pending: ",
    "opening_templates": [
        "{reason} in {aircraft} with {instructors}",
        "{reason} in {aircraft}",
        "{reason} with {instructors}",
        "{reason} for {booked_for}",
        "{reason}",
    ],
    "location_templates": [
        "{group_name}, {address}",
        "{address}",
        "{group_name}, {group_place}",
        "{group_name}",
        "Shlott",
    ],
    "geocode": True,
    "geocode_query": "",
    "geocode_fallbacks": [],
    "created_templates": [
        "Created by {created_by} on {created_at}",
        "Created by {created_by}",
        "Booked on {created_at}",
    ],
    "other_line": "{kind}: {name}",
    "skip_duplicate_notes": True,
    "description_lines": [
        "{opening}",
        "{location}",
        "When: {when} ({duration})",
        "",
        "Booked for: {booked_for}",
        "Aircraft: {aircraft}",
        "Instructor: {instructors}",
        "{extras}",
        "Reason: {reason}",
        "Notes: {notes}",
        "",
        "{created}",
        "",
        "Open in Shlott: {url}",
    ],
}


class _BlankMissing(dict):
    def __missing__(self, key: str) -> str:
        return ""


def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    if not path.is_file():
        logging.info("Missing %s. Using default title and description templates", path)
        return config
    with path.open("rb") as fh:
        loaded = tomllib.load(fh)
    config.update({key: value for key, value in loaded.items() if value is not None})
    logging.info("Loaded event templates from %s", path)
    return config


def _placeholders(template: str) -> List[str]:
    return PLACEHOLDER_RE.findall(template)


def _filled(template: str, values: Mapping[str, str]) -> bool:
    return all(str(values.get(key, "")).strip() for key in _placeholders(template))


def render_first(templates: Iterable[str], values: Mapping[str, str], fallback: str = "") -> str:
    options = [item for item in templates if isinstance(item, str)]
    for template in options:
        if _filled(template, values):
            return template.format_map(_BlankMissing(values)).strip()
    if options:
        return options[-1].format_map(_BlankMissing(values)).strip()
    return fallback


def render_description(lines: Iterable[str], values: Mapping[str, str]) -> str:
    rendered: List[str] = []
    for line in lines:
        if line == "":
            rendered.append("")
            continue
        if not _filled(line, values):
            continue
        rendered.append(line.format_map(_BlankMissing(values)))
    text = "\n".join(rendered)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _legal_name_stripped(name: str) -> str:
    cleaned = re.sub(r",?\s*\b(ltd|limited|llc|inc|plc)\b\.?\s*$", "", name, flags=re.I)
    return cleaned.strip(" ,")


def geocode_queries(group_name: str) -> List[str]:
    cfg = current_config()
    queries: List[str] = []
    explicit = str(cfg.get("geocode_query") or "").strip()
    if explicit:
        queries.append(explicit)
    stripped = _legal_name_stripped(group_name)
    for candidate in (group_name.strip(), stripped):
        if candidate and candidate not in queries:
            queries.append(candidate)
    token = stripped.split(",")[0].split()[0] if stripped else ""
    if token and len(token) > 3:
        for extra in (f"{token} Airfield", f"{token}, Cornwall, United Kingdom"):
            if extra not in queries:
                queries.append(extra)
    for fallback in cfg.get("geocode_fallbacks") or []:
        text = str(fallback).strip()
        if text and text not in queries:
            queries.append(text)
    return queries


def _load_geocode_cache() -> Dict[str, Any]:
    path = GEOCODE_CACHE if GEOCODE_CACHE.is_file() else LEGACY_GEOCODE_CACHE
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _save_geocode_cache(payload: Dict[str, Any]) -> None:
    write_atomic(GEOCODE_CACHE, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _nominatim_search(query: str) -> Optional[Dict[str, str]]:
    response = requests.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": query, "format": "jsonv2", "limit": 1, "addressdetails": 1},
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en"},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    rows = response.json()
    if not rows:
        return None
    hit = rows[0]
    address = (hit.get("display_name") or "").strip()
    lat = str(hit.get("lat") or "").strip()
    lon = str(hit.get("lon") or "").strip()
    if not address or not lat or not lon:
        return None
    details = hit.get("address") or {}
    return {
        "query": query,
        "source": "nominatim",
        "name": (hit.get("name") or details.get("aeroway") or "").strip(),
        "address": address,
        "postcode": str(details.get("postcode") or "").strip(),
        "lat": lat,
        "lon": lon,
    }


def _open_meteo_search(query: str) -> Optional[Dict[str, str]]:
    response = requests.get(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": query, "count": 5, "language": "en", "format": "json"},
        headers={"User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    results = (response.json() or {}).get("results") or []
    if not results:
        return None
    hit = next((row for row in results if row.get("feature_code") == "AIRF"), results[0])
    lat = hit.get("latitude")
    lon = hit.get("longitude")
    if lat is None or lon is None:
        return None
    parts = [
        hit.get("name") or query,
        hit.get("admin2") or "",
        hit.get("admin1") or "",
        hit.get("country") or "",
    ]
    address = ", ".join(part for part in parts if part)
    return {
        "query": query,
        "source": "open-meteo",
        "name": str(hit.get("name") or "").strip(),
        "address": address,
        "postcode": "",
        "lat": f"{float(lat):.7f}",
        "lon": f"{float(lon):.7f}",
    }


def resolve_group_location(group_name: str) -> Optional[Dict[str, str]]:
    cfg = current_config()
    if not cfg.get("geocode", True):
        return None
    queries = geocode_queries(group_name)
    cache = _load_geocode_cache()
    cache_key = json.dumps({"group": group_name, "queries": queries}, sort_keys=True)
    cached = cache.get("result") if cache.get("key") == cache_key else None
    if cached and cached.get("lat") and cached.get("lon"):
        logging.info("Using cached geocode for %s", cached.get("query") or group_name)
        return cached

    last_exc: Optional[Exception] = None
    for index, query in enumerate(queries):
        if index:
            time.sleep(1)
        try:
            hit = _nominatim_search(query)
        except requests.RequestException as exc:
            last_exc = exc
            logging.warning("Nominatim lookup failed for %r: %s", query, exc)
            hit = None
        if hit:
            logging.info("Geocoded %r via Nominatim → %s", query, hit["address"])
            _save_geocode_cache({"key": cache_key, "result": hit})
            return hit
        logging.info("Nominatim had no match for %r", query)

    token = _legal_name_stripped(group_name).split(",")[0].split()[0] if group_name else ""
    fallback_names = [query for query in queries if query] + ([token] if token else [])
    for query in fallback_names:
        try:
            hit = _open_meteo_search(query)
        except requests.RequestException as exc:
            last_exc = exc
            logging.warning("Open-Meteo lookup failed for %r: %s", query, exc)
            continue
        if hit:
            logging.info("Geocoded %r via Open-Meteo → %s", query, hit["address"])
            _save_geocode_cache({"key": cache_key, "result": hit})
            return hit
    if last_exc:
        logging.warning("No geocode result (%s)", last_exc)
    else:
        logging.warning("No geocode result")
    return None


def apply_place(booking: Booking, place: Optional[Mapping[str, str]]) -> None:
    if not place:
        return
    booking.address = str(place.get("address") or "").strip()
    booking.geo_name = str(place.get("name") or "").strip()
    booking.postcode = str(place.get("postcode") or "").strip()
    booking.lat = str(place.get("lat") or "").strip()
    booking.lon = str(place.get("lon") or "").strip()
    if not booking.group_place and booking.geo_name:
        booking.group_place = booking.geo_name


@dataclass
class Booking:
    booking_id: str
    start: datetime
    end: datetime
    booked_by: str = ""
    booked_at: Optional[datetime] = None
    reason: str = ""
    booked_for: str = ""
    resources: List[str] = field(default_factory=list)
    people: List[str] = field(default_factory=list)
    notes: str = ""
    group_name: str = ""
    group_place: str = ""
    address: str = ""
    geo_name: str = ""
    postcode: str = ""
    lat: str = ""
    lon: str = ""
    status: str = "CONFIRMED"
    created_by: str = ""
    created_at: Optional[datetime] = None
    pending: bool = False

    @property
    def aircraft(self) -> List[str]:
        return [name for name, kind in self._typed if "aircraft" in kind.lower()]

    @property
    def instructors(self) -> List[str]:
        return [name for name, kind in self._typed if "instructor" in kind.lower()]

    @property
    def other_people(self) -> List[tuple[str, str]]:
        return [
            (name, kind)
            for name, kind in self._typed
            if "aircraft" not in kind.lower() and "instructor" not in kind.lower()
        ]

    @property
    def _typed(self) -> List[tuple[str, str]]:
        typed: List[tuple[str, str]] = []
        seen = set()
        for item in self.resources + self.people:
            label = item if item.startswith("-") else f"- {item}"
            match = RESOURCE_RE.search(label)
            if match:
                pair = (match.group(1).strip(), match.group(2).strip())
            else:
                pair = (item.lstrip("- ").strip(), "Resource")
            if pair in seen or not pair[0]:
                continue
            seen.add(pair)
            typed.append(pair)
        return typed

    def duration_label(self) -> str:
        minutes = max(0, int((self.end - self.start).total_seconds() // 60))
        hours, mins = divmod(minutes, 60)
        if hours and mins:
            return f"{hours}h {mins:02d}m"
        if hours == 1:
            return "1 hour"
        if hours:
            return f"{hours} hours"
        return f"{mins} minutes"

    def when_label(self) -> str:
        start = self.start.astimezone(TZ)
        end = self.end.astimezone(TZ)
        start_fmt = start.strftime("%A %-d %B %Y, %H:%M")
        if start.date() == end.date():
            return f"{start_fmt}–{end.strftime('%H:%M')}"
        return f"{start_fmt} → {end.strftime('%A %-d %B %Y, %H:%M')}"

    def fields(self) -> Dict[str, str]:
        cfg = current_config()
        notes = self.notes.strip()
        booked_for = self.booked_for.strip()
        booked_by = self.booked_by.strip()
        if cfg.get("skip_duplicate_notes", True) and notes.casefold() in {
            booked_for.casefold(),
            booked_by.casefold(),
        }:
            notes = ""
        created_at = ""
        stamp = self.created_at or self.booked_at
        if stamp:
            created_at = stamp.astimezone(TZ).strftime("%-d %B %Y at %H:%M")
        extras = "\n".join(
            str(cfg.get("other_line", "{kind}: {name}")).format(kind=kind, name=name)
            for name, kind in self.other_people
        )
        values: Dict[str, str] = {
            "aircraft": ", ".join(self.aircraft),
            "instructors": ", ".join(self.instructors),
            "extras": extras,
            "reason": self.reason.strip() or "Booking",
            "booked_for": booked_for,
            "booked_by": booked_by,
            "group_name": self.group_name.strip(),
            "group_place": self.group_place.strip(),
            "address": self.address.strip(),
            "geo_name": self.geo_name.strip(),
            "postcode": self.postcode.strip(),
            "lat": self.lat.strip(),
            "lon": self.lon.strip(),
            "when": self.when_label(),
            "duration": self.duration_label(),
            "notes": notes,
            "url": f"{BASE_URL}/bookings/{self.booking_id}/edit",
            "created_by": self.created_by.strip() or booked_by,
            "created_at": created_at,
        }
        values["location"] = render_first(cfg.get("location_templates") or [], values, "Shlott")
        values["opening"] = render_first(
            cfg.get("opening_templates") or [], values, values["reason"]
        )
        values["created"] = render_first(cfg.get("created_templates") or [], values)
        values["title"] = render_first(cfg.get("title_templates") or [], values, values["reason"])
        return values

    def summary(self) -> str:
        cfg = current_config()
        values = self.fields()
        title = values["title"]
        if self.pending:
            prefix = str(cfg.get("pending_prefix", "Pending: "))
            if "{title}" in prefix:
                return prefix.format_map(_BlankMissing(values))
            return f"{prefix}{title}"
        return title

    def location(self) -> str:
        return self.fields()["location"] or "Shlott"

    def categories(self) -> str:
        return (self.reason or "Booking").replace(",", " ")

    def description(self) -> str:
        cfg = current_config()
        return render_description(cfg.get("description_lines") or [], self.fields())

    def fingerprint(self) -> str:
        return "|".join(
            [
                self.summary(),
                _fmt_utc(self.start),
                _fmt_utc(self.end),
                self.description(),
                self.location(),
                self.status,
            ]
        )

    def uid(self) -> str:
        return f"shlott-booking-{self.booking_id}@shlott.com"


_CONFIG: Dict[str, Any] = dict(DEFAULT_CONFIG)


def current_config() -> Dict[str, Any]:
    return _CONFIG


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def build_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": f"{BASE_URL}{UPCOMING_PATH}",
        }
    )
    cookie_header = os.environ.get("SHLOTT_COOKIE", "").strip()
    netscape_text = os.environ.get("SHLOTT_COOKIES", "").strip()
    cookie_file = os.environ.get("SHLOTT_COOKIE_FILE", "cookies.txt")

    if cookie_header:
        session.headers["Cookie"] = cookie_header
        logging.info("Using SHLOTT_COOKIE header")
        return session
    if netscape_text:
        path = _write_temp_netscape(netscape_text)
        try:
            _load_netscape(session, path)
        finally:
            Path(path).unlink(missing_ok=True)
        logging.info("Using SHLOTT_COOKIES Netscape secret")
        return session
    if os.path.isfile(cookie_file):
        _load_netscape(session, cookie_file)
        logging.info("Using cookie file %s", cookie_file)
        return session

    logging.error(
        "No Shlott session found. Set SHLOTT_COOKIES (Netscape export), "
        "SHLOTT_COOKIE (Cookie header), or SHLOTT_COOKIE_FILE."
    )
    sys.exit(1)


def _write_temp_netscape(text: str) -> str:
    handle = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
    with handle as fh:
        if not text.lstrip().startswith("#"):
            fh.write("# Netscape HTTP Cookie File\n")
        fh.write(text)
        if not text.endswith("\n"):
            fh.write("\n")
    return handle.name


def _load_netscape(session: requests.Session, path: str) -> None:
    jar = MozillaCookieJar(path)
    jar.load(ignore_discard=True, ignore_expires=True)
    session.cookies.update(jar)
    if not any(
        c.name.startswith(("shlott_session", "remember_web", "laravel_session"))
        or "shlott" in c.domain
        for c in session.cookies
    ):
        logging.warning("Cookie jar has no shlott_session or remember_web cookie")


def fetch_with_retries(session: requests.Session, url: str) -> requests.Response:
    delay = INITIAL_RETRY_DELAY
    last_exc: Optional[Exception] = None
    for attempt in range(1, REQUEST_RETRIES + 1):
        try:
            response = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
            if response.status_code >= 500:
                raise requests.HTTPError(f"{response.status_code} for {url}", response=response)
            return response
        except requests.RequestException as exc:
            last_exc = exc
            logging.warning("Attempt %d/%d failed for %s: %s", attempt, REQUEST_RETRIES, url, exc)
            if attempt == REQUEST_RETRIES:
                break
            time.sleep(delay)
            delay *= RETRY_MULTIPLIER
    raise requests.RequestException(f"Request failed for {url}") from last_exc


def assert_logged_in(response: requests.Response) -> None:
    final = response.url.lower()
    if "/login" in final:
        logging.error("Shlott redirected to login. The session cookie has expired.")
        sys.exit(1)
    soup = BeautifulSoup(response.text, "html.parser")
    title = (soup.title.string or "").lower() if soup.title else ""
    if "login" in title:
        logging.error("Shlott returned the login page. Update SHLOTT_COOKIES.")
        sys.exit(1)


def group_name_from(soup: BeautifulSoup) -> str:
    el = soup.select_one("#group-name-text-container")
    if el:
        name = el.get_text(" ", strip=True)
        if name:
            return name
    header = soup.select_one("#header")
    if header:
        text = re.sub(r"\s+", " ", header.get_text(" ", strip=True))
        token = text.split(" En ")[0].split(" English")[0].strip()
        if token and len(token) < 80:
            return token
    return "Shlott"


def group_place_from(soup: BeautifulSoup) -> str:
    clock = soup.select_one("[data-timezone-offset]")
    if clock is None:
        return ""
    text = re.sub(r"\s+", " ", clock.get_text(" ", strip=True))
    match = re.search(r"Current Time at\s+(.+)", text, re.I)
    if not match:
        return ""
    place = match.group(1).strip(" .")
    if not place or place.endswith(".."):
        return ""
    return place


def parse_upcoming_rows(html: str, required: bool = True) -> tuple[str, List[Booking]]:
    soup = BeautifulSoup(html, "html.parser")
    group_name = group_name_from(soup)
    group_place = group_place_from(soup)
    table = soup.select_one("table.data-table")
    bookings: List[Booking] = []
    if table is None:
        if re.search(r"no (upcoming|up coming|pending) bookings", html, re.I):
            logging.info("Bookings table is empty")
            return group_name, []
        if not required:
            return group_name, []
        logging.error("Upcoming bookings table missing")
        sys.exit(1)

    pending_page = bool(re.search(r"pending booking", html, re.I))
    for row in table.select("tbody tr"):
        cells = row.find_all("td")
        if len(cells) < 5:
            # A normal empty table may contain a single explanatory cell.
            if re.search(
                r"no (?:data available|(?:upcoming|up coming|pending) bookings)",
                row.get_text(" ", strip=True),
                re.I,
            ):
                continue
            raise ValueError(
                "Unexpected booking table row; refusing to publish an incomplete calendar"
            )
        details_btn = row.select_one("[data-booking-id]")
        booking_id = (details_btn.get("data-booking-id") if details_btn else "") or ""
        if not booking_id:
            hidden = row.select_one("input[name='booking_id']")
            booking_id = hidden.get("value") if hidden else ""
        if not booking_id:
            raise ValueError(
                "Booking row missing its id; refusing to publish an incomplete calendar"
            )
        start = _cell_datetime(cells[0])
        end = _cell_datetime(cells[1])
        if start is None or end is None:
            raise ValueError(
                "Booking row has an unrecognised start/end; refusing to publish an incomplete calendar"
            )
        bookings.append(
            Booking(
                booking_id=str(booking_id),
                start=start,
                end=end,
                booked_at=_cell_datetime(cells[2]),
                booked_by=cells[3].get_text(" ", strip=True),
                reason=cells[4].get_text(" ", strip=True),
                group_name=group_name,
                group_place=group_place,
                pending=pending_page,
            )
        )
    return group_name, bookings


def _cell_datetime(cell) -> Optional[datetime]:
    raw = cell.get("data-order")
    if raw and re.fullmatch(r"\d+", str(raw)):
        return datetime.fromtimestamp(int(raw), tz=timezone.utc)
    text = re.sub(r"\s+", " ", cell.get_text(" ", strip=True))
    for fmt in ("%d/%m/%Y %I:%M %p", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def enrich_booking(session: requests.Session, booking: Booking) -> None:
    url = f"{BASE_URL}{DETAILS_PATH.format(booking_id=booking.booking_id)}"
    try:
        response = fetch_with_retries(session, url)
        response.raise_for_status()
    except requests.RequestException as exc:
        logging.warning("Could not fetch details for booking %s: %s", booking.booking_id, exc)
        return

    soup = BeautifulSoup(response.text, "html.parser")
    items = [
        re.sub(r"\s+", " ", li.get_text(" ", strip=True)) for li in soup.select(".list-group-item")
    ]
    for item in items:
        lower = item.lower()
        if lower.startswith("booked for"):
            booking.booked_for = item.split(":", 1)[-1].strip(" :-")
        elif lower.startswith("from "):
            match = FROM_UNTIL_RE.search(item)
            if match:
                start = _parse_shlott_datetime(match.group(1))
                end = _parse_shlott_datetime(match.group(2))
                if start:
                    booking.start = start
                if end:
                    booking.end = end
        elif lower.startswith("reason"):
            booking.reason = item.split(":", 1)[-1].strip() or booking.reason
        elif lower.startswith("created by"):
            created = item.replace("Created By", "", 1).strip()
            match = CREATED_BY_RE.match(created) or CREATED_BY_RE.match(item)
            if match:
                booking.created_by = match.group(1).strip()
                booking.created_at = _parse_shlott_datetime(match.group(2))
            else:
                booking.created_by = created

    info = soup.select_one(".list-group-item-info")
    if info:
        booking.notes = re.sub(r"\s+", " ", info.get_text(" ", strip=True))

    booked_block = None
    for item in soup.select(".list-group-item"):
        strong = item.find("strong")
        if strong and re.fullmatch(r"booked\s*:?", strong.get_text(" ", strip=True), re.I):
            booked_block = item
            break
    if booked_block:
        booking.resources.clear()
        booking.people.clear()
        for li in booked_block.select("ul li"):
            text = re.sub(r"\s+", " ", li.get_text(" ", strip=True)).lstrip("- ").strip()
            if not text:
                continue
            match = RESOURCE_RE.search(f"- {text}")
            kind = match.group(2).lower() if match else ""
            if any(
                token in kind for token in ("instructor", "member", "person", "student", "staff")
            ):
                booking.people.append(text)
            else:
                booking.resources.append(text)

    footer_edit = soup.select_one("a[href*='/bookings/'][href$='/edit']")
    if footer_edit and not booking.booking_id:
        href = footer_edit.get("href") or ""
        found = re.search(r"/bookings/(\d+)/edit", href)
        if found:
            booking.booking_id = found.group(1)


def _parse_shlott_datetime(value: str) -> Optional[datetime]:
    text = re.sub(r"\s+", " ", value).strip()
    for fmt in ("%d/%m/%Y %I:%M %p", "%d/%m/%Y %H:%M"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def load_state() -> Dict[str, dict]:
    path = STATE_FILE if STATE_FILE.is_file() else LEGACY_STATE_FILE
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        logging.warning("Could not parse %s; starting with empty state", path)
        return {}


def save_state(state: Dict[str, dict]) -> None:
    write_atomic(STATE_FILE, json.dumps(state, indent=2, sort_keys=True) + "\n")


def apply_sequence(bookings: List[Booking], state: Dict[str, dict]) -> List[Booking]:
    now = datetime.now(timezone.utc)
    current_ids = {b.booking_id for b in bookings}

    for booking in bookings:
        previous = state.get(booking.booking_id, {})
        fingerprint = booking.fingerprint()
        sequence = int(previous.get("sequence", 0))
        if previous.get("fingerprint") and previous["fingerprint"] != fingerprint:
            sequence += 1
        state[booking.booking_id] = {
            "fingerprint": fingerprint,
            "sequence": sequence,
            "summary": booking.summary(),
            "description": booking.description(),
            "location": booking.location(),
            "categories": booking.categories(),
            "dtstart": _fmt_utc(booking.start),
            "dtend": _fmt_utc(booking.end),
            "status": "CONFIRMED",
            "uid": booking.uid(),
        }
        booking.status = "CONFIRMED"
        setattr(booking, "sequence", sequence)

    extras: List[Booking] = []
    for booking_id, previous in list(state.items()):
        if booking_id in current_ids:
            continue
        try:
            start = datetime.strptime(previous["dtstart"], "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc
            )
            end = datetime.strptime(previous["dtend"], "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc
            )
        except (KeyError, ValueError):
            state.pop(booking_id, None)
            continue
        if end <= now:
            state.pop(booking_id, None)
            continue
        if start <= now < end:
            previous["status"] = "CONFIRMED"
            extras.append(_booking_from_state(booking_id, previous, "CONFIRMED"))
            logging.info("Keeping in-progress booking %s in the feed", booking_id)
            continue
        if previous.get("status") != "CANCELLED":
            previous["sequence"] = int(previous.get("sequence", 0)) + 1
            previous["status"] = "CANCELLED"
            logging.info("Marking disappeared booking %s as CANCELLED", booking_id)
        extras.append(_booking_from_state(booking_id, previous, "CANCELLED"))

    return bookings + extras


def _booking_from_state(booking_id: str, previous: dict, status: str) -> Booking:
    reason = (previous.get("categories") or "").strip()
    if not reason:
        match = re.search(r"Reason:\s*(.+)", previous.get("description") or "")
        reason = match.group(1).strip() if match else "Booking"
    booking = Booking(
        booking_id=booking_id,
        start=datetime.strptime(previous["dtstart"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc),
        end=datetime.strptime(previous["dtend"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc),
        reason=reason,
        group_name=previous.get("location") or "Shlott",
        status=status,
    )
    setattr(booking, "sequence", int(previous.get("sequence", 0)))
    summary = previous.get("summary") or "Booking"
    if status == "CANCELLED" and not summary.startswith("CANCELLED:"):
        summary = f"CANCELLED: {summary}"
    setattr(booking, "_forced_summary", summary)
    setattr(booking, "_forced_description", previous.get("description") or "")
    setattr(booking, "_forced_location", previous.get("location") or "")
    return booking


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _escape_and_fold(text: str, prefix: str) -> str:
    escaped = (
        text.replace("\\", "\\\\").replace(";", r"\;").replace(",", r"\,").replace("\n", r"\n")
    )
    full_line = prefix + escaped
    if len(full_line) <= ICAL_LINE_LENGTH:
        return full_line
    chunks = [full_line[:ICAL_LINE_LENGTH]]
    remaining = full_line[ICAL_LINE_LENGTH:]
    while remaining:
        chunks.append(" " + remaining[: ICAL_LINE_LENGTH - 1])
        remaining = remaining[ICAL_LINE_LENGTH - 1 :]
    return ICAL_NEWLINE.join(chunks)


def _fold_ical(line: str) -> str:
    if len(line) <= ICAL_LINE_LENGTH:
        return line
    chunks = [line[:ICAL_LINE_LENGTH]]
    remaining = line[ICAL_LINE_LENGTH:]
    while remaining:
        chunks.append(" " + remaining[: ICAL_LINE_LENGTH - 1])
        remaining = remaining[ICAL_LINE_LENGTH - 1 :]
    return ICAL_NEWLINE.join(chunks)


def _apple_location_line(booking: Booking) -> Optional[str]:
    if not booking.lat or not booking.lon:
        return None
    address = booking.address or booking.location()
    title = booking.group_name or booking.geo_name or address

    def quoted(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', r"\"") + '"'

    return (
        "X-APPLE-STRUCTURED-LOCATION;VALUE=URI;"
        f"X-ADDRESS={quoted(address)};X-APPLE-RADIUS=250;"
        f"X-TITLE={quoted(title)}:geo:{booking.lat},{booking.lon}"
    )


def make_vevent(booking: Booking, dtstamp: datetime) -> str:
    summary = getattr(booking, "_forced_summary", None) or booking.summary()
    description = getattr(booking, "_forced_description", None) or booking.description()
    location = getattr(booking, "_forced_location", None) or booking.location()
    sequence = getattr(booking, "sequence", 0)
    lines = [
        "BEGIN:VEVENT",
        f"UID:{booking.uid()}",
        f"DTSTAMP:{_fmt_utc(dtstamp)}",
        f"DTSTART:{_fmt_utc(booking.start)}",
        f"DTEND:{_fmt_utc(booking.end)}",
        _escape_and_fold(summary, "SUMMARY:"),
        _escape_and_fold(description, "DESCRIPTION:"),
        _escape_and_fold(location, "LOCATION:"),
    ]
    if booking.lat and booking.lon:
        lines.append(f"GEO:{booking.lat};{booking.lon}")
        apple = _apple_location_line(booking)
        if apple:
            lines.append(_fold_ical(apple))
    lines.extend(
        [
            _escape_and_fold(booking.categories(), "CATEGORIES:"),
            f"URL:{BASE_URL}/bookings/{booking.booking_id}/edit",
            f"STATUS:{booking.status}",
            "TRANSP:OPAQUE",
            "CLASS:PRIVATE",
            f"SEQUENCE:{sequence}",
            "END:VEVENT",
            "",
        ]
    )
    return ICAL_NEWLINE.join(lines)


def _calendar_color() -> str:
    raw = str(current_config().get("calendar_color") or "#269dd9").strip()
    if not raw:
        return ""
    if not raw.startswith("#"):
        raw = f"#{raw}"
    return raw


def generate_ical(events: Iterable[str], group_name: str = "") -> str:
    site = github_pages_url()
    cfg = current_config()
    values = _BlankMissing({"group_name": group_name or "Shlott", "site": site})
    cal_name = str(cfg.get("calendar_name") or "{group_name} Bookings").format_map(values).strip()
    cal_desc = f"Upcoming bookings from {group_name or 'Shlott'}. {site}"
    header = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Shlott Bookings//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        _escape_and_fold(cal_name, "NAME:"),
        _escape_and_fold(cal_name, "X-WR-CALNAME:"),
        f"X-WR-TIMEZONE:{TIMEZONE}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
        _escape_and_fold(cal_desc, "X-WR-CALDESC:"),
    ]
    color = _calendar_color()
    if color:
        header.extend([f"COLOR:{color}", f"X-APPLE-CALENDAR-COLOR:{color}"])
    return (
        ICAL_NEWLINE.join(header) + ICAL_NEWLINE + "".join(events) + f"END:VCALENDAR{ICAL_NEWLINE}"
    )


def validate_calendar(content: str) -> int:
    """Validate a freshly generated calendar; an explicitly empty list is valid."""
    lines = content.splitlines()
    if not lines or lines[0] != "BEGIN:VCALENDAR" or lines[-1] != "END:VCALENDAR":
        raise ValueError("Incomplete calendar")
    entry = None
    uids = set()
    for line in lines:
        if line == "BEGIN:VEVENT":
            if entry is not None:
                raise ValueError("Nested booking event")
            entry = {}
        elif line == "END:VEVENT":
            if entry is None:
                raise ValueError("Unmatched booking event")
            for key in ("UID", "DTSTAMP", "DTSTART", "DTEND", "SUMMARY", "STATUS", "SEQUENCE"):
                if not entry.get(key):
                    raise ValueError(f"Missing booking event property {key}")
            if entry["UID"] in uids:
                raise ValueError("Duplicate booking UID")
            uids.add(entry["UID"])
            start = datetime.strptime(entry["DTSTART"], "%Y%m%dT%H%M%SZ")
            end = datetime.strptime(entry["DTEND"], "%Y%m%dT%H%M%SZ")
            datetime.strptime(entry["DTSTAMP"], "%Y%m%dT%H%M%SZ")
            if end <= start or entry["STATUS"] not in ("CONFIRMED", "CANCELLED", "TENTATIVE"):
                raise ValueError("Invalid booking time or status")
            if int(entry["SEQUENCE"]) < 0:
                raise ValueError("Invalid booking event revision")
            entry = None
        elif entry is not None and ":" in line and not line.startswith((" ", "\t")):
            key, value = line.split(":", 1)
            key = key.split(";", 1)[0]
            if key in entry:
                raise ValueError(f"Duplicate booking property {key}")
            entry[key] = value
    if entry is not None:
        raise ValueError("Unclosed booking event")
    return len(uids)


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8", newline="")
    tmp.replace(path)


def _accent_css() -> str:
    color = _calendar_color() or "#269dd9"
    hex_value = color.lstrip("#")
    if len(hex_value) == 3:
        hex_value = "".join(ch * 2 for ch in hex_value)
    try:
        red, green, blue = (int(hex_value[i : i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        red, green, blue = (38, 157, 217)
        color = "#269dd9"
    return f"--accent:{color};--accent-dim:rgba({red},{green},{blue},0.14)"


def build_index_html(bookings: List[Booking], group_name: str) -> str:
    site = github_pages_url()
    ics_url = f"{site}/{OUTPUT_FILE}"
    webcal_url = ics_url.replace("https://", "webcal://")
    gcal_url = f"https://calendar.google.com/calendar/render?cid={webcal_url}"
    now = datetime.now(TZ).strftime("%d %B %Y at %H:%M")
    accent = _accent_css()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    source_link = f'<a href="https://github.com/{repo}">GitHub</a>' if repo else "GitHub"
    upcoming = [b for b in bookings if b.status != "CANCELLED"]
    rows = []
    for booking in sorted(upcoming, key=lambda b: b.start):
        local_start = booking.start.astimezone(TZ)
        local_end = booking.end.astimezone(TZ)
        rows.append(
            "<tr>"
            f"<td>{local_start.strftime('%a %-d %b %Y')}</td>"
            f"<td>{local_start.strftime('%-I:%M %p')}–{local_end.strftime('%-I:%M %p')}</td>"
            f"<td>{_html(getattr(booking, '_forced_summary', None) or booking.summary())}</td>"
            "</tr>"
        )
    table_body = "\n".join(rows) or '<tr><td colspan="3">No upcoming bookings</td></tr>'
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shlott Bookings Calendar</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Outfit:wght@400;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>
:root{{--bg:#0a0a12;--surface:#12121e;--surface2:#1a1a2c;--border:rgba(139,157,181,0.18);--text:#e4e8f0;--muted:#8b9db5;{accent};--green:#4ade80;--radius:14px;--radius-sm:8px}}
[data-theme="light"]{{--bg:#f8fafc;--surface:#ffffff;--surface2:#f1f5f9;--border:rgba(100,116,139,0.15);--text:#1e293b;--muted:#64748b;{accent};--green:#16a34a}}
*,*::before,*::after{{box-sizing:border-box;margin:0;padding:0}}
body{{font-family:'Outfit',system-ui,sans-serif;background:var(--bg);color:var(--text);line-height:1.6}}
.container{{max-width:800px;margin:0 auto;padding:2rem 1.5rem 4rem}}
.header{{text-align:center;padding:3rem 0 2.5rem}}
.header h1{{font-size:2.2rem;font-weight:700;letter-spacing:-0.02em;margin-bottom:0.5rem}}
.badge{{display:inline-block;font-size:0.8rem;font-weight:600;letter-spacing:0.08em;text-transform:uppercase;color:var(--accent);background:var(--accent-dim);padding:0.3rem 0.85rem;border-radius:100px;margin-bottom:1rem}}
.header p{{color:var(--muted);max-width:540px;margin:0 auto}}
.theme-toggle{{position:fixed;top:1rem;right:1rem;background:var(--surface);border:1px solid var(--border);color:var(--text);cursor:pointer;padding:0.45rem 0.8rem;border-radius:8px;z-index:10}}
.subscribe-card,.inst-card,.meetings-card{{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:2rem;margin-bottom:1.5rem}}
.subscribe-card{{text-align:center}}
.sub-buttons{{display:flex;flex-wrap:wrap;gap:0.75rem;justify-content:center;margin:1.25rem 0}}
.sub-btn{{display:inline-flex;align-items:center;gap:0.5rem;padding:0.7rem 1.4rem;border-radius:100px;font-weight:600;font-size:0.9rem;text-decoration:none;border:1px solid var(--border);background:var(--surface2);color:var(--text)}}
.sub-btn.primary{{background:var(--accent);color:#fff;border-color:var(--accent)}}
.sub-url{{font-family:'JetBrains Mono',monospace;font-size:0.82rem;color:var(--muted);word-break:break-all;background:var(--surface2);padding:0.6rem 1rem;border-radius:var(--radius-sm)}}
.instructions{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:1.25rem;margin-bottom:1.5rem}}
.inst-card h3{{margin-bottom:0.6rem}}
.inst-card p,.inst-card ol{{font-size:0.88rem;color:var(--muted)}}
.inst-card ol{{padding-left:1.25rem}}
table{{width:100%;border-collapse:collapse;font-size:0.92rem}}
th,td{{text-align:left;padding:0.65rem 0.4rem;border-bottom:1px solid var(--border)}}
th{{color:var(--muted);font-weight:600}}
.stat-badge{{display:inline-flex;color:var(--green);background:rgba(74,222,128,0.12);padding:0.3rem 0.75rem;border-radius:100px;margin:0 0 1rem}}
footer{{text-align:center;padding:2rem 0;color:var(--muted);font-size:0.85rem;border-top:1px solid var(--border)}}
footer a{{color:var(--accent)}}
.privacy{{font-size:0.85rem;color:var(--muted);margin-top:1rem}}
</style>
</head>
<body>
<button class="theme-toggle" onclick="toggleTheme()">☀️ / 🌙</button>
<div class="container">
<header class="header">
<div class="badge">{_html(group_name)} · Shlott</div>
<h1>Shlott Bookings Calendar</h1>
<p>Subscribe to upcoming Shlott bookings. The workflow rewrites the feed from My Bookings every 6 hours.</p>
</header>
<section class="subscribe-card">
<h2>Subscribe to the Calendar</h2>
<div class="sub-buttons">
<a class="sub-btn primary" href="{webcal_url}">Add to Apple / iOS</a>
<a class="sub-btn" href="{gcal_url}">Add to Google Calendar</a>
<a class="sub-btn" href="{OUTPUT_FILE}">Download .ics</a>
</div>
<div class="sub-url">{ics_url}</div>
<p class="privacy">A person who has this URL can read the bookings. Treat the URL as a password.</p>
</section>
<div class="instructions">
<article class="inst-card"><h3>iPhone / iPad</h3><p>Tap Add to Apple / iOS, then Subscribe. Calendar lists the new calendar.</p></article>
<article class="inst-card"><h3>Google Calendar</h3><p>Tap Add to Google Calendar. Sign in and confirm.</p></article>
<article class="inst-card"><h3>Outlook / Desktop</h3><p>Paste the URL into <em>Add calendar → From internet</em>, or download the .ics file.</p></article>
<article class="inst-card"><h3>Refresh</h3><p>The Actions workflow scrapes <code>/bookings/up-coming</code> on a schedule. Your calendar app fetches new events on its own refresh.</p></article>
</div>
<section class="meetings-card">
<div class="stat-badge">{len(upcoming)} upcoming booking{"s" if len(upcoming) != 1 else ""}</div>
<table>
<thead><tr><th>Date</th><th>Time</th><th>Booking</th></tr></thead>
<tbody>
{table_body}
</tbody>
</table>
</section>
<footer>
Shlott bookings calendar · Updated {now}<br>
Source on {source_link} · Data from <a href="{BASE_URL}{UPCOMING_PATH}">Shlott upcoming bookings</a>
</footer>
</div>
<script>
(function(){{var t=localStorage.getItem('shlott-theme')||(window.matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light');document.documentElement.setAttribute('data-theme',t)}})();
function toggleTheme(){{var c=document.documentElement.getAttribute('data-theme');var n=c==='dark'?'light':'dark';document.documentElement.setAttribute('data-theme',n);localStorage.setItem('shlott-theme',n)}}
</script>
</body>
</html>
"""


def _html(value: str) -> str:
    return (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def scrape_bookings(session: requests.Session) -> tuple[str, List[Booking]]:
    upcoming = fetch_with_retries(session, f"{BASE_URL}{UPCOMING_PATH}")
    assert_logged_in(upcoming)
    if upcoming.status_code != 200:
        logging.error("Unexpected status %s for upcoming bookings", upcoming.status_code)
        sys.exit(1)
    group_name, bookings = parse_upcoming_rows(upcoming.text)
    logging.info("Found %d upcoming booking(s) for %s", len(bookings), group_name)

    # Both lists must be complete before comparing current IDs to previous
    # state. Otherwise a temporary pending-page failure would mark those
    # bookings as cancelled even though the service had not cancelled them.
    pending = fetch_with_retries(session, f"{BASE_URL}{PENDING_PATH}")
    assert_logged_in(pending)
    pending.raise_for_status()
    if pending.status_code != 200:
        raise requests.RequestException("Unexpected status for pending bookings")
    _, extra = parse_upcoming_rows(pending.text)
    known = {b.booking_id for b in bookings}
    for booking in extra:
        if booking.booking_id not in known:
            booking.pending = True
            logging.info("Including pending booking %s", booking.booking_id)
            bookings.append(booking)
            known.add(booking.booking_id)

    for booking in bookings:
        enrich_booking(session, booking)
        logging.info(
            "  • %s  %s → %s",
            booking.summary(),
            booking.start.astimezone(TZ).strftime("%Y-%m-%d %H:%M"),
            booking.end.astimezone(TZ).strftime("%H:%M"),
        )
        time.sleep(0.2)
    return group_name, bookings


def main() -> None:
    global _CONFIG
    configure_logging()
    logging.info("Starting scraper")
    _CONFIG = load_config()
    session = build_session()
    group_name, bookings = scrape_bookings(session)
    place = resolve_group_location(group_name)
    for booking in bookings:
        apply_place(booking, place)
    state = load_state()
    events = apply_sequence(bookings, state)
    for booking in events:
        apply_place(booking, place)
    dtstamp = datetime.now(timezone.utc)
    vevents = [
        make_vevent(booking, dtstamp)
        for booking in sorted(events, key=lambda b: (b.start, b.booking_id))
    ]
    ical = generate_ical(vevents, group_name)
    if validate_calendar(ical) != len(events):
        raise ValueError("Generated calendar does not match the booking count")
    ics_path = OUTPUT_DIR / OUTPUT_FILE
    write_atomic(ics_path, ical)
    write_atomic(OUTPUT_DIR / "index.html", build_index_html(events, group_name))
    write_atomic(OUTPUT_DIR / ".nojekyll", "")
    save_state(state)
    confirmed = sum(1 for b in events if b.status != "CANCELLED")
    logging.info("Wrote %s with %d upcoming booking(s)", ics_path, confirmed)


if __name__ == "__main__":
    main()
