"""Webtoon RSS rate test: starts a request every 0.5 s (2 per second) and appends every result to one CSV."""
import csv
import os
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import requests

# Add more series here if wanted (full feed URL: /rss? instead of /list?)
FEEDS = {
    "i-killed-the-main-player": "https://www.webtoons.com/en/fantasy/i-killed-the-main-player/rss?title_no=6856",
    "the-sword-eating-swordmaster": "https://www.webtoons.com/en/action/the-sword-eating-swordmaster/rss?title_no=9841",
}

TOTAL_REQUESTS = 100        # per run, shared across the feeds in turn
START_INTERVAL = 0.5        # seconds between request starts (2 per second)
SLOW_INTERVAL = 1.0         # used after the first 429/403
MAX_BLOCKED_AFTER_SLOW = 3  # stop the run after this many more
WORKERS = 4                 # enough that a slow reply does not delay the next start
TIMEOUT = 15
HEADERS = {"User-Agent": "sp-scratch-feed-test/0.1"}
RESULTS_FILE = "webtoon_rate_results.csv"
FIELDS = ["run_id", "request_no", "series", "started_utc", "offset_s", "interval_s", "status",
          "duration_s", "bytes", "items", "latest_episode", "latest_pubdate", "retry_after", "error"]

local = threading.local()
lock = threading.Lock()
state = {"interval": START_INTERVAL, "blocked": 0, "stop": False}


def read_feed(content):
    items = ET.fromstring(content).findall("./channel/item")
    best, date = None, ""
    for item in items:
        query = parse_qs(urlparse(item.findtext("link", "")).query)
        number = query.get("episode_no", [""])[0]
        if number.isdigit() and (best is None or int(number) > best):
            best, date = int(number), item.findtext("pubDate", "")
    return len(items), best, date


def note_blocked():
    with lock:
        if state["interval"] == START_INTERVAL:
            state["interval"] = SLOW_INTERVAL
            return
        state["blocked"] += 1
        if state["blocked"] >= MAX_BLOCKED_AFTER_SLOW:
            state["stop"] = True


def fetch(run_id, number, name, url, began, interval):
    if not hasattr(local, "session"):
        local.session = requests.Session()
    start = time.monotonic()
    row = dict.fromkeys(FIELDS, "")
    row.update(run_id=run_id, request_no=number, series=name, interval_s=interval,
               started_utc=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
               offset_s=round(start - began, 3))
    try:
        reply = local.session.get(url, headers=HEADERS, timeout=TIMEOUT)
        row.update(status=reply.status_code, bytes=len(reply.content),
                   retry_after=reply.headers.get("Retry-After", ""))
        if reply.status_code in (403, 429):
            note_blocked()
        elif reply.status_code == 200:
            row["items"], row["latest_episode"], row["latest_pubdate"] = read_feed(reply.content)
    except Exception as error:
        row["error"] = type(error).__name__
    row["duration_s"] = round(time.monotonic() - start, 3)
    return row


def main():
    run_id = os.environ.get("RUN_ID") or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    feeds = list(FEEDS.items())
    began = time.monotonic()
    next_start = began
    futures = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for number in range(1, TOTAL_REQUESTS + 1):
            time.sleep(max(0.0, next_start - time.monotonic()))
            if state["stop"]:
                print("stopped early: still blocked after slowing down")
                break
            interval = state["interval"]
            name, url = feeds[(number - 1) % len(feeds)]
            futures.append(pool.submit(fetch, run_id, number, name, url, began, interval))
            next_start = time.monotonic() + interval
    rows = [future.result() for future in futures]
    total = time.monotonic() - began

    new_file = not os.path.exists(RESULTS_FILE)
    with open(RESULTS_FILE, "a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        if new_file:
            writer.writeheader()
        writer.writerows(rows)

    statuses = {}
    for row in rows:
        key = row["status"] or row["error"]
        statuses[key] = statuses.get(key, 0) + 1
    times = sorted(row["duration_s"] for row in rows)
    starts = sorted(row["offset_s"] for row in rows)
    rate = (len(rows) - 1) / (starts[-1] - starts[0]) if len(rows) > 1 else 0
    print(f"run {run_id}: {len(rows)} requests in {total:.1f}s, {rate:.2f} starts per second")
    print(f"statuses: {statuses}")
    print(f"reply time: median {times[len(times) // 2]}s, "
          f"95th {times[int(len(times) * 0.95) - 1]}s, max {times[-1]}s")
    for name, _ in feeds:
        seen = sorted({str(r['latest_episode']) for r in rows if r['series'] == name and r['status'] == 200})
        print(f"{name}: latest episode values seen {seen}")


if __name__ == "__main__":
    main()
