"""Build the static Pages site using official first-party feeds and Gemini Chinese curation."""
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ZONE = ZoneInfo("America/Denver")

FEEDS = [
    ("companies", "OpenAI", "https://openai.com/news/rss.xml"),
    ("companies", "Google DeepMind", "https://deepmind.google/blog/rss.xml"),
    ("companies", "Google DeepMind", "https://blog.google/innovation-and-ai/technology/ai/rss/"),
    ("companies", "Google DeepMind", "https://blog.google/innovation-and-ai/technology/developers-tools/rss/"),
    ("blogs", "Google Developers", "https://developers.googleblog.com/feeds/posts/default?alt=rss"),
    ("blogs", "Vercel Blog", "https://vercel.com/atom"),
    ("blogs", "Uber Engineering", "https://www.uber.com/blog/engineering/rss/"),
    ("papers", "Agent 评测", "https://rss.arxiv.org/rss/cs.AI"),
    ("papers", "Skill 评测", "https://rss.arxiv.org/rss/cs.CL"),
]

GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]


def plain(value: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value or "")).split())


def has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def fetch_bytes(url: str, timeout: int = 25) -> bytes:
    return subprocess.check_output(
        [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--max-time",
            str(timeout),
            "--retry",
            "1",
            url,
        ]
    )


def parse_dt(stamp: str):
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.strip().replace("Z", "+00:00"))
    except ValueError:
        try:
            return parsedate_to_datetime(stamp.strip())
        except (ValueError, TypeError):
            return None


def read_feed(category: str, source: str, url: str, today):
    raw = fetch_bytes(url)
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
        link = next(
            (
                (n.get("href") or n.text or "").strip()
                for n in entry.findall("link")
                if n.get("rel", "alternate") == "alternate"
            ),
            "",
        )
        if urlsplit(link).scheme not in ("http", "https") or not title:
            continue
        if source == "OpenAI" and "/business/customer-stories/" in link:
            continue
        if category == "papers":
            hay = f"{title} {summary}"
            if not (
                re.search(r"\b(agent|agents|agentic|skill|skills)\b", hay, re.I)
                and re.search(r"\b(evaluat\w*|benchmark\w*|verif\w*|evolv\w*|evolution)\b", hay, re.I)
            ):
                continue
        stamp = (
            entry.findtext("pubDate")
            or entry.findtext("published")
            or entry.findtext("updated")
            or entry.findtext("date")
            or root.findtext(".//lastBuildDate")
            or ""
        )
        dt = parse_dt(stamp)
        if not dt:
            continue
        date = dt.astimezone(ZONE).date()
        age = (today - date).days
        if not -1 <= age <= 7:
            continue
        items.append(
            dict(
                category=category,
                source=source,
                date=(today if age < 0 else date).isoformat(),
                age=max(0, age),
                title=title,
                summary=summary[:900],
                url=link,
            )
        )
    return items


def read_anthropic_sitemap(today):
    raw = fetch_bytes("https://www.anthropic.com/sitemap.xml", timeout=30)
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    candidates = []
    for url_node in root.findall(".//url"):
        loc = (url_node.findtext("loc") or "").strip()
        lastmod = (url_node.findtext("lastmod") or "").strip()
        if not loc or not lastmod:
            continue
        if not any(seg in loc for seg in ("/news/", "/research/", "/engineering/")):
            continue
        dt = parse_dt(lastmod)
        if not dt:
            continue
        date = dt.astimezone(ZONE).date()
        age = (today - date).days
        if not -1 <= age <= 4:
            continue
        candidates.append((max(0, age), (today if age < 0 else date).isoformat(), loc))

    results = []
    for age, date_str, loc in sorted(candidates, key=lambda x: x[0])[:8]:
        try:
            page_html = fetch_bytes(loc, timeout=15).decode("utf-8", errors="ignore")
        except Exception:
            continue
        title_m = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.I | re.S)
        desc_m = re.search(
            r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\'](.*?)["\']',
            page_html,
            re.I | re.S,
        )
        title = plain(title_m.group(1) if title_m else "").replace("| Anthropic", "").strip()
        summary = plain(desc_m.group(1) if desc_m else "")
        if not title:
            continue
        results.append(
            dict(
                category="companies",
                source="Anthropic",
                date=date_str,
                age=age,
                title=title,
                summary=summary[:800],
                url=loc,
            )
        )
        if "/engineering/" in loc or "/research/" in loc:
            results.append(
                dict(
                    category="blogs",
                    source="Anthropic Engineering",
                    date=date_str,
                    age=age,
                    title=title,
                    summary=summary[:800],
                    url=loc,
                )
            )
    return results


