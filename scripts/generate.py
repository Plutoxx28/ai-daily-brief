"""Build the static Pages site using first-party RSS and Atom feeds."""
import hashlib
import html
import json
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ZONE = ZoneInfo("America/Denver")
FEEDS = [
    ("companies", "OpenAI", "https://openai.com/news/rss.xml"),
    ("companies", "Google DeepMind", "https://deepmind.google/blog/rss.xml"),
    ("blogs", "Vercel Blog", "https://vercel.com/atom"),
    ("blogs", "Google Developers", "https://developers.googleblog.com/feeds/posts/default?alt=rss"),
    ("papers", "Agent 评测", "https://rss.arxiv.org/rss/cs.AI"),
]


def plain(value):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value)).split())


def read_feed(category, source, url, today):
    raw = subprocess.check_output(["curl", "--fail", "--silent", "--show-error",
                                   "--location", "--max-time", "30", "--retry", "1", url])
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    entries = root.findall(".//item") + root.findall(".//entry")
    if not entries:
        raise ValueError("empty feed")
    items = []
    for entry in entries:
        title = plain(entry.findtext("title") or "")
        summary = plain(entry.findtext("description") or entry.findtext("summary") or "")
        if category == "papers" and not (re.search("agent|skill", title+" "+summary, re.I)
                                         and re.search("evaluat|benchmark", title+" "+summary, re.I)):
            continue
        link = next((n.get("href") or n.text for n in entry.findall("link")
                     if n.get("rel", "alternate") == "alternate"), "") or ""
        if urlsplit(link).scheme not in ("http", "https") or not title:
            continue
        stamp = (entry.findtext("pubDate") or entry.findtext("published") or
                 entry.findtext("updated") or entry.findtext("date") or root.findtext(".//lastBuildDate") or "")
        try:
            dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            try:
                dt = parsedate_to_datetime(stamp)
            except (ValueError, TypeError):
                continue
        date = dt.astimezone(ZONE).date()
        age = (today - date).days
        if not 0 <= age < 30:
            continue
        items.append(dict(id=hashlib.sha256(link.encode()).hexdigest()[:20], category=category,
                          source=source, date=date.isoformat(), bucket="latest" if age == 0 else
                          "recent" if age < 7 else "all", title=title, summary=summary[:600],
                          takeaway="", links=[dict(label="阅读原文", url=link)]))
    return sorted(items, key=lambda i: i["date"], reverse=True)[:12]


def main():
    today = datetime.now(ZONE).date()
    items, failed = {}, []
    for category, source, url in FEEDS:
        try:
            rows = read_feed(category, source, url, today)
        except (ET.ParseError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"{source}: {exc}", flush=True)
            failed.append(source)
            continue
        print(f"{source}: {len(rows)} articles", flush=True)
        for item in rows:
            items.setdefault(item["id"], item)
    if not items:
        raise SystemExit("No recent articles collected; keeping the previous deployment.")
    output = ROOT / "_site"
    output.mkdir(exist_ok=True)
    data = dict(date=today.isoformat(), failed=failed,
                items=sorted(items.values(), key=lambda i: i["date"], reverse=True))
    (output / "latest.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    shutil.copy(ROOT / "index.html", output / "index.html")


if __name__ == "__main__":
    main()
