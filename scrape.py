#!/usr/bin/env python3
"""Event Calendar: weekly check of new events at Fuse and C12 (Brussels) and Garage Klub (Antwerp).

- Reads each club's listing page and collects the links to individual event pages.
- Garage Klub blocks GitHub's servers, so its events come from technoairlines.com and
  Resident Advisor's data feed instead, merged by date (neither source is complete on its own).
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
DATA_FILE = ROOT / "state" / "data.json"  # same format as the original Claude artifact
TEMPLATE_FILE = ROOT / "docs" / "template.html"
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
        # garageklub.be refuses GitHub's servers; see garage_events() for the sources used.
        "id": "garage", "name": "Garage", "city": "Antwerp", "custom": True,
    },
]
GARAGE_TA_CLUB = "https://www.technoairlines.com/club/garage-klub-antwerp/"
GARAGE_TA_EVENT = re.compile(r"^https://(www\.)?technoairlines\.com/event/[^/?#]+-garage-klub-(\d{4}-\d{2}-\d{2})$")
GARAGE_RA_VENUE = "236311"
RA_GRAPHQL = "https://ra.co/graphql"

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


def fetch(url: str, tries: int = 3) -> str:
    last = None
    for attempt in range(tries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 429 and attempt < tries - 1:  # rate limited: wait and try again
                time.sleep(30 * (attempt + 1))
                continue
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
    mon = (r"(jan(?:uary)?|feb(?:ruary)?|fév(?:rier)?|fev|mar(?:ch)?|mrt|maart|apr(?:il)?|avr(?:il)?|may|mei|mai"
           r"|june?|juin|july?|juil(?:let)?|aug(?:ustus|ust)?|aoû(?:t)?|aou|sept?(?:ember)?|oct(?:ober)?|okt(?:ober)?"
           r"|nov(?:ember)?|dec(?:ember)?|déc(?:embre)?)\.?(?![a-zé])")
    day = r"(\d{1,2})(?:st|nd|rd|th|er)?(?![0-9a-z])"
    for rx, order in ((rf"\b{day}\s+{mon}(?:\s+(20\d\d))?", "dm"),
                      (rf"\b{mon}\s+{day}(?:[^0-9]{{0,12}}?(20\d\d))?", "md")):
        m = re.search(rx, text, re.I)
        if m:
            day, month = (m[1], m[2]) if order == "dm" else (m[2], m[1])
            ml = month.lower()
            month_n = {"maart": 3, "juin": 6, "juil": 7}.get(ml[:5]) or {"juin": 6, "juil": 7}.get(ml[:4]) \
                or MONTHS.get(ml[:3])
            if not month_n:
                continue
            year = m[3]
            try:
                return dt.date(int(year), month_n, int(day)) if year else guess_year(month_n, int(day), today)
            except ValueError:
                continue
    return None


def lineup_from_heading(soup: BeautifulSoup) -> list[str]:
    """Artist names listed after a 'Line up' / 'Lineup' heading (Fuse event pages)."""
    for label in soup.find_all(string=re.compile(r"^\s*line[\s-]?up\s*:?\s*$", re.I)):
        names: list[str] = []
        for s in label.find_all_next(string=True):
            if s.parent is None or s.parent.name in ("script", "style", "noscript"):
                continue
            t = " ".join(s.split())
            if not t:
                continue
            if re.match(r"^room\s*\d+$", t, re.I):
                continue
            if s.parent.name in ("h1", "h2", "h3", "h4", "h5", "h6") or len(t) > 40 or len(t.split()) > 5:
                break
            if t.startswith("/") and names:  # "Colin Benders" "/ LIVE" "/ ALL NIGHT LONG"
                q = t.lstrip("/ ").lower()
                names[-1] = names[-1][:-1] + f", {q})" if names[-1].endswith(")") else f"{names[-1]} ({q})"
                continue
            if t not in names:
                names.append(t)
            if len(names) >= 40:
                break
        if names:
            return names
    return []


def lineup_from_title(title: str) -> list[str]:
    """'Fuse presents: NYE w/ Len Faki & Steffi' -> ['Len Faki', 'Steffi']."""
    m = re.search(r"\bw/\s*(.+)$", title, re.I) or re.search(r"\bpresents:?\s*(.+)$", title, re.I)
    if not m:
        return []
    parts = [p.strip(" .") for p in re.split(r",|\s+&\s+|\s+and\s+", m[1]) if p.strip(" .")]
    return [p for p in parts if len(p) <= 40 and not re.search(r"\bmore\b", p, re.I)]


def clean_title(title: str, club: dict) -> str:
    title = re.sub(r"\s+at Garage Klub, Antwerp.*$", "", title, flags=re.I)  # RA titles
    title = re.sub(r"\s*[|–—⟋-]\s*(fuse|c12[^|]*|garage[^|]*|ra|techno ?airlines)\s*$", "", title, flags=re.I)
    return title.strip()


def event_details(url: str, club: dict, today: dt.date) -> dict:
    slug_title = url.rsplit("/", 1)[-1].replace("-", " ").title()
    info = {"club": club["name"], "club_id": club["id"], "city": club["city"], "url": url,
            "title": slug_title, "date": None, "lineup": "", "at_venue": True}
    try:
        soup = BeautifulSoup(fetch(url), "html.parser")
    except RuntimeError as e:
        print(f"  ! {e}", file=sys.stderr)
        info["dead"] = "404" in str(e)
        return info
    h1 = soup.find("h1")
    title = meta(soup, "og:title") or (h1.get_text(" ", strip=True) if h1 else "") \
        or (soup.title.get_text(strip=True) if soup.title else "")
    if title.endswith(("…", "...")) and h1 and len(h1.get_text(strip=True)) > len(title) - 3:
        title = h1.get_text(" ", strip=True)
    if title:
        info["title"] = clean_title(title, club)
    info["lineup"] = meta(soup, "og:description", "description")
    info["names"] = lineup_from_heading(soup)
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


# ---------------------------------------------------------------- Garage Klub
def garage_from_technoairlines(club: dict, today: dt.date, skip: set[str]) -> list[dict]:
    soup = BeautifulSoup(fetch(GARAGE_TA_CLUB), "html.parser")
    urls = []
    for a in soup.find_all("a", href=True):
        u = normalize(urljoin(GARAGE_TA_CLUB, a["href"]))
        if GARAGE_TA_EVENT.match(u) and u not in urls:
            urls.append(u)
    out = []
    for u in urls:
        date = GARAGE_TA_EVENT.match(u)[2]
        if date < today.isoformat() or date in skip:  # skip dates RA already covers
            continue
        ev = {"club": club["name"], "club_id": club["id"], "city": club["city"], "url": u, "date": date,
              "title": u.rsplit("/", 1)[-1].rsplit("-garage-klub-", 1)[0].replace("-", " ").title(),
              "names": [], "lineup": ""}
        try:
            time.sleep(5)
            page = BeautifulSoup(fetch(u, tries=1), "html.parser")  # often rate-limited; slug title is the fallback
            h1 = page.find("h1")
            title = h1.get_text(" ", strip=True) if h1 else meta(page, "og:title")
            if title:
                ev["title"] = clean_title(title, club)
            desc = meta(page, "og:description", "description")
            m = re.search(r"On the lineup:\s*(.+?)(?:\s+and\s+(\d+)\s+more)?\.(?:\s|$)", desc)
            if m:
                ev["names"] = [n.strip() for n in m[1].split(",") if n.strip()]
                if m[2]:
                    ev["names"].append(f"+{m[2]} more")
        except RuntimeError as e:
            print(f"  ! {e}", file=sys.stderr)
        out.append(ev)
    return out


def garage_from_ra(club: dict, today: dt.date, skip: set[str]) -> list[dict]:
    query = ("query($id: ID!) { venue(id: $id) { events(type: LATEST, limit: 50) "
             "{ id title date artists { name } } } }")
    r = requests.post(RA_GRAPHQL, json={"query": query, "variables": {"id": GARAGE_RA_VENUE}}, timeout=30,
                      headers={**HEADERS, "Content-Type": "application/json",
                               "Referer": f"https://ra.co/clubs/{GARAGE_RA_VENUE}"})
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        raise RuntimeError(f"RA error: {body['errors'][0].get('message')}")
    out = []
    for e in ((body.get("data") or {}).get("venue") or {}).get("events") or []:
        date = str(e.get("date") or "")[:10]
        if not date or date < today.isoformat():
            continue
        out.append({"club": club["name"], "club_id": club["id"], "city": club["city"],
                    "url": f"https://ra.co/events/{e['id']}", "date": date,
                    "title": clean_title(e.get("title") or "Garage Klub", club),
                    "names": [a["name"] for a in e.get("artists") or [] if a.get("name")], "lineup": ""})
    return out


def garage_events(club: dict, today: dt.date) -> list[dict]:
    """Garage Klub events from RA (first: clean titles and lineups) and Technoairlines (dates RA lacks),
    one per date. Raises only if both sources fail."""
    by_date: dict[str, dict] = {}
    errors = []
    for name, source in (("RA", garage_from_ra), ("technoairlines", garage_from_technoairlines)):
        try:
            found = source(club, today, set(by_date))
            print(f"  Garage via {name}: {len(found)} upcoming")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
            print(f"  ! Garage via {name} failed: {e}", file=sys.stderr)
            continue
        for ev in found:
            have = by_date.get(ev["date"])
            if not have:
                by_date[ev["date"]] = ev
            elif not have["names"] and ev["names"]:
                have["names"] = ev["names"]
    if len(errors) == 2:
        raise RuntimeError("; ".join(errors))
    return [by_date[d] for d in sorted(by_date)]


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


def split_lineup(text: str) -> tuple[list[str], str]:
    """Turn a page description into a lineup list when it looks like one; otherwise return it as a note."""
    text = re.sub(r"^\s*line-?up\s*:\s*", "", text or "", flags=re.I).strip()
    if not text:
        return [], ""
    parts = [p.strip(" .") for p in re.split(r",|\s+&\s+|\s+/\s+|\n", text) if p.strip(" .")]
    if len(parts) >= 2 and all(len(p) <= 40 and len(p.split()) <= 5 for p in parts):
        return parts, ""
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    return [], first[:160] + ("…" if len(first) > 160 else "")


def add_week(data: dict, events: list[dict], today: dt.date, baseline: bool = False) -> None:
    used = {e["id"] for w in data["weeks"] for e in w["events"]}
    out = []
    for ev in events:
        base = f"{ev['club_id']}-{ev['date'] or today.isoformat()}"
        eid, n = base, 2
        while eid in used:
            eid, n = f"{base}-{n}", n + 1
        used.add(eid)
        lineup, note = (ev["names"], "") if ev.get("names") else split_lineup(ev.get("lineup", ""))
        if not lineup:
            lineup = lineup_from_title(ev["title"])
            if lineup:
                note = ""
        item = {"id": eid, "club": ev["club_id"], "date": ev["date"], "title": ev["title"],
                "lineup": lineup, "url": ev["url"]}
        if not item["date"]:  # keep it visible on the page even without a date
            item["date"] = today.isoformat()
            note = (note + " " if note else "") + "Date not found; check the event page."
        if note:
            item["kind"] = note
        out.append(item)
    week = {"date": today.isoformat(), "title": f"Week of {today.day} {today.strftime('%B %Y')}", "events": out}
    if baseline:
        week["baseline"] = True  # shown under "Already announced", not "New"
    data["weeks"].insert(0, week)


def render_page(data: dict) -> str:
    template = TEMPLATE_FILE.read_text(encoding="utf-8")
    blob = json.dumps(data, ensure_ascii=False, indent=1).replace("</", "<\\/")
    return template.replace("__DATA__", blob)


# ---------------------------------------------------------------- main
def main() -> int:
    today = dt.date.today()
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    seen: dict = load(SEEN_FILE, {})
    data: dict = load(DATA_FILE, {"updated": "", "weeks": []})
    health: dict = load(HEALTH_FILE, {})
    health.setdefault("clubs", {})
    new_events: list[dict] = []
    baseline_events: list[dict] = []
    alerts: list[str] = []

    for club in CLUBS:
        cid = club["id"]
        h = health["clubs"].setdefault(cid, {"failures": 0})
        try:
            if club.get("custom"):
                garage = {e["date"]: e for e in garage_events(club, today)}  # keyed by date
                links = list(garage)
            else:
                links = event_links(club)
            if not links:
                raise RuntimeError("no events found (layout changed?)")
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
            print(f"{club['name']}: first run, {len(links)} listed (no notification)")
            for u in links:
                ev = garage[u] if club.get("custom") else event_details(u, club, today)
                ev.setdefault("at_venue", True)
                if ev["at_venue"] and ev["date"] and ev["date"] >= today.isoformat():
                    ev.pop("at_venue", None)
                    print(f"  = {ev['title']} ({ev['date']})")
                    baseline_events.append(ev)
        else:
            print(f"{club['name']}: {len(links)} listed, {len(fresh)} new")
            for u in fresh:
                ev = garage[u] if club.get("custom") else event_details(u, club, today)
                ev.setdefault("at_venue", True)
                if not ev["at_venue"] or ev.get("dead"):
                    continue
                if ev["date"] and ev["date"] < today.isoformat():
                    print(f"  - skipped (in the past): {ev['title']}")
                    continue
                print(f"  + {ev['title']} ({ev['date']}) lineup: {ev.get('names') or ev.get('lineup') or '-'}")
                ev.pop("at_venue", None)
                new_events.append(ev)
        seen[cid] = sorted(known | set(links))

    if baseline_events:
        baseline_events.sort(key=lambda e: (e["date"] or "9999", e["club"]))
        add_week(data, baseline_events, today, baseline=True)
    if new_events:
        new_events.sort(key=lambda e: (e["date"] or "9999", e["club"]))
        add_week(data, new_events, today)
    data["updated"] = today.isoformat()

    health["last_run"] = now  # also keeps the scheduled workflow alive (one commit per run)
    save(SEEN_FILE, seen)
    save(DATA_FILE, data)
    save(HEALTH_FILE, health)
    PAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    PAGE_FILE.write_text(render_page(data), encoding="utf-8")

    url = page_url()
    if new_events:
        notify(f"New events announced: {url}".strip(), "Event Calendar", click=url or None)
    if alerts and os.environ.get("ALERT_ON_FAILURE", "1") != "0":
        notify(f"Could not read {', '.join(alerts)} for {FAILURE_ALERT_AFTER} weeks in a row. "
               "The site may have changed; the scraper needs a look.",
               "Event Calendar: check needed", tags="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
