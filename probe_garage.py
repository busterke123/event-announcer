"""One-off test, round 2: can GitHub's servers read Garage Klub's events from Paylogic?
Finds the API paths the Paylogic agenda app uses, then tries them. Temporary; delete after testing."""
import re
import time
from urllib.parse import urljoin

import requests

AGENDA_ID = "4e407aa066b044e3a9039771a583e896"
AGENDA = f"https://agenda.paylogic.com/{AGENDA_ID}"
API = "https://shopping-api.paylogic.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                  "Origin": "https://agenda.paylogic.com", "Referer": AGENDA + "/"})


def show(label, r):
    body = re.sub(r"\s+", " ", r.text[:700])
    print(f"\n=== {label} -> HTTP {r.status_code}, {len(r.text)} chars, type {r.headers.get('content-type')}")
    print("   ", body)


html = S.get(AGENDA, timeout=30).text
scripts = [urljoin(AGENDA + "/", s) for s in re.findall(r'<script[^>]+src="([^"]+)"', html)]
print("scripts:", scripts)

paths = set()
for js_url in scripts:
    try:
        js = S.get(js_url, timeout=30).text
    except Exception as e:  # noqa: BLE001
        print("script error", js_url, e)
        continue
    print(f"\n--- {js_url}: {len(js)} chars")
    for m in re.finditer(r'["`\'](/?(?:v\d+/)?[a-z_-]*(?:agenda|event)[a-z_/${}.-]*)["`\']', js, re.I):
        p = m.group(1)
        if len(p) < 80 and "/" in p:
            paths.add(p)
    for m in re.finditer(r"shopping-api[^\"'`]{0,120}", js):
        print("    api ref:", m.group(0))
    for m in re.finditer(r".{0,80}agenda.{0,80}", js):
        s = m.group(0)
        if "http" in s or "/" in s:
            print("    ctx:", s[:200])
            break

print("\ncandidate paths from JS:", sorted(paths)[:60])

guesses = [
    f"{API}/agendas/{AGENDA_ID}",
    f"{API}/agendas/{AGENDA_ID}/events",
    f"{API}/v1/agendas/{AGENDA_ID}",
    f"{API}/v1/agendas/{AGENDA_ID}/events",
    f"{API}/v2/agendas/{AGENDA_ID}",
    f"{API}/events?agenda={AGENDA_ID}",
    f"{API}/events?agenda_uid={AGENDA_ID}",
]
for p in sorted(paths):
    if "${" not in p and "{" not in p:
        guesses.append(urljoin(API + "/", p.lstrip("/")))
    else:
        guesses.append(urljoin(API + "/", re.sub(r"\$?\{[^}]*\}", AGENDA_ID, p).lstrip("/")))

seen = set()
for url in guesses[:30]:
    if url in seen:
        continue
    seen.add(url)
    try:
        show(url, S.get(url, timeout=30))
    except Exception as e:  # noqa: BLE001
        print(f"\n=== {url} -> ERROR {type(e).__name__}: {e}")
    time.sleep(1)
