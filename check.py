import time, requests

url = "https://www.webtoons.com/en/thriller/school-bus-graveyard/rss?title_no=2705"
h = {"User-Agent": "ScrollPing/1.0 (+https://scrollping.app)"}

r = requests.get(url, headers=h, timeout=20)
print(r.status_code, r.elapsed.total_seconds(), len(r.content))
for k in ("content-type", "etag", "last-modified", "cache-control", "retry-after"):
    print(k, r.headers.get(k))
print(r.text[:500])

if r.headers.get("etag"):
    h["If-None-Match"] = r.headers["etag"]
if r.headers.get("last-modified"):
    h["If-Modified-Since"] = r.headers["last-modified"]
time.sleep(2)
print("second:", requests.get(url, headers=h, timeout=20).status_code)