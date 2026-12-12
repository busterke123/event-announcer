#!/usr/bin/env python3
"""Party Announcer: weekly check of new events at Fuse, C12 (Brussels) and Garage Klub (Antwerp).

- Reads each club's listing page and collects the links to individual event pages.
- Any event link not seen before counts as a newly announced event.
- New events are added to docs/index.html (served by GitHub Pages) and one ntfy
  notification is sent. No new events -> no notification.
- The first time a club is checked, its current events are stored silently (baseline).
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
SEEN_FILE = ROOT / "state" / "seen.json"
HISTORY_FILE = ROOT / "state" / "announced.json"
HEALTH_FILE = ROOT / "state" / "health.json"
PAGE_FILE = ROOT / "docs" / "index.html"

CLUBS = [
    {
        "id": "fuse", "name": "Fuse", "city": "Brussels",
        "list": "https://www.fuse.be/",
        "pattern": r"^https://(www\.)?fuse\.be/events/[^/?#]+$",
    },
    {
        "id": "c12", "name": "C12", "city": "Brussels",
        "list": "https://c12space.com/",
        "pattern": r"^https://(www\.)?c12space\.com/event/[^/?#]+$",
    },
    {
        # garageklub.be and Resident Advisor refuse automated requests, so Garage comes from
        # Techno Airlines. Its event URLs end in -garage-klub-YYYY-MM-DD, which also filters out other venues.
        "id": "garage", "name": "Garage Klub", "city": "Antwerp",
        "list": "https://www.technoairlines.com/club/garage-klub-antwerp/",
        "pattern": r"^https://(www\.)?technoairlines\.com/event/[^/?#]+-garage-klub-\d{4}-\d{2}-\d{2}$",
    },
]

FAILURE_ALERT_AFTER = 3  # consecutive failed weeks before a "scraper broken" alert
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en,nl;q=0.8,fr;q=0.6",
}
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MONTHS.update({"mei": 5, "mrt": 3, "okt": 10, "fév": 2, "fev": 2, "avr": 4, "mai": 5,
               "juin": 6, "juil": 7, "aoû": 8, "aou": 8, "déc": 12})


# ---------------------------------------------------------------- helpers
def load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fetch(url: str) -> str:
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            r.raise_for_status()
            r.encoding = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else "utf-8"
            return r.text
        except requests.RequestException as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"could not fetch {url}: {last}")


def normalize(url: str) -> str:
    parts = urlsplit(unquote(url.strip()))
    path = parts.path.rstrip("/")
    return urlunsplit(("https", parts.netloc.lower(), path, "", ""))


def event_links(club: dict) -> list[str]:
    soup = BeautifulSoup(fetch(club["list"]), "html.parser")
    pat = re.compile(club["pattern"])
    links = []
    for a in soup.find_all("a", href=True):
        u = normalize(urljoin(club["list"], a["href"]))
        if pat.match(u) and u not in links:
            links.append(u)
    return links


def meta(soup: BeautifulSoup, *names: str) -> str:
    for n in names:
        tag = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return ""


def guess_year(month: int, day: int, today: dt.date) -> dt.date | None:
    for year in (today.year, today.year + 1):
        try:
            d = dt.date(year, month, day)
        except ValueError:
            return None
        if d >= today - dt.timedelta(days=30):
            return d
    return None


def find_date(soup: BeautifulSoup, text: str, today: dt.date) -> dt.date | None:
    # 1) structured data (schema.org Event)
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for it in items:
            if isinstance(it, dict) and it.get("startDate"):
                try:
                    return dt.date.fromisoformat(str(it["startDate"])[:10])
                except ValueError:
                    pass
    # 2) explicit full dates: 12/02/2027 or 2027-02-12
    m = re.search(r"\b(20\d\d)-(\d\d)-(\d\d)\b", text)
    if m:
        try:
            return dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](20\d\d)\b", text)
    if m:
        try:
            return dt.date(int(m[3]), int(m[2]), int(m[1]))
        except ValueError:
            pass
    # 3) "12 Feb (2027)" or "Feb 12 (2027)"
    mon = r"(jan|feb|fév|fev|mar|mrt|apr|avr|may|mei|mai|jun|juin|jul|juil|aug|aoû|aou|sep|oct|okt|nov|dec|déc)[a-zéû]*\.?"
    for rx, order in ((rf"\b(\d{{1,2}})(?:st|nd|rd|th|er)?\s+{mon}(?:\s+(20\d\d))?", "dm"),
                      (rf"\b{mon}\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(20\d\d))?", "md")):
        m = re.search(rx, text, re.I)
        if m:
            day, month = (m[1], m[2]) if order == "dm" else (m[2], m[1])
            month_n = MONTHS.get(month.lower()[:4]) or MONTHS.get(month.lower()[:3])
            if not month_n:
                continue
            year = m[3]
            try:
                return dt.date(int(year), month_n, int(day)) if year else guess_year(month_n, int(day), today)
            except ValueError:
                continue
    return None


def clean_title(title: str, club: dict) -> str:
    title = re.sub(r"\s+at Garage Klub, Antwerp.*$", "", title, flags=re.I)  # RA titles
    title = re.sub(r"\s*[|–—⟋-]\s*(fuse|c12[^|]*|garage[^|]*|ra|techno ?airlines)\s*$", "", title, flags=re.I)
    return title.strip()


def event_details(url: str, club: dict, today: dt.date) -> dict:
    slug_title = url.rsplit("/", 1)[-1].replace("-", " ").title()
    info = {"club": club["name"], "city": club["city"], "url": url,
            "title": slug_title, "date": None, "lineup": "", "at_venue": True}
    try:
        soup = BeautifulSoup(fetch(url), "html.parser")
    except RuntimeError as e:
        print(f"  ! {e}", file=sys.stderr)
        return info
    h1 = soup.find("h1")
    title = meta(soup, "og:title") or (h1.get_text(" ", strip=True) if h1 else "") \
        or (soup.title.get_text(strip=True) if soup.title else "")
    if title:
        info["title"] = clean_title(title, club)
    info["lineup"] = meta(soup, "og:description", "description")
    for t in soup(["script", "style", "noscript"]):
        if t.get("type") != "application/ld+json":
            t.decompose()
    text = soup.get_text(" ", strip=True)
    if club.get("must_contain") and club["must_contain"].lower() not in text.lower():
        info["at_venue"] = False
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})$", url)  # date in the URL (Techno Airlines)
    if m:
        info["date"] = f"{m[1]}-{m[2]}-{m[3]}"
        return info
    d = find_date(soup, (info["title"] + " " + text)[:20000], today)
    info["date"] = d.isoformat() if d else None
    return info


def notify(message: str, title: str, click: str | None = None, tags: str = "tada") -> None:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print(f"[no NTFY_TOPIC set] would notify: {title}: {message}")
        return
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    headers = {"Title": title, "Tags": tags}
    if click:
        headers["Click"] = click
    r = requests.post(f"{server}/{topic}", data=message.encode("utf-8"), headers=headers, timeout=30)
    r.raise_for_status()


def page_url() -> str:
    if os.environ.get("PAGE_URL"):
        return os.environ["PAGE_URL"]
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name}/"
    return ""


def render_page(history: list[dict], health: dict) -> str:
    esc = html.escape
    weeks = []
    for week in history:
        cards = []
        for e in week["events"]:
            when = ""
            if e.get("date"):
                when = dt.date.fromisoformat(e["date"]).strftime("%a %d %b %Y")
            cards.append(f"""
      <a class="card" href="{esc(e['url'])}">
        <div class="meta">{esc(e['club'])} · {esc(e['city'])}{(' · ' + esc(when)) if when else ''}</div>
        <div class="title">{esc(e['title'])}</div>
        {f'<div class="lineup">{esc(e["lineup"])}</div>' if e.get('lineup') else ''}
      </a>""")
        weeks.append(f"""
    <section>
      <h2>Announced in the week of {esc(week['week'])}</h2>{''.join(cards)}
    </section>""")
    body = "".join(weeks) or "<p class='empty'>No new events announced yet. You'll get a notification when there are.</p>"
    checked = esc(health.get("last_run", "")[:16].replace("T", " "))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Party Announcer</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; font: 16px/1.45 system-ui, -apple-system, sans-serif; background: #0e0e12; color: #eee; }}
  main {{ max-width: 680px; margin: 0 auto; padding: 24px 16px 48px; }}
  h1 {{ font-size: 26px; margin: 0 0 4px; }}
  .sub {{ color: #999; font-size: 14px; margin-bottom: 24px; }}
  h2 {{ font-size: 15px; text-transform: uppercase; letter-spacing: .05em; color: #c9a7ff; margin: 28px 0 10px; }}
  .card {{ display: block; text-decoration: none; color: inherit; background: #1a1a22; border-radius: 12px;
          padding: 14px 16px; margin-bottom: 10px; border: 1px solid #2a2a35; }}
  .card:active, .card:hover {{ border-color: #c9a7ff; }}
  .meta {{ font-size: 13px; color: #aaa; }}
  .title {{ font-weight: 650; margin: 2px 0 4px; }}
  .lineup {{ font-size: 14px; color: #ccc; }}
  .empty {{ color: #999; }}
</style>
</head>
<body><main>
  <h1>Party Announcer</h1>
  <div class="sub">New events at Fuse, C12 and Garage Klub · last checked {checked} UTC</div>{body}
</main></body>
</html>
"""