def read_arxiv_recent(today):
    query = (
        'all:("agent evaluation" OR "agent benchmark" OR "skill evolution" '
        'OR "skill evaluation" OR "self-evolving agents" OR "agent-as-a-verifier")'
    )
    api_url = (
        "https://export.arxiv.org/api/query?search_query="
        + quote(query)
        + "&sortBy=submittedDate&sortOrder=descending&max_results=20"
    )
    raw = fetch_bytes(api_url, timeout=30)
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    items = []
    for entry in root.findall(".//entry"):
        title = plain(entry.findtext("title") or "")
        summary = plain(entry.findtext("summary") or "")
        entry_id = (entry.findtext("id") or "").strip()
        dt = parse_dt(entry.findtext("published") or entry.findtext("updated") or "")
        if not title or not entry_id or not dt:
            continue
        arxiv_url = entry_id.replace("http://", "https://")
        date = dt.astimezone(ZONE).date()
        age = (today - date).days
        if not -1 <= age <= 10:
            continue
        is_skill = bool(re.search(r"\bskill\w*\b", f"{title} {summary}", re.I))
        items.append(
            dict(
                category="papers",
                source="Skill 评测" if is_skill else "Agent 评测",
                date=(today if age < 0 else date).isoformat(),
                age=max(0, age),
                title=title,
                summary=summary[:900],
                url=arxiv_url,
            )
        )
    return items


def extract_json_object(raw_text: str):
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def curate_with_gemini(today_str: str, candidates: list) -> list:
    from google import genai

    allowed_urls = {c["url"] for c in candidates}
    prompt = f"""你是「AI 资讯早报」资深主编，读者是一位非写代码出身、但重度使用 AI 工具提升个人学习、日常工作效率并搭建个人产品的产品构建者。
今天日期是 {today_str}。请仅根据下方提供的官方一手候选池（严禁编造任何未提供的事实或链接），整理出今日中文早报 JSON。

严格遵循以下 4 板块规则：
1. 公司新鲜事（category="companies"）：
   - source 必须严格使用候选池中的标准名称（如 "OpenAI"、"Google DeepMind"、"Anthropic"、"Meta"、"DeepSeek"、"Perplexity"）。
   - 每家公司最多整合为 1 条完整动态！如果同一家公司有多篇相关官方文章，合并进同一条的 summary，并在 links 数组中附上对应的多个官方链接（每个链接配简短中文 label，不超过 16 字）。
   - 优先保留模型发布、Agent 产品功能、安全/评测框架、定价调整；忽略纯客户营销软文。
2. 工程博客进展（category="blogs"）：
   - 严格只允许收录以下 5 个团队："Anthropic Engineering"、"OpenAI Engineering"、"Google Developers"、"Vercel Blog"、"Uber Engineering"。
   - 每个有实质技术更新的团队最多整理为 1 条精华（若同日有多篇重要技术文章可合并为 1 条并附多个 links），过滤琐碎的一句话小改动。
3. 论文精选（category="papers"）：
   - 严格只挑选与 Agent 评测 / Skill 评测 / Agent 验证基准 最相关的热门前 3 篇（Top 3）！
   - source 填 "Agent 评测" 或 "Skill 评测"；tag 填 "arXiv:XXXX.XXXXX · Top 1"（以此类推 Top 1~3）。
4. 语言与字段规范：
   - title、summary、takeaway 全部使用自然、清晰的简体中文（保留模型名、基准名、CVE 编号等英文专有名词）。
   - summary（80~180 字）：讲清核心发布内容、关键数据指标与机制，去掉冗长套话。
   - takeaway（40~90 字）：给出面向个人学习、日常 AI 工作流或个人产品搭建的具体实用启发。
   - links 中的 url 必须逐字复制自下方候选池，绝不允许改动或虚构任何 URL。

只输出合法的 JSON 对象（不要 Markdown 代码块，不要任何额外解释），格式如下：
{{
  "items": [
    {{
      "category": "companies | blogs | papers",
      "source": "标准来源名称",
      "tag": "仅论文填写如 arXiv:2611.37670 · Top 1，其他留空字符串",
      "date": "YYYY-MM-DD",
      "title": "中文标题",
      "summary": "精炼中文摘要（含核心指标）",
      "takeaway": "实用启发",
      "links": [
        {{"label": "中文短标题", "url": "https://..."}}
      ]
    }}
  ]
}}

官方一手候选池 JSON：
{json.dumps(candidates, ensure_ascii=False)}
"""

    client = genai.Client()
    last_err = None
    for model in GEMINI_MODELS:
        try:
            response = client.models.generate_content(model=model, contents=prompt)
            parsed = extract_json_object(response.text or "")
            curated = []
            for raw_item in parsed.get("items", []):
                valid_links = [
                    {"label": str(lk.get("label") or "阅读原文")[:24], "url": lk["url"]}
                    for lk in raw_item.get("links", [])
                    if isinstance(lk, dict) and lk.get("url") in allowed_urls
                ]
                if not valid_links or not raw_item.get("title") or not raw_item.get("summary"):
                    continue
                cat = raw_item.get("category", "")
                if cat not in ("companies", "blogs", "papers"):
                    continue
                item_id = hashlib.sha256(
                    (cat + "|" + raw_item.get("source", "") + "|" + valid_links[0]["url"]).encode()
                ).hexdigest()[:20]
                entry = {
                    "id": item_id,
                    "category": cat,
                    "source": raw_item.get("source", ""),
                    "date": raw_item.get("date") or today_str,
                    "bucket": "latest",
                    "title": raw_item["title"].strip(),
                    "summary": raw_item["summary"].strip(),
                    "takeaway": (raw_item.get("takeaway") or "").strip(),
                    "links": valid_links,
                }
                if raw_item.get("tag"):
                    entry["tag"] = raw_item["tag"].strip()
                curated.append(entry)
            if curated:
                print(f"Curated {len(curated)} Chinese items via {model}", flush=True)
                return curated
        except Exception as exc:
            last_err = f"{model}: {exc}"
            print(f"Gemini model {model} failed: {exc}", flush=True)
            continue
    raise RuntimeError(f"All Gemini models failed ({last_err})")


