"""
site_probe.py - fetch every candidate site once, exactly the way the production
fetch_html() does (same User-Agent, timeouts, manual same-site-only redirects,
5 MB cap), save each raw response to its own file, and write a summary CSV.

For every URL the CSV says what production fetch_html() would have done:
    OK                      returned the page text
    EMPTY (...)             printed a problem and returned "" (403/404, cross-site
                            redirect, too many redirects, page too big)
    RAISES (...)            raised, so retry() would try 3 times (429/5xx, network)
...and separately whether the body LOOKS usable (verdict). A 200 response that is
really a Cloudflare challenge page counts as OK for production, so check both.

Usage:
    python site_probe.py                      # all sites except deferred ones
    python site_probe.py --include-deferred   # also probe the mangadex home page
    python site_probe.py --out probe_output --delay 3

Output (one run = one timestamped folder):
    <site>__<label>.html|json|xml|bin    raw body
    <site>__<label>.headers.txt          redirect chain + final status + headers
    summary.csv                          one row per URL

Needs only `requests`. Results depend on the IP, so run it locally AND from a
GitHub Actions runner (the production IP type) and compare.
Keep the constants below in sync with src/fetching.py.
"""

import argparse
import csv
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

# ---- mirrored from src/fetching.py -----------------------------------------
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
}
TIMEOUT = (5, 30)
RETRYABLE_STATUS_CODES = (429, 500, 502, 503, 504)
REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)
MAX_REDIRECTS = 3
MAX_PAGE_BYTES = 5 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
# -----------------------------------------------------------------------------

# label -> url. None means "not available / not accessible" and is skipped.
# Sites marked "deferred" are skipped unless you pass --include-deferred.
# kmanga was dropped (not being implemented), so it is not listed any more.
SITES = [
    # ---- chosen sites -------------------------------------------------------
    {
        "name": "flamecomics",
        "urls": {
            "home": "https://flamecomics.xyz/",
            "novel": "https://flamecomics.xyz/series/143",
            "chapter": "https://flamecomics.xyz/series/143/55fa2d51e489132b",
        },
    },
    {
        "name": "comix_li",
        "urls": {
            "home": "https://comix.li/",
            "novel": "https://comix.li/title/emrmx-lookism",
            # to-check: do later pages embed their own list, and what is the New tab?
            "page2": "https://comix.li/?page=2",
            "page3": "https://comix.li/?page=3",
            "tab_new": "https://comix.li/?tab=New",
            "tab_new_page2": "https://comix.li/?tab=New&page=2",
        },
    },
    {
        "name": "manhuaplus_top",
        "urls": {
            "home": "https://manhuaplus.top/",
            "novel": "https://manhuaplus.top/manga/supreme-zerg-lord",
            "chapter": "https://manhuaplus.top/manga/supreme-zerg-lord/chapter-0",
        },
    },
    {
        "name": "tappytoon",
        "urls": {
            "home": "https://www.tappytoon.com/en/comics/daily/thu",
            "novel": "https://www.tappytoon.com/en/book/my-life-as-an-internet-novel",
            "chapter": "https://www.tappytoon.com/en/chapters/716814453?",
            # to-check: the other weekday pages (thu is "home" above)
            "day_mon": "https://www.tappytoon.com/en/comics/daily/mon",
            "day_tue": "https://www.tappytoon.com/en/comics/daily/tue",
            "day_wed": "https://www.tappytoon.com/en/comics/daily/wed",
            "day_fri": "https://www.tappytoon.com/en/comics/daily/fri",
            "day_sat": "https://www.tappytoon.com/en/comics/daily/sat",
            "day_sun": "https://www.tappytoon.com/en/comics/daily/sun",
        },
    },
    # ---- to-check: sibling domain of manhuaplus -----------------------------
    {
        "name": "manhuaplus_org",
        "urls": {"home": "https://manhuaplus.org/home"},
    },
    # ---- not chosen / deferred: skipped unless --include-deferred -----------
    {"name": "mangadex", "deferred": True, "urls": {"home": "https://mangadex.org/"}},
    {
        "name": "mangafire",
        "deferred": True,
        "urls": {
            "home": "https://mangafire.to/",
            "novel": "https://mangafire.to/title/097v7-the-misfit-of-the-martial-world",
        },
    },
    {
        "name": "mangaplus",
        "deferred": True,
        "urls": {
            "home": "https://mangaplus.shueisha.co.jp/updates",
            "novel": "https://mangaplus.shueisha.co.jp/titles/100686",
        },
    },
    {
        "name": "manhuaplus_com",
        "deferred": True,
        "urls": {
            "home": "https://manhuaplus.com/",
            "novel": "https://manhuaplus.com/manga/i-am-the-fated-villain/",
        },
    },
    {
        "name": "comix_st",
        "deferred": True,
        "urls": {"home": "https://comix.st/", "novel": "https://comix.st/title/emrmx-lookism"},
    },
    {
        "name": "comix_ws",
        "deferred": True,
        "urls": {"home": "https://comix.ws/", "novel": "https://comix.ws/title/emrmx-lookism"},
    },
]