# ---------------------------------------------------------------- main
def main() -> int:
    today = dt.date.today()
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    seen: dict = load(SEEN_FILE, {})
    history: list = load(HISTORY_FILE, [])
    health: dict = load(HEALTH_FILE, {})
    health.setdefault("clubs", {})
    new_events: list[dict] = []
    alerts: list[str] = []

    for club in CLUBS:
        cid = club["id"]
        h = health["clubs"].setdefault(cid, {"failures": 0})
        try:
            links = event_links(club)
            if not links:
                raise RuntimeError("no event links found on the listing page (layout changed?)")
        except Exception as e:  # noqa: BLE001
            h["failures"] += 1
            h["last_error"] = str(e)[:300]
            print(f"{club['name']}: FAILED ({h['failures']}x): {e}", file=sys.stderr)
            if h["failures"] == FAILURE_ALERT_AFTER:
                alerts.append(club["name"])
            continue

        h.update(failures=0, last_ok=now, last_count=len(links))
        h.pop("last_error", None)
        known = set(seen.get(cid, []))
        fresh = [u for u in links if u not in known]
        if cid not in seen:
            print(f"{club['name']}: baseline, {len(links)} events stored")
        else:
            print(f"{club['name']}: {len(links)} listed, {len(fresh)} new")
            for u in fresh:
                ev = event_details(u, club, today)
                if not ev["at_venue"]:
                    continue
                if ev["date"] and ev["date"] < today.isoformat():
                    print(f"  - skipped (in the past): {ev['title']}")
                    continue
                print(f"  + {ev['title']} ({ev['date']})")
                ev.pop("at_venue", None)
                new_events.append(ev)
        seen[cid] = sorted(known | set(links))

    if new_events:
        new_events.sort(key=lambda e: (e["date"] or "9999", e["club"]))
        history.insert(0, {"week": today.isoformat(), "events": new_events})

    health["last_run"] = now  # also keeps the scheduled workflow alive (one commit per run)
    save(SEEN_FILE, seen)
    save(HISTORY_FILE, history)
    save(HEALTH_FILE, health)
    PAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PAGE_FILE.write_text(render_page(history, health), encoding="utf-8")

    url = page_url()
    if new_events:
        notify(f"New events announced: {url}".strip(), "Party Announcer", click=url or None)
    if alerts and os.environ.get("ALERT_ON_FAILURE", "1") != "0":
        notify(f"Could not read {', '.join(alerts)} for {FAILURE_ALERT_AFTER} weeks in a row. "
               "The site may have changed; the scraper needs a look.",
               "Party Announcer: check needed", tags="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
