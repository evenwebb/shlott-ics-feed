> **Archived.** This repository worked as described when archived on 27 December 2026. The workflow stays disabled; unarchive the repository and rename `scrape.yml.disabled` to `scrape.yml` to run it again.

# Shlott ICS Feed

You run a scraper against [Upcoming Bookings](https://www.shlott.com/bookings/up-coming) and get an iCalendar file. Apple Calendar and Google Calendar subscribe to that file.

## Pipeline

1. Store a Shlott session cookie as `SHLOTT_COOKIES` or `cookies.txt`. The login form uses reCAPTCHA, so a password login from CI fails.
2. The scraper reads [Upcoming Bookings](https://www.shlott.com/bookings/up-coming), then each booking’s detail modal (aircraft, instructor, times).
3. The scraper looks up a map pin with Nominatim (OpenStreetMap) and caches it. Output lands in `docs/`.

## Shlott Calendar Sync vs this feed

Shlott publishes a personal ICS from [Calendar Sync](https://www.shlott.com/user/calendar-sync). That feed gives you times and an aircraft code. This scraper adds instructor, reason, address, and a map pin.

| | Shlott official ICS | This scraper |
|---|---------------------|--------------|
| **Title** | Aircraft registration | `{aircraft} · {reason} with {instructors}` (templates in `config.toml`) |
| **Description** | Link to edit the booking | Reason, instructor, duration, booked-for, notes, creator, edit URL |
| **Location** | Club name | Club name plus postal address |
| **Map pin** | None | `GEO` plus Apple structured location (Nominatim) |
| **Category** | None | Booking reason (`CATEGORIES`) |
| **Status** | Confirmed events. A dropped booking vanishes. | `STATUS` / `SEQUENCE`. Cancelled bookings stay as `CANCELLED`. |
| **Pending** | Absent from the sample | `/bookings/pending`, titled `Pending: ` |
| **Colour** | Shlott blue `#269dd9` | Same default. Override with `calendar_color`. |
| **Calendar name** | Generic | `{group_name} Bookings` |

Shlott hosts the official link as a secret URL. A published `.ics` is readable by anyone who has the URL. See [Privacy](#privacy).

## Local run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Export Netscape cookies for www.shlott.com to cookies.txt
python3 generate_ics.py
```

The scraper writes files into `docs/`. Git ignores `cookies.txt` and the generated `.ics`. A failed or unrecognisable upcoming or pending bookings list stops the update rather than treating missing bookings as cancellations.

Run the offline regression tests with `python -m unittest discover -s tests`.

## Configuration

Edit `config.toml`. Point `SHLOTT_CONFIG` at another path if you keep the file elsewhere.

### Titles and descriptions

The scraper uses the first template where every placeholder has a value. It skips description lines with an empty placeholder. A blank line is a paragraph break.

```toml
title_templates = [
  "{aircraft} · {reason} with {instructors}",
  "{aircraft} · {reason}",
  "{reason}",
]

description_lines = [
  "{opening}",
  "When: {when} ({duration})",
  "Instructor: {instructors}",
  "Open in Shlott: {url}",
]
```

| Placeholder | Meaning |
|-------------|---------|
| `{aircraft}` `{instructors}` `{extras}` | Resources and people on the booking |
| `{reason}` `{booked_for}` `{booked_by}` `{notes}` | Booking fields |
| `{group_name}` `{group_place}` `{address}` `{postcode}` `{geo_name}` `{lat}` `{lon}` `{location}` | Club and map fields |
| `{when}` `{duration}` | Local time range and length |
| `{url}` `{created_by}` `{created_at}` `{created}` | Edit link and who created it |
| `{opening}` `{title}` | Opening line and title after templates run |

### Colour and location

| Setting | Default | Purpose |
|---------|---------|---------|
| `calendar_name` | `{group_name} Bookings` | Calendar name in Apple Calendar and Google Calendar |
| `calendar_color` | `#269dd9` | Shlott blue (`COLOR` and `X-APPLE-CALENDAR-COLOR`) |
| `geocode` | `true` | Look up a map pin via Nominatim |
| `geocode_query` | empty | Force a search string |
| `geocode_fallbacks` | empty | Extra Nominatim queries after the group name |

Club legal names often miss in Nominatim. Put an airfield or place name in `geocode_fallbacks`. The scraper caches the pin in the private, ignored `data/geocode.json` file. Existing local cache/state files under `docs/` are read as a fallback; next successful writes go to `data/`. Inspect and remove old private state under `docs/` before serving that directory publicly.

## GitHub Actions

The workflow file is disabled (`scrape.yml.disabled`). Rename it to `scrape.yml` when you want GitHub Actions to run the scraper.

1. Add secret **`SHLOTT_COOKIES`**: a Netscape export for `www.shlott.com` (`remember_web_*`, `shlott_session`, `XSRF-TOKEN`). Tick **Keep me signed in on this device** when you log in.
2. **Settings → Pages** → branch **main**, folder **/docs**, if you want a public subscribe URL.
3. Rename the workflow to `scrape.yml` and run **Update iCal Feed**.

A public Pages `.ics` is fetchable with no login. Skip Pages if you only run the scraper on your machine.

Repository variables:

| Variable | Default | Purpose |
|----------|---------|---------|
| `CALENDAR_SITE_URL` | `https://<owner>.github.io/<repo>` | Public Pages URL on the landing page |
| `SCRAPER_RUN_ATTEMPTS` | `2` | Scraper retries |
| `CREATE_FAILURE_ISSUE` | `true` | Open a GitHub issue if the scrape fails |

Set `SHLOTT_COOKIE` to a raw `Cookie:` header if you skip the Netscape file.

### Subscribe

| App | Steps |
|-----|-------|
| **Apple / iOS** | Settings → Calendar → Accounts → Add Account → Other → Add Subscribed Calendar |
| **Google Calendar** | **Other calendars → From URL** |
| **Outlook** | **Add calendar → From internet**, or download the `.ics` |

## Privacy

This feed lists your bookings. A person who has the `.ics` URL can read them. Shlott says the same on [Calendar Sync](https://www.shlott.com/user/calendar-sync) for its own link.

Apple Calendar and Google Calendar fetch the URL with no login. A private GitHub repo blocks that fetch.

## License

[GPL-3.0](LICENSE)

This project is not affiliated with Shlott. Booking data comes from your logged-in account.

## Project layout

- `generate_ics.py` — standalone CLI.
- `config.toml` — editable booking display configuration.
- `.env.example` — example local credentials configuration, never store real cookies in Git.
- `tests/` — offline regression tests.
- `data/` — private, ignored booking sequence and geocoding state; not part of the published site.
- `docs/` — generated local subscription feed and landing page (subscription paths unchanged).
- `.github/workflows/scrape.yml.disabled` — optional workflow, disabled by default.

Source files use UTF-8/LF and calendar files retain CRLF. Run tests with `python -m unittest discover -s tests` and format Python with `ruff format generate_ics.py tests` (install `requirements-dev.txt`; configuration in `pyproject.toml`). The optional workflow runs the same formatting and import checks.