# ---- rough signals only: always look at the saved files too ------------------
CHALLENGE_MARKERS = [
    "just a moment", "cf-browser-verification", "cf_chl_opt", "attention required",
    "enable javascript and cookies", "checking your browser", "ddos-guard",
    "verify you are human",
]
# NOTE: "challenge-platform", "turnstile" and "captcha" are NOT markers: Cloudflare injects
# /cdn-cgi/challenge-platform/ into normal pages, and many sites mention captcha in login forms.
EMBEDDED_DATA_MARKERS = {
    "next_data": '<script id="__next_data__"',
    "initial_data": 'id="initial-data"',
    "nuxt": "__nuxt",
    "ld_json": "application/ld+json",
}
JS_SHELL_MARKERS = [
    "__next_data__", 'id="__next"', 'id="root"', 'id="app"', "__nuxt",
    "javascript is required", "enable javascript",
]
HREF_RE = re.compile(r"""href=["']([^"']+)["']""", re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b.*?</\1>", re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")


def slug(text):
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", text).strip("_")


def host_of(url):
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def same_site(target, base):
    """Simplified version of parsing.same_site_url: same host, www ignored."""
    p = urlparse(target)
    return p.scheme in ("http", "https") and host_of(target) == host_of(base)


def extension_for(content_type):
    ct = (content_type or "").lower()
    for key, ext in (("html", "html"), ("json", "json"), ("xml", "xml")):
        if key in ct:
            return ext
    return "bin"


def read_capped(resp):
    """Return (bytes, too_big). Stops reading once the 5 MB cap is passed."""
    declared = resp.headers.get("Content-Length")
    if declared and declared.isdigit() and int(declared) > MAX_PAGE_BYTES:
        return b"", True
    chunks, total = [], 0
    for chunk in resp.iter_content(chunk_size=CHUNK_BYTES):
        total += len(chunk)
        if total > MAX_PAGE_BYTES:
            return b"".join(chunks), True
        chunks.append(chunk)
    return b"".join(chunks), False


def analyze(status, headers, body_bytes, encoding):
    """Quick signals about one response body."""
    low_headers = {k.lower(): v for k, v in headers.items()}
    body = body_bytes.decode(encoding or "utf-8", errors="replace") if body_bytes else ""
    low = body.lower()

    hrefs = HREF_RE.findall(body)
    chapter_links = [h for h in hrefs if re.search(r"chapter|episode|/viewer/", h, re.I)]
    visible = TAG_RE.sub(" ", SCRIPT_STYLE_RE.sub(" ", body))
    visible_len = len(" ".join(visible.split()))
    m = TITLE_RE.search(body)
    title = " ".join(m.group(1).split())[:120] if m else ""

    challenge_hits = [x for x in CHALLENGE_MARKERS if x in low]
    shell_hits = [x for x in JS_SHELL_MARKERS if x in low]
    embedded = [k for k, marker in EMBEDDED_DATA_MARKERS.items() if marker in low]
    cf_header = "cf-ray" in low_headers or "cloudflare" in low_headers.get("server", "").lower()

    if status in (403, 429, 503) or (challenge_hits and visible_len < 3000):
        verdict = "BLOCKED?"
    elif status >= 400:
        verdict = "HTTP_ERROR"
    elif embedded and visible_len < 500:
        verdict = "EMBEDDED_JSON?"
    elif visible_len < 500:
        verdict = "JS_SHELL?"
    else:
        verdict = "HTML_OK?"

    return {
        "verdict": verdict,
        "title": title,
        "bytes": len(body_bytes),
        "visible_text_chars": visible_len,
        "anchor_count": len(hrefs),
        "chapter_like_links": len(chapter_links),
        "cloudflare_header": cf_header,
        "challenge_markers": "|".join(challenge_hits),
        "js_shell_markers": "|".join(shell_hits),
        "embedded_data": "|".join(embedded),
    }


