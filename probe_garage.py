"""One-off test: which Garage Klub sources answer from GitHub's servers?
Prints status, size and a short look at each response. Temporary; delete after testing."""
import json
import re
import time

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
HDRS = {"User-Agent": UA, "Accept-Language": "en,nl;q=0.8"}

RA_QUERY = """query { listing(filters:{areas:{eq:0}} ) { totalResults } }"""
RA_CLUB = {
    "operationName": "GET_VENUE_UPCOMING",
    "variables": {"id": "236311"},
    "query": "query GET_VENUE_UPCOMING($id: ID!) { venue(id: $id) { name "
             "events(type: LATEST, limit: 20) { id title date } } }",
}

TESTS = [
    ("garage event list", "GET", "https://garageklub.be/event-list/", None),
    ("garage wp-json", "GET", "https://garageklub.be/wp-json/wp/v2/pages?per_page=1&_fields=id,slug", None),
    ("paylogic agenda", "GET", "https://agenda.paylogic.com/4e407aa066b044e3a9039771a583e896", None),
    ("technoairlines club", "GET", "https://www.technoairlines.com/club/garage-klub-antwerp/", None),
    ("ra club page", "GET", "https://ra.co/clubs/236311", None),
    ("ra graphql", "POST", "https://ra.co/graphql", RA_CLUB),
    ("songkick venue", "GET", "https://www.songkick.com/venues/4581946-garage-klub", None),
]


def run(name, method, url, body, tries=3):
    for attempt in range(1, tries + 1):
        try:
            if method == "POST":
                r = requests.post(url, json=body, timeout=30,
                                  headers={**HDRS, "Referer": "https://ra.co/clubs/236311",
                                           "Content-Type": "application/json"})
            else:
                r = requests.get(url, timeout=30, headers=HDRS)
            text = r.text
            print(f"\n=== {name} (try {attempt}) -> HTTP {r.status_code}, {len(text)} chars, final URL {r.url}")
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "60") or 60)
                wait = min(max(wait, 30), 120)
                print(f"    429, Retry-After={r.headers.get('Retry-After')}; waiting {wait}s")
                time.sleep(wait)
                continue
            title = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
            print("    title:", title.group(1).strip()[:120] if title else None)
            hits = re.findall(r"(?:line-up/[a-z0-9-]+|garage-klub-20\d\d-\d\d-\d\d|/events/\d+|paylogic\.com/[0-9a-f]{32})", text)
            print("    event-like links:", len(set(hits)), sorted(set(hits))[:15])
            apis = sorted(set(re.findall(r"https?://[a-z0-9.-]*(?:api|graphql)[a-z0-9./_-]*", text, re.I)))[:10]
            print("    api urls in page:", apis)
            print("    start:", re.sub(r"\s+", " ", text[:400]))
            return
        except Exception as e:  # noqa: BLE001
            print(f"\n=== {name} (try {attempt}) -> ERROR {type(e).__name__}: {e}")
            time.sleep(10)


for t in TESTS:
    run(*t)
    time.sleep(5)
