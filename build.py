"""Build a static page listing what the watched creators posted recently.

No AI, no dependencies: reads creators.txt, pulls YouTube's own RSS feeds and
TikTok feeds through RSSHub, keeps the last few days, writes site/index.html.
The page itself groups posts into Today / Yesterday in the viewer's timezone.

    python build.py                 # uses RSSHUB_URL env var, default https://rsshub.app
    RSSHUB_URL=https://my.rsshub python build.py
"""
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

HERE = Path(__file__).parent
KEEP_DAYS = 3
RSSHUB = os.environ.get("RSSHUB_URL", "").strip().rstrip("/") or "https://rsshub.app"
RSSHUB_KEY = os.environ.get("RSSHUB_KEY", "").strip()  # RSSHub ACCESS_KEY, sent as ?key=


def scrub(text):
    """Never let the RSSHub address or key end up on the public page or in logs."""
    text = str(text)
    if RSSHUB_KEY:
        text = text.replace(RSSHUB_KEY, "***")
    if RSSHUB != "https://rsshub.app":
        text = text.replace(RSSHUB, "<rsshub>")
    return text
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
NS = {"a": "http://www.w3.org/2005/Atom", "media": "http://search.yahoo.com/mrss/"}


def get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def read_creators():
    rows = []
    for line in (HERE / "creators.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 3:
            print(f"skip bad line: {line}", file=sys.stderr)
            continue
        rows.append({"name": parts[0], "platform": parts[1].lower(), "account": parts[2]})
    return rows


def youtube_channel_id(account):
    if re.fullmatch(r"UC[\w-]{22}", account):
        return account
    handle = account if account.startswith("@") else "@" + account
    page = get(f"https://www.youtube.com/{handle}").decode("utf-8", "replace")
    m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', page) \
        or re.search(r'"channelId":"(UC[\w-]{22})"', page)
    if not m:
        raise RuntimeError(f"channel id not found for {handle}")
    return m.group(1)


def parse_date(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = parsedate_to_datetime(s)
        except (TypeError, ValueError):
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def parse_feed(data):
    """Atom (YouTube) or RSS 2.0 (RSSHub) -> list of (title, link, date, thumb)."""
    root = ET.fromstring(data)
    out = []
    for e in root.findall("a:entry", NS):  # Atom
        link = e.find("a:link", NS)
        thumb = e.find("media:group/media:thumbnail", NS)
        out.append((e.findtext("a:title", "", NS), link.get("href") if link is not None else "",
                    parse_date(e.findtext("a:published", "", NS)),
                    thumb.get("url") if thumb is not None else ""))
    for it in root.iter("item"):  # RSS 2.0
        desc = it.findtext("description", "")
        m = re.search(r'<img[^>]+src="([^"]+)"', desc) or re.search(r'poster="([^"]+)"', desc)
        out.append((it.findtext("title", ""), it.findtext("link", ""),
                    parse_date(it.findtext("pubDate", "")), html.unescape(m.group(1)) if m else ""))
    return out


def fetch(c):
    p, acc = c["platform"], c["account"]
    if p == "youtube":
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={youtube_channel_id(acc)}"
        profile = f"https://www.youtube.com/{acc if acc.startswith(('@', 'UC')) else '@' + acc}"
        if acc.startswith("UC"):
            profile = f"https://www.youtube.com/channel/{acc}"
    elif p == "tiktok":
        user = acc.lstrip("@")
        url = f"{RSSHUB}/tiktok/user/@{urllib.parse.quote(user)}"
        if RSSHUB_KEY:
            url += "?key=" + urllib.parse.quote(RSSHUB_KEY)
        profile = f"https://www.tiktok.com/@{user}"
    else:
        raise RuntimeError(f"unknown platform {p}")
    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    posts = []
    for title, link, date, thumb in parse_feed(get(url)):
        if date and date >= cutoff and link:
            posts.append({"name": c["name"], "platform": p, "title": (title or "").strip()[:200],
                          "url": link, "time": date.astimezone(timezone.utc).isoformat(),
                          "thumb": thumb})
    return posts, profile


def main():
    creators = read_creators()
    fetched = [c for c in creators if c["platform"] in ("youtube", "tiktok")]
    manual = [c for c in creators if c["platform"] == "instagram"]
    posts, errors, profiles = [], [], []

    def run(c):
        try:
            return c, fetch(c), None
        except (urllib.error.URLError, ET.ParseError, RuntimeError, TimeoutError, OSError) as e:
            return c, None, scrub(e)[:160]

    with ThreadPoolExecutor(max_workers=4) as ex:
        for c, res, err in ex.map(run, fetched):
            if err:
                errors.append({"name": c["name"], "platform": c["platform"], "account": c["account"], "error": err})
                print(f"FAIL {c['platform']} {c['account']}: {err}", file=sys.stderr)
            else:
                posts.extend(res[0])
                profiles.append({"name": c["name"], "platform": c["platform"], "url": res[1]})
                print(f"ok   {c['platform']} {c['account']}: {len(res[0])} recent", file=sys.stderr)

    for c in manual:
        profiles.append({"name": c["name"], "platform": "instagram",
                         "url": f"https://www.instagram.com/{c['account'].lstrip('@')}/"})

    posts.sort(key=lambda x: x["time"], reverse=True)
    data = {"built": datetime.now(timezone.utc).isoformat(), "posts": posts,
            "instagram": [p for p in profiles if p["platform"] == "instagram"],
            "errors": errors, "count": len(fetched)}
    tpl = (HERE / "template.html").read_text(encoding="utf-8")
    out = HERE / "site"
    out.mkdir(exist_ok=True)
    blob = scrub(json.dumps(data, ensure_ascii=False)).replace("</", "<\\/")
    (out / "index.html").write_text(tpl.replace("/*DATA*/null", blob), encoding="utf-8")
    print(f"wrote {out / 'index.html'}: {len(posts)} posts, {len(errors)} errors", file=sys.stderr)


if __name__ == "__main__":
    main()