def probe(name, label, url, outdir):
    base = slug(f"{name}__{label}")
    row = {"site": name, "label": label, "url": url, "prod_outcome": "", "status": "",
           "redirect_chain": "", "elapsed_s": "", "content_type": "", "file": "", "error": ""}
    chain, current, resp = [], url, None
    t0 = time.monotonic()

    try:
        for _ in range(MAX_REDIRECTS + 1):
            resp = requests.get(current, timeout=TIMEOUT, headers=HEADERS,
                                allow_redirects=False, stream=True)
            chain.append(f"{resp.status_code} {current}")
            location = resp.headers.get("Location")
            if resp.status_code in REDIRECT_STATUS_CODES and location:
                target = urljoin(current, location)
                if not same_site(target, url):
                    row["prod_outcome"] = f"EMPTY (redirected to another site: {target})"
                    break
                resp.close()
                current = target
                resp = None
                continue
            break
        else:
            row["prod_outcome"] = "EMPTY (more than 3 redirects)"
    except requests.RequestException as exc:
        row["elapsed_s"] = round(time.monotonic() - t0, 2)
        row["redirect_chain"] = " > ".join(chain)
        row["prod_outcome"] = f"RAISES ({type(exc).__name__})"
        row["verdict"] = "NETWORK_ERROR"
        row["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return row

    row["redirect_chain"] = " > ".join(chain)
    if resp is None:  # ran out of redirects without a final response
        row["elapsed_s"] = round(time.monotonic() - t0, 2)
        row["verdict"] = "REDIRECT_LOOP"
        return row

    try:
        body, too_big = read_capped(resp)
    except requests.RequestException as exc:
        row["elapsed_s"] = round(time.monotonic() - t0, 2)
        row["prod_outcome"] = f"RAISES ({type(exc).__name__} while reading)"
        row["verdict"] = "NETWORK_ERROR"
        row["error"] = f"{type(exc).__name__}: {exc}"[:300]
        resp.close()
        return row

    row["elapsed_s"] = round(time.monotonic() - t0, 2)
    row["status"] = resp.status_code
    row["content_type"] = resp.headers.get("Content-Type", "")

    if not row["prod_outcome"]:
        if too_big:
            row["prod_outcome"] = "EMPTY (page over 5 MB)"
        elif resp.ok:
            row["prod_outcome"] = "OK"
        elif resp.status_code in RETRYABLE_STATUS_CODES:
            row["prod_outcome"] = f"RAISES (status {resp.status_code}, retried 3x)"
        else:
            row["prod_outcome"] = f"EMPTY (status {resp.status_code})"

    # Save the body even for 403/503: challenge pages are useful evidence.
    ext = extension_for(row["content_type"])
    (outdir / f"{base}.{ext}").write_bytes(body)
    lines = [f"url: {url}", f"final_status: {resp.status_code} {resp.reason}",
             f"prod_outcome: {row['prod_outcome']}", "redirects:"]
    lines += [f"  {c}" for c in chain]
    lines += ["", *[f"{k}: {v}" for k, v in resp.headers.items()]]
    (outdir / f"{base}.headers.txt").write_text("\n".join(lines), encoding="utf-8")
    row["file"] = f"{base}.{ext}"

    row.update(analyze(resp.status_code, resp.headers, body, resp.encoding))
    resp.close()
    return row


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fetch candidate sites like production does and save raw responses.")
    ap.add_argument("--out", default="probe_output", help="base output folder")
    ap.add_argument("--delay", type=float, default=2.0, help="seconds between requests")
    ap.add_argument("--include-deferred", action="store_true", help="also probe deferred sites")
    args = ap.parse_args(argv)

    outdir = Path(args.out) / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    outdir.mkdir(parents=True, exist_ok=True)

    jobs = []
    for site in SITES:
        if site.get("deferred") and not args.include_deferred:
            print(f"[skip] {site['name']} (deferred)")
            continue
        for label, url in site["urls"].items():
            if url:
                jobs.append((site["name"], label, url))
            else:
                print(f"[skip] {site['name']}/{label} (no url)")

    rows = []
    for i, (name, label, url) in enumerate(jobs, 1):
        print(f"[{i}/{len(jobs)}] {name}/{label}  {url}")
        row = probe(name, label, url, outdir)
        rows.append(row)
        print(f"      -> prod: {row['prod_outcome']}  | {row.get('verdict', '')}  "
              f"{row.get('bytes', 0)} bytes  links={row.get('anchor_count', 0)}  "
              f"chapter_links={row.get('chapter_like_links', 0)}")
        if i < len(jobs):
            time.sleep(args.delay)

    columns = ["site", "label", "url", "prod_outcome", "verdict", "status", "redirect_chain",
               "elapsed_s", "content_type", "bytes", "visible_text_chars", "anchor_count",
               "chapter_like_links", "cloudflare_header", "challenge_markers",
               "js_shell_markers", "embedded_data", "title", "file", "error"]
    with open(outdir / "summary.csv", "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    print(f"\nDone. {len(rows)} URLs probed. Output: {outdir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
