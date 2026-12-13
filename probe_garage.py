"""One-off test, round 3: how does the Paylogic agenda app authenticate and which paths does it call?
Temporary; delete after testing."""
import re

import requests

AGENDA_ID = "4e407aa066b044e3a9039771a583e896"
AGENDA = f"https://agenda.paylogic.com/{AGENDA_ID}"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
S = requests.Session()
S.headers.update({"User-Agent": UA})

html = S.get(AGENDA, timeout=30).text
print("=== agenda HTML (full) ===")
print(html)

for src in re.findall(r'<script[^>]+src="([^"]+)"', html):
    url = src if src.startswith("http") else "https://d1jit7xjtfd9fk.cloudfront.net/" + src.lstrip("/")
    js = S.get(url, timeout=30).text
    print(f"\n=== {url}: {len(js)} chars")
    for word in ["shopping-api", "SHOPPING_API", "apiUrl", "API_URL", "Authorization", "authorization",
                 "x-api-key", "api_key", "apiKey", "Bearer", "agendas", "agenda_uid", "/events",
                 "environment", "consumer"]:
        found = [m.start() for m in re.finditer(re.escape(word), js)][:3]
        for pos in found:
            print(f"  [{word}] ...{js[max(0, pos - 150):pos + 200]}...".replace("\n", " "))