def load_existing_curated(today):
    path = ROOT / "latest.json"
    if not path.is_file():
        return None, []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None, []
    curated_items = []
    for item in data.get("items", []):
        if not (has_chinese(item.get("title", "")) and has_chinese(item.get("summary", ""))):
            continue
        try:
            d = datetime.fromisoformat(item["date"]).date()
            age = (today - d).days
        except Exception:
            age = 0
        if age >= 30:
            continue
        item = dict(item)
        if item.get("category") == "papers" and item.get("bucket") == "latest" and data.get("date") == today.isoformat():
            item["bucket"] = "latest"
        else:
            item["bucket"] = "latest" if age <= 0 else ("recent" if age < 7 else "all")
        curated_items.append(item)
    return data.get("date"), curated_items


def write_outputs(data: dict):
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    (ROOT / "latest.json").write_text(serialized, encoding="utf-8")
    output = ROOT / "_site"
    output.mkdir(exist_ok=True)
    (output / "latest.json").write_text(serialized, encoding="utf-8")
    shutil.copy(ROOT / "index.html", output / "index.html")


def main():
    today = datetime.now(ZONE).date()
    today_str = today.isoformat()
    existing_date, existing_items = load_existing_curated(today)
    has_key = bool(os.environ.get("GEMINI_API_KEY", "").strip())

    if not has_key and existing_items:
        print("GEMINI_API_KEY not set; preserving curated latest.json.", flush=True)
        write_outputs({"date": existing_date or today_str, "failed": [], "items": existing_items})
        return

    if (
        existing_date == today_str
        and any(i.get("bucket") == "latest" for i in existing_items)
        and os.environ.get("GITHUB_EVENT_NAME") == "push"
    ):
        print(f"Curated brief for {today_str} is already up to date; syncing _site.", flush=True)
        write_outputs({"date": today_str, "failed": [], "items": existing_items})
        return

    raw_candidates, failed = [], []
    seen_urls = set()

    for category, source, url in FEEDS:
        try:
            rows = read_feed(category, source, url, today)
            print(f"{source} ({url}): {len(rows)} candidates", flush=True)
            for r in rows:
                key = (r["category"], r["url"])
                if key not in seen_urls:
                    seen_urls.add(key)
                    raw_candidates.append(r)
        except Exception as exc:
            print(f"{source} ({url}) failed: {exc}", flush=True)
            if source not in failed:
                failed.append(source)

    try:
        for r in read_anthropic_sitemap(today):
            key = (r["category"], r["url"])
            if key not in seen_urls:
                seen_urls.add(key)
                raw_candidates.append(r)
    except Exception as exc:
        print(f"Anthropic sitemap failed: {exc}", flush=True)
        failed.append("Anthropic")

    try:
        for r in read_arxiv_recent(today):
            key = (r["category"], r["url"])
            if key not in seen_urls:
                seen_urls.add(key)
                raw_candidates.append(r)
    except Exception as exc:
        print(f"arXiv API failed: {exc}", flush=True)

    fresh_pool = [
        c for c in raw_candidates if (c["category"] in ("companies", "blogs") and c["age"] <= 1)
    ][:28] + [c for c in raw_candidates if c["category"] == "papers"][:15]

    if not fresh_pool and existing_items:
        write_outputs({"date": today_str, "failed": failed, "items": existing_items})
        return

    try:
        today_curated = curate_with_gemini(today_str, fresh_pool)
    except Exception as exc:
        print(f"Gemini curation error: {exc}", flush=True)
        if existing_items:
            write_outputs({"date": existing_date or today_str, "failed": failed, "items": existing_items})
            return
        raise

    new_urls = {lk["url"] for item in today_curated for lk in item.get("links", [])}
    merged = list(today_curated)
    for old_item in existing_items:
        old_urls = {lk["url"] for lk in old_item.get("links", [])}
        if old_urls & new_urls and old_item.get("category") == "companies":
            continue
        if old_item.get("bucket") == "latest" and old_item.get("category") != "x":
            old_item = dict(old_item, bucket="recent")
        merged.append(old_item)

    write_outputs({"date": today_str, "failed": failed, "items": merged})


if __name__ == "__main__":
    main()
