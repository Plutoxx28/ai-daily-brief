"""Build the static Pages site dynamically from sources.json using official feeds and Gemini."""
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
from urllib.parse import quote, urljoin, urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ZONE = ZoneInfo("Asia/Shanghai")

COMPANY_FEED_CATALOG = {
    "openai": ["https://openai.com/news/rss.xml"],
    "meta": ["https://engineering.fb.com/feed/"],
    "google deepmind": [
        "https://deepmind.google/blog/rss.xml",
        "https://blog.google/innovation-and-ai/technology/ai/rss/",
        "https://blog.google/innovation-and-ai/technology/developers-tools/rss/",
    ],
    "google": [
        "https://deepmind.google/blog/rss.xml",
        "https://blog.google/innovation-and-ai/technology/ai/rss/",
    ],
    "hugging face": ["https://huggingface.co/blog/feed.xml"],
    "huggingface": ["https://huggingface.co/blog/feed.xml"],
    "nvidia": ["https://blogs.nvidia.com/feed/"],
    "microsoft": ["https://blogs.microsoft.com/ai/feed/"],
    "microsoft ai": ["https://blogs.microsoft.com/ai/feed/"],
    "aws": ["https://aws.amazon.com/blogs/machine-learning/feed/"],
}

BLOG_FEED_CATALOG = {
    "google developers": ["https://developers.googleblog.com/feeds/posts/default?alt=rss"],
    "vercel blog": ["https://vercel.com/atom"],
    "uber engineering": ["https://www.uber.com/blog/engineering/rss/"],
    "openai engineering": ["https://openai.com/news/rss.xml"],
    "cloudflare blog": ["https://blog.cloudflare.com/rss/"],
    "stripe engineering": ["https://stripe.com/blog/feed.rss"],
    "meta engineering": ["https://engineering.fb.com/feed/"],
    "github blog": ["https://github.blog/engineering/feed/"],
}

GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
]


def load_sources_config() -> dict:
    path = ROOT / "sources.json"
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"companies": [], "blogs": [], "x": [], "papers": []}


def plain(value: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value or "")).split())


def has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def norm_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def canonical_article_key(url: str) -> str:
    """Normalize article URLs for cross-day dedup (strips query/fragment, unifies twitter/x and claude.com aliases)."""
    u = norm_url(url)
    if not u:
        return ""
    sp = urlsplit(u)
    host = (sp.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host in ("twitter.com", "mobile.twitter.com", "mobile.x.com"):
        host = "x.com"
    path = (sp.path or "").rstrip("/")
    # Unify Anthropic/Claude blog alias routes (/blog/<slug> <-> /resources/articles/<slug>)
    if host == "claude.com":
        m = re.match(r"^/(?:blog|resources/articles)/([^/]+)$", path, re.I)
        if m:
            path = f"/article/{m.group(1).lower()}"
    return f"{host}{path.lower()}"


def extract_publish_date_from_html(page_html: str):
    """Extract a real publication date (date object) from an article page's JSON-LD, meta tags, <time>, or English date."""
    if not page_html:
        return None
    head_chunk = page_html[:220000]
    # 1. JSON-LD datePublished (used by developers.googleblog.com and most modern blogs)
    for m in re.finditer(r'"datePublished"\s*:\s*"([^"]{8,40})"', head_chunk, re.I):
        raw_d = m.group(1).strip()
        dt = parse_dt(raw_d)
        if dt:
            return dt.astimezone(ZONE).date()
        try:
            return datetime.fromisoformat(raw_d[:10]).date()
        except ValueError:
            continue
    # 2. OpenGraph / article:published_time / publish-date meta tags
    for meta_m in re.finditer(r"<meta\b[^>]*>", head_chunk, re.I):
        tag = meta_m.group(0)
        if not re.search(r'\b(?:property|name)\s*=\s*["\'](?:article:published_time|og:published_time|publish[_-]?date|date|dc\.date(?:\.issued)?)["\']', tag, re.I):
            continue
        cm = re.search(r'\bcontent\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        if not cm:
            continue
        raw_d = cm.group(1).strip()
        dt = parse_dt(raw_d)
        if dt:
            return dt.astimezone(ZONE).date()
        try:
            return datetime.fromisoformat(raw_d[:10]).date()
        except ValueError:
            continue
    # 3. <time datetime="...">
    for tm in re.finditer(r'<time\b[^>]*\bdatetime\s*=\s*["\']([^"\']+)["\']', head_chunk[:80000], re.I):
        raw_d = tm.group(1).strip()
        dt = parse_dt(raw_d)
        if dt:
            return dt.astimezone(ZONE).date()
        try:
            return datetime.fromisoformat(raw_d[:10]).date()
        except ValueError:
            continue
    # 4. Visible English month date near top of article (e.g. DEC. 9, 2026)
    return parse_en_month_date(plain(head_chunk[:40000]))


def fetch_article_date_and_og(url: str) -> tuple:
    """Fetch an article page to obtain its real publish date and og:image when RSS omits item pubDate."""
    try:
        page_html = fetch_bytes(url, timeout=12).decode("utf-8", errors="ignore")
        return extract_publish_date_from_html(page_html), extract_og_image_from_html(page_html, url)
    except Exception:
        return None, ""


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
            "-A",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
            url,
        ]
    )


VALID_VISUAL_MOTIFS = (
    "cloud_agent",
    "bio_science",
    "workspace",
    "benchmark",
    "memory_graph",
    "search_corpus",
    "security_audit",
    "chip_compute",
    "model_release",
)


def is_valid_cover_image(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith("https://"):
        return False
    low = u.lower()
    skip_tokens = (
        "favicon",
        "apple-touch-icon",
        "site-icon",
        "gravatar",
        ".ico",
        "arxiv-logo",
        "twitter_logo",
        "default-avatar",
        "intercomcdn.com",
        "1x1",
        "pixel.",
    )
    if any(tok in low for tok in skip_tokens):
        return False
    return True


def extract_og_image_from_html(page_html: str, page_url: str) -> str:
    head = (page_html or "")[:200000]
    for meta_m in re.finditer(r"<meta\b[^>]*>", head, re.I):
        tag = meta_m.group(0)
        prop_m = re.search(
            r'\b(?:property|name)\s*=\s*["\'](og:image:secure_url|og:image|twitter:image:src|twitter:image)["\']',
            tag,
            re.I,
        )
        if not prop_m:
            continue
        content_m = re.search(r'\bcontent\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        if not content_m:
            continue
        raw_img = html.unescape(content_m.group(1)).strip()
        if not raw_img:
            continue
        resolved = urljoin(page_url, raw_img)
        if is_valid_cover_image(resolved):
            return resolved
    return ""


def fetch_og_image(url: str) -> str:
    u = (url or "").strip()
    if not u.startswith("https://"):
        return ""
    low = u.lower()
    host = urlsplit(u).netloc.lower()
    if low.endswith(".pdf") or any(h in host for h in ("arxiv.org", "x.com", "twitter.com")):
        return ""
    try:
        raw = fetch_bytes(u, timeout=12)
        return extract_og_image_from_html(raw.decode("utf-8", errors="ignore"), u)
    except Exception:
        return ""


def extract_arxiv_id(url: str) -> str:
    m = re.search(r"arxiv\.org/(?:abs|html|pdf)/(\d{4}\.\d{4,5})(?:v\d+)?", url or "", re.I)
    return m.group(1) if m else ""


def extract_arxiv_figure_from_html(page_html: str, arxiv_id: str) -> str:
    """Pick the best real figure (PNG/JPG/WebP/SVG with ltx_graphics) from an arXiv HTML paper."""
    if not page_html or not arxiv_id:
        return ""
    candidates = []
    for idx, m in enumerate(re.finditer(r"<(?:img|object)\b[^>]*\bltx_graphics\b[^>]*>", page_html[:1200000], re.I)):
        tag = m.group(0)
        src_m = re.search(r'\b(?:src|data)\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        if not src_m:
            continue
        raw_src = html.unescape(src_m.group(1)).strip()
        if not raw_src or raw_src.startswith("data:"):
            continue
        low = raw_src.lower()
        if any(bad in low for bad in ("arxiv-logo", "logo", "icon", "badge", "orcid", "license")):
            continue
        if raw_src.startswith("https://"):
            resolved = raw_src
        elif re.match(r"^\d{4}\.\d{4,5}(?:v\d+)?/", raw_src):
            resolved = f"https://arxiv.org/html/{raw_src}"
        else:
            resolved = urljoin(f"https://arxiv.org/html/{arxiv_id}/", raw_src)
        if not is_valid_cover_image(resolved):
            continue

        w_m = re.search(r'\bwidth\s*=\s*["\'](\d+)', tag, re.I)
        h_m = re.search(r'\bheight\s*=\s*["\'](\d+)', tag, re.I)
        w = int(w_m.group(1)) if w_m else 0
        h = int(h_m.group(1)) if h_m else 0
        if w and h:
            if w < 150 or h < 70:
                continue
            ratio = w / max(1, h)
            if ratio > 4.6 or ratio < 0.55:
                continue
        else:
            ratio = 1.78

        score = 0.0
        # Prefer early hero/overview architecture figures and ~16:9 ratios
        score += max(0.0, 20.0 - idx * 3.0)
        score -= abs(ratio - 1.78) * 6.0
        if re.search(r"overview|arch|framework|pipeline|system|method|intro|teaser|fig1|f1\b", low):
            score += 22.0
        if re.search(r"S1\.F1|F1\.g1", tag):
            score += 12.0
        if low.endswith((".png", ".jpg", ".jpeg", ".webp")):
            score += 6.0
        candidates.append((score, resolved))

    if not candidates:
        return ""
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def fetch_arxiv_figure(url: str) -> str:
    aid = extract_arxiv_id(url)
    if not aid:
        return ""
    try:
        raw = fetch_bytes(f"https://arxiv.org/html/{aid}", timeout=15)
        return extract_arxiv_figure_from_html(raw.decode("utf-8", errors="ignore"), aid)
    except Exception:
        return ""


def keyword_labels(raw_kws) -> list:
    out = []
    for kw in raw_kws or []:
        if isinstance(kw, dict):
            lbl = str(kw.get("label") or "").strip()
        else:
            lbl = str(kw or "").strip()
        if lbl:
            out.append(lbl)
    return out


def normalize_keywords(raw_kws, category: str = "", source: str = "") -> list:
    order_rank = {"company": 0, "model": 1, "product": 2}
    items = []
    seen = set()
    for kw in raw_kws or []:
        if isinstance(kw, dict):
            lbl = str(kw.get("label") or "").strip()[:22]
            ktype = str(kw.get("type") or "").strip().lower()
        else:
            lbl = str(kw or "").strip()[:22]
            ktype = ""
        if not lbl:
            continue
        if ktype not in order_rank:
            ktype = "product"
        key = lbl.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append({"label": lbl, "type": ktype})
    items.sort(key=lambda x: order_rank.get(x["type"], 2))
    return items[:4]


def infer_visual_motif(item: dict) -> str:
    title_kw = " ".join([item.get("title") or "", " ".join(keyword_labels(item.get("keywords")))]).lower()
    text = (title_kw + " " + (item.get("summary") or "")).lower()
    if any(k in title_kw for k in ("tpu", "gpu", "ironwood", "芯片", "moe", "算力集群")):
        return "chip_compute"
    if any(k in title_kw for k in ("bedrock", "aws", "托管 agent", "swarm", "orchestrator", "mcp")):
        return "cloud_agent"
    if any(k in title_kw for k in ("cellgemma", "细胞", "基因", "癌", "科研文献", "bio", "protein")):
        return "bio_science"
    if any(k in title_kw for k in ("漏洞", "cve-", "firmware", "固件", "安全", "控制原则", "verifier", "核验", "security", "safety")):
        return "security_audit"
    if any(k in text for k in ("穷举", "语料库", "mexas", "retrieval", "rag")):
        return "search_corpus"
    if any(k in title_kw for k in ("jarvis", "memory", "记忆", "evolink", "轨迹", "偏好")):
        return "memory_graph"
    if any(k in title_kw for k in ("project", "workspace", "usaciv", "知识库")):
        return "workspace"
    if item.get("category") == "papers" or any(k in text for k in ("bench", "评测", "skill")):
        return "benchmark"
    return "model_release"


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


def read_feed(category: str, source: str, url: str, today, paper_keywords=None, skip_keys=None):
    raw = fetch_bytes(url)
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    entries = root.findall(".//item") + root.findall(".//entry")
    if not entries:
        raise ValueError("empty feed")
    skip_set = skip_keys or set()
    items = []
    undated_probes = 0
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
        if source.lower() == "openai" and "/business/customer-stories/" in link:
            continue
        if category == "papers":
            hay = f"{title} {summary}"
            topics_low = " ".join(paper_keywords or []).lower()
            extra_pat = ""
            if paper_keywords:
                cleaned_kws = [re.escape(k) for k in paper_keywords if re.match(r"^[A-Za-z0-9_-]+$", k)]
                if cleaned_kws:
                    extra_pat = "|" + "|".join(cleaned_kws)
            is_eval_match = bool(
                re.search(rf"\b(agent|agents|agentic|skill|skills|rag|prompt{extra_pat})\b", hay, re.I)
                and re.search(r"\b(evaluat\w*|benchmark\w*|verif\w*|evolv\w*|evolution)\b", hay, re.I)
            )
            is_prompt_match = "prompt" in topics_low and bool(PROMPT_TOPIC_TITLE_RE.search(title))
            if not (is_eval_match or is_prompt_match):
                continue
        stamp = (
            entry.findtext("pubDate")
            or entry.findtext("published")
            or entry.findtext("updated")
            or entry.findtext("date")
            or ""
        )
        page_og = ""
        dt = parse_dt(stamp)
        if dt:
            date = dt.astimezone(ZONE).date()
        else:
            # Never fall back to channel <lastBuildDate>, which falsely stamps old posts as today.
            if category == "papers" or canonical_article_key(link) in skip_set or undated_probes >= 10:
                continue
            undated_probes += 1
            date, page_og = fetch_article_date_and_og(link)
            if not date:
                continue
        age = (today - date).days
        max_age = 7 if category == "papers" else 2
        if not -1 <= age <= max_age:
            continue
        img_url = ""
        for media_tag in ("content", "thumbnail", "enclosure"):
            for m_node in entry.findall(f".//{media_tag}"):
                cand_img = (m_node.get("url") or "").strip()
                m_type = (m_node.get("type") or "").lower()
                if media_tag == "enclosure" and m_type and not m_type.startswith("image/"):
                    continue
                if is_valid_cover_image(cand_img):
                    img_url = cand_img
                    break
            if img_url:
                break
        if not img_url and page_og:
            img_url = page_og
        row = dict(
            category=category,
            source=classify_paper_topic(title, summary, paper_keywords) if (category == "papers" and paper_keywords) else source,
            date=(today if age < 0 else date).isoformat(),
            age=max(0, age),
            title=title,
            summary=summary[:900],
            url=link,
        )
        if img_url:
            row["image"] = img_url
        items.append(row)
    return items


def try_custom_blog_feed(category: str, name: str, raw_url: str, today, skip_keys=None):
    base = (raw_url or "").strip().rstrip("/")
    if not base.startswith("http"):
        return []
    candidates = [base]
    if not base.endswith((".xml", ".rss", ".atom", "feed")):
        candidates.extend([f"{base}/rss.xml", f"{base}/feed.xml", f"{base}/feed", f"{base}/atom.xml"])
    for feed_url in candidates:
        try:
            rows = read_feed(category, name, feed_url, today, skip_keys=skip_keys)
            if rows:
                return rows
        except Exception:
            continue
    return []


def read_anthropic_sitemap(today, want_company: bool, want_blog: bool):
    if not (want_company or want_blog):
        return []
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
        path_parts = [p for p in urlsplit(loc).path.split("/") if p]
        if len(path_parts) < 2 or "/research/team/" in loc:
            continue
        dt = parse_dt(lastmod)
        if not dt:
            continue
        date = dt.astimezone(ZONE).date()
        age = (today - date).days
        if not -1 <= age <= 2:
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
        og_img = extract_og_image_from_html(page_html, loc)
        if not title:
            continue
        if want_company:
            rec = dict(
                category="companies",
                source="Anthropic",
                date=date_str,
                age=age,
                title=title,
                summary=summary[:800],
                url=loc,
            )
            if og_img:
                rec["image"] = og_img
            results.append(rec)
        if want_blog and ("/engineering/" in loc or "/research/" in loc):
            rec_b = dict(
                category="blogs",
                source="Anthropic Engineering",
                date=date_str,
                age=age,
                title=title,
                summary=summary[:800],
                url=loc,
            )
            if og_img:
                rec_b["image"] = og_img
            results.append(rec_b)
    return results


CLAUDE_ENG_HINT_RE = re.compile(
    r"\b(engineer\w*|agent\w*|code|coding|mcp|protocol|authorization|security|safeguard\w*|bedrock|aws|architect\w*|eval\w*|observability|harness|runtime|api|sdk|context|infra\w*)\b",
    re.I,
)


def parse_en_month_date(text: str):
    m = re.search(
        r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+(\d{1,2}),\s+(20\d{2})\b",
        text or "",
        re.I,
    )
    if not m:
        return None
    mon_raw, day_s, year_s = m.group(1)[:3].title(), m.group(2), m.group(3)
    try:
        return datetime.strptime(f"{mon_raw} {day_s} {year_s}", "%b %d %Y").date()
    except ValueError:
        return None


def parse_claude_blog_listing(page_html: str, today) -> list:
    """Extract recent (age <= 3d) article tuples (age, date_str, full_url, fallback_title) from claude.com/blog."""
    found = []
    seen = set()
    for m in re.finditer(r'<a\s+href="(/resources/articles/[a-z0-9-]+)"[^>]*>(.*?)</a>', page_html or "", re.I | re.S):
        rel = m.group(1).strip()
        full_url = f"https://claude.com{rel}"
        if full_url in seen:
            continue
        card_txt = plain(m.group(2))
        d = parse_en_month_date(card_txt)
        if not d:
            continue
        age = (today - d).days
        if not -1 <= age <= 2:
            continue
        seen.add(full_url)
        found.append((max(0, age), (today if age < 0 else d).isoformat(), full_url, card_txt[:220]))
    found.sort(key=lambda x: x[0])
    return found[:6]


def read_claude_blog(today, want_company: bool, want_blog: bool) -> list:
    if not (want_company or want_blog):
        return []
    listing_html = fetch_bytes("https://claude.com/blog", timeout=25).decode("utf-8", errors="ignore")
    candidates = parse_claude_blog_listing(listing_html, today)
    results = []
    for age, date_str, loc, fallback_txt in candidates:
        title, summary, og_img = "", "", ""
        try:
            page_html = fetch_bytes(loc, timeout=15).decode("utf-8", errors="ignore")
            title_m = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.I | re.S)
            desc_m = re.search(
                r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\'](.*?)["\']',
                page_html,
                re.I | re.S,
            )
            title = plain(title_m.group(1) if title_m else "").replace("| Claude", "").replace("| Anthropic", "").strip()
            summary = plain(desc_m.group(1) if desc_m else "")
            og_img = extract_og_image_from_html(page_html, loc)
        except Exception:
            title = fallback_txt
        if not title:
            continue
        if want_company:
            rec = dict(
                category="companies",
                source="Anthropic",
                date=date_str,
                age=age,
                title=title,
                summary=(summary or fallback_txt)[:800],
                url=loc,
            )
            if og_img:
                rec["image"] = og_img
            results.append(rec)
        if want_blog and CLAUDE_ENG_HINT_RE.search(f"{loc} {title} {summary}"):
            rec_b = dict(
                category="blogs",
                source="Anthropic Engineering",
                date=date_str,
                age=age,
                title=title,
                summary=(summary or fallback_txt)[:800],
                url=loc,
            )
            if og_img:
                rec_b["image"] = og_img
            results.append(rec_b)
    return results


def parse_meta_research_sitemap_xml(raw_xml: bytes, today) -> list:
    root = ET.fromstring(raw_xml)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    candidates = []
    for url_node in root.findall(".//url"):
        loc = (url_node.findtext("loc") or "").strip()
        lastmod = (url_node.findtext("lastmod") or "").strip()
        if not loc or not lastmod or "/blog/" not in loc:
            continue
        dt = parse_dt(lastmod)
        if not dt:
            try:
                d = datetime.fromisoformat(lastmod[:10]).date()
            except ValueError:
                continue
        else:
            d = dt.astimezone(ZONE).date()
        age = (today - d).days
        if not -1 <= age <= 2:
            continue
        candidates.append((max(0, age), (today if age < 0 else d).isoformat(), loc))
    candidates.sort(key=lambda x: x[0])
    return candidates[:5]


def read_meta_research_sitemap(today) -> list:
    raw = fetch_bytes("https://research.meta.ai/sitemap.xml", timeout=25)
    candidates = parse_meta_research_sitemap_xml(raw, today)
    results = []
    for age, date_str, loc in candidates:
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
        title = plain(title_m.group(1) if title_m else "").replace("| Meta", "").strip()
        summary = plain(desc_m.group(1) if desc_m else "")
        og_img = extract_og_image_from_html(page_html, loc)
        if not title:
            continue
        rec = dict(
            category="companies",
            source="Meta",
            date=date_str,
            age=age,
            title=title,
            summary=summary[:800],
            url=loc,
        )
        if og_img:
            rec["image"] = og_img
        results.append(rec)
    return results


DEFAULT_PAPER_BLOCKLIST = [
    "马尔可夫决策",
    "马尔可夫",
    "MDP",
    "Markov",
    "Markov Decision Process",
    "survey",
    "comprehensive review",
    "literature review",
    "position paper",
    "bibliometric",
]

MIN_EVAL_SCORE = 36.0

EVAL_TITLE_RE = re.compile(
    r"\b(bench\w*|eval\w*|audit\w*|verif\w*|judge\w*|leaderboard\w*|harness\w*|measur\w*|taxonom\w*|failure\w*|simulat\w*|critic\w*|reward\s+model\w*|rubric\w*|scoring)\b",
    re.I,
)
EVAL_BODY_RE = re.compile(
    r"\b(new\s+benchmark|propose\s+(?:a|an)\s+[\w\-\s]{0,24}benchmark|introduce\s+[\w\-\s]{0,24}benchmark|llm-as-a-judge|agent-as-a-verifier|leaderboard|agent\s+harness|eval\s+suite|evaluation\s+benchmark|evaluation\s+framework|test\s+suite|failure\s+mode|user\s+simulator)\b",
    re.I,
)
PROMPT_TOPIC_TITLE_RE = re.compile(
    r"\b(prompt\s+(?:optimiz\w*|engineer\w*|tun\w*|evolv\w*|evolution|search|refin\w*|design|compress\w*|rewrit\w*|learn\w*|generat\w*)|auto(?:matic|mated)?\s+prompt\w*|meta[- ]?prompt\w*|system\s+prompt\w*|dspy|gepa|提示词优化|提示词工程)\b",
    re.I,
)
PROMPT_TOPIC_BODY_RE = re.compile(
    r"\b(prompt\s+optimiz\w*|automatic\s+prompt|prompt\s+evolution|meta[- ]?prompt\w*|system\s+prompt\s+(?:optimiz\w*|design|tun\w*)|dspy)\b",
    re.I,
)
SKILL_TOPIC_RE = re.compile(r"\b(skill|skills|antiskill\w*|skillbench|skill\w*\s+(?:eval\w*|evol\w*|bench\w*|extract\w*|distill\w*|librar\w*))\b", re.I)
RAG_TOPIC_RE = re.compile(r"\b(rag|retrieval[- ]augmented)\b", re.I)
MULTI_AGENT_TOPIC_RE = re.compile(r"\b(multi[- ]?agent\w*|agent\s+swarm|collaborative\s+agents?)\b", re.I)


def matches_paper_scope(title: str, summary: str, enabled_paper_topics: list) -> bool:
    hay = f"{title} {summary}"
    if EVAL_TITLE_RE.search(title) or EVAL_BODY_RE.search(hay):
        return True
    topics_low = " ".join(enabled_paper_topics or []).lower()
    if "prompt" in topics_low and (PROMPT_TOPIC_TITLE_RE.search(title) or PROMPT_TOPIC_BODY_RE.search(hay)):
        return True
    return False


def classify_paper_topic(title: str, summary: str, enabled_paper_topics: list) -> str:
    """Assign the best matching enabled paper topic based on actual paper content (never blindly index 0)."""
    topics = [str(t).strip() for t in (enabled_paper_topics or []) if str(t).strip()]
    if not topics:
        return "Agent 评测"
    prompt_t = next((t for t in topics if "prompt" in t.lower() or "提示词" in t), "")
    skill_t = next((t for t in topics if "skill" in t.lower() or "技能" in t), "")
    rag_t = next((t for t in topics if "rag" in t.lower() or "检索" in t), "")
    multi_t = next((t for t in topics if "multi-agent" in t.lower() or "multi agent" in t.lower() or "多智能体" in t), "")
    agent_t = next((t for t in topics if "agent" in t.lower() and t != multi_t), "") or next(
        (t for t in topics if "agent" in t.lower()), ""
    )
    fallback_t = agent_t or skill_t or topics[0]

    # 1. Strong title-first classification
    if prompt_t and PROMPT_TOPIC_TITLE_RE.search(title or ""):
        return prompt_t
    if skill_t and SKILL_TOPIC_RE.search(title or ""):
        return skill_t
    if rag_t and RAG_TOPIC_RE.search(title or ""):
        return rag_t
    if multi_t and MULTI_AGENT_TOPIC_RE.search(title or ""):
        return multi_t

    # 2. Body-level classification
    body = summary or ""
    if prompt_t and PROMPT_TOPIC_BODY_RE.search(body) and not SKILL_TOPIC_RE.search(title or ""):
        return prompt_t
    if rag_t and RAG_TOPIC_RE.search(body):
        return rag_t
    if multi_t and MULTI_AGENT_TOPIC_RE.search(body):
        return multi_t
    if skill_t and SKILL_TOPIC_RE.search(body):
        return skill_t

    return fallback_t
TOP_ORG_RE = re.compile(
    r"\b(openai|anthropic|google|deepmind|meta|microsoft|arena|lmsys|metr|epoch\s*ai|scale\s*ai|seal|allenai|ai2|stanford|cmu|carnegie mellon|berkeley|mit|tsinghua|peking|alibaba|qwen|bytedance|deepseek|mila|eth zurich|oxford|cambridge|nvidia|apple|aws|amazon|princeton|harvard|nyu|hugging\s*face)\b",
    re.I,
)
PEER_VENUE_RE = re.compile(
    r"\b(?:(?:accepted\s+(?:at|to|by|for)|published\s+(?:at|in)|to\s+appear\s+(?:at|in)|oral\s+at|spotlight\s+at)[^.;]{0,40}\b(?:neurips|nips|icml|iclr|acl|emnlp|naacl|colm|aaai|cvpr|iccv|eccv|sosp|osdi|sigmod|vldb|icse|fse|ase|ccs|ndss|usenix|nature|science)\b|\b(?:neurips|icml|iclr|acl|emnlp|naacl|colm|aaai|cvpr|sosp|osdi|icse|fse)\s*20\d{2}\s*(?:oral|spotlight|best\s+paper|main|findings|accepted)?\b)",
    re.I,
)
COMING_SOON_CODE_RE = re.compile(
    r"\b(?:code|benchmark|dataset|repo\w*|implementation)\s+(?:will\s+be|to\s+be)\s+(?:released|available|open[- ]?sourced|published|made\s+available)\b|\bcoming\s+soon\b|\bupon\s+acceptance\b",
    re.I,
)


def matches_paper_blocklist(text: str, blocklist: list) -> str:
    """Return the matched blocklist term if text contains any blocked term, else empty string."""
    if not text or not blocklist:
        return ""
    for raw_term in blocklist:
        term = str(raw_term or "").strip()
        if not term:
            continue
        # ASCII/latin terms use word boundaries so 'MDP' doesn't match inside unrelated words
        if re.match(r"^[A-Za-z0-9][A-Za-z0-9\s\-_]*[A-Za-z0-9]$", term) or re.match(r"^[A-Za-z0-9]+$", term):
            pat = r"\b" + re.escape(term).replace(r"\ ", r"\s+") + r"\b"
            if re.search(pat, text, re.I):
                return term
        else:
            if term.lower() in text.lower():
                return term
    return ""


def extract_peer_venue(comment: str) -> str:
    if not comment:
        return ""
    m = PEER_VENUE_RE.search(comment)
    if not m:
        return ""
    return plain(m.group(0))[:48]


def decode_js_str(raw: str) -> str:
    try:
        return json.loads('"' + raw + '"')
    except Exception:
        return raw.replace('\\"', '"').replace("\\n", " ")


def parse_alphaxiv_explore_html(page_html: str, today, enabled_paper_topics: list) -> list:
    if not page_html or not enabled_paper_topics:
        return []

    # 1. Extract paper-version metadata (sourceId, date, title, abstract)
    vers = {}
    ver_pat = re.compile(
        r'sourceId:"(\d{4}\.\d{4,5})",firstPublicationDate:\$R\[\d+\]=new Date\("([^"]+)"\)[^\}]{0,220}?title:"((?:\\.|[^"\\])*)",abstract:"((?:\\.|[^"\\])*)"'
    )
    for m in ver_pat.finditer(page_html):
        aid = m.group(1)
        if aid not in vers:
            vers[aid] = (
                m.group(2),
                plain(decode_js_str(m.group(3))),
                plain(decode_js_str(m.group(4))),
            )

    # 2. Extract group-level metrics & organization by universalId
    mets = {}
    met_pat = re.compile(
        r'universalId:"(\d{4}\.\d{4,5})"[^\}]{0,1200}?metrics:\$R\[\d+\]=\{commentsCount:(\d+|null),totalVotes:(\d+),publicTotalVotes:(\d+),visitsCount:\$R\[\d+\]=\{[^\}]+last7Days:(\d+)'
    )
    for m in met_pat.finditer(page_html):
        aid = m.group(1)
        cc = 0 if m.group(2) == "null" else int(m.group(2))
        pv = max(int(m.group(3)), int(m.group(4)))
        v7 = int(m.group(5))
        tail = page_html[m.end() : m.end() + 450]
        org_m = re.search(r'organizationInfo:\$R\[\d+\]=\[\$R\[\d+\]=\{name:"([^"]+)"', tail)
        org_name = org_m.group(1) if org_m else ""
        mets[aid] = (cc, pv, v7, org_name)

    items = []
    for aid, (stamp, title, summary) in vers.items():
        if not title:
            continue
        hay = f"{title} {summary}"
        if not matches_paper_scope(title, summary, enabled_paper_topics):
            continue
        dt = parse_dt(stamp)
        date = dt.astimezone(ZONE).date() if dt else today
        age = max(0, (today - date).days)
        if age > 7:
            continue
        cc, pv, v7, org_name = mets.get(aid, (0, 0, 0, ""))
        items.append(
            dict(
                category="papers",
                source=classify_paper_topic(title, summary, enabled_paper_topics),
                date=(today if (today - date).days < 0 else date).isoformat(),
                age=age,
                title=title,
                summary=summary[:900],
                url=f"https://arxiv.org/abs/{aid}",
                arxiv_id=aid,
                from_alphaxiv=True,
                alphaxiv_comments=cc,
                alphaxiv_votes=pv,
                alphaxiv_views_7d=v7,
                organization=org_name,
            )
        )
    return items


def read_alphaxiv_trending(today, enabled_paper_topics: list) -> list:
    if not enabled_paper_topics:
        return []
    raw = fetch_bytes("https://www.alphaxiv.org/explore", timeout=25)
    return parse_alphaxiv_explore_html(raw.decode("utf-8", errors="ignore"), today, enabled_paper_topics)


def parse_alphaxiv_paper_metrics(page_html: str) -> tuple:
    """Return (comments_count, public_votes, views_7d) from an alphaXiv /abs/{id} SSR HTML page."""
    m = re.search(
        r'metrics:\$R\[\d+\]=\{commentsCount:(\d+|null),totalVotes:(\d+),publicTotalVotes:(\d+),visitsCount:\$R\[\d+\]=\{[^\}]+last7Days:(\d+)',
        page_html or "",
    )
    if not m:
        return 0, 0, 0
    cc = 0 if m.group(1) == "null" else int(m.group(1))
    pv = max(int(m.group(2)), int(m.group(3)))
    v7 = int(m.group(4))
    return cc, pv, v7


def fetch_alphaxiv_paper_metrics(arxiv_id: str) -> tuple:
    if not arxiv_id:
        return 0, 0, 0
    try:
        raw = fetch_bytes(f"https://www.alphaxiv.org/abs/{arxiv_id}", timeout=8)
        return parse_alphaxiv_paper_metrics(raw.decode("utf-8", errors="ignore"))
    except Exception:
        return 0, 0, 0


def read_hf_daily_papers(today, enabled_paper_topics: list):
    if not enabled_paper_topics:
        return []
    raw = fetch_bytes("https://huggingface.co/api/daily_papers?limit=50", timeout=25)
    rows = json.loads(raw.decode("utf-8", errors="ignore"))
    items = []
    for row in rows if isinstance(rows, list) else []:
        p = row.get("paper") or {}
        aid = str(p.get("id") or "").strip()
        title = plain(p.get("title") or row.get("title") or "")
        summary = plain(p.get("summary") or row.get("summary") or "")
        if not aid or not title:
            continue
        # Keep papers with clear evaluation / benchmark / verification or enabled prompt optimization focus
        if not matches_paper_scope(title, summary, enabled_paper_topics):
            continue
        stamp = p.get("publishedAt") or row.get("publishedAt") or p.get("submittedOnDailyAt") or ""
        dt = parse_dt(stamp)
        date = dt.astimezone(ZONE).date() if dt else today
        age = max(0, (today - date).days)
        if age > 7:
            continue
        org_obj = row.get("organization") or p.get("organization") or {}
        org_name = (org_obj.get("fullname") or org_obj.get("name") or "") if isinstance(org_obj, dict) else ""
        items.append(
            dict(
                category="papers",
                source=classify_paper_topic(title, summary, enabled_paper_topics),
                date=(today if (today - date).days < 0 else date).isoformat(),
                age=age,
                title=title,
                summary=summary[:900],
                url=f"https://arxiv.org/abs/{aid}",
                arxiv_id=aid,
                from_hf=True,
                hf_upvotes=int(p.get("upvotes") or 0),
                hf_comments=int(row.get("numComments") or 0),
                github_repo=(p.get("githubRepo") or "").strip(),
                github_stars=int(p.get("githubStars") or 0),
                organization=org_name.strip(),
            )
        )
    return items


def read_arxiv_recent(today, enabled_paper_topics: list):
    if not enabled_paper_topics:
        return []
    clauses = [
        '"agent evaluation"',
        '"agent benchmark"',
        '"agentic benchmark"',
        '"skill evolution"',
        '"skill evaluation"',
        '"self-evolving agents"',
        '"agent-as-a-verifier"',
        '"LLM-as-a-Judge"',
        '"coding benchmark"',
        '"user simulator"',
    ]
    for topic in enabled_paper_topics:
        if "rag" in topic.lower():
            clauses.append('"RAG evaluation"')
        if "multi-agent" in topic.lower():
            clauses.append('"multi-agent benchmark"')
        if "prompt" in topic.lower() or "提示词" in topic:
            clauses.extend(['"prompt optimization"', '"automatic prompt"', '"system prompt"'])
    query = "all:(" + " OR ".join(dict.fromkeys(clauses)) + ")"
    api_url = (
        "https://export.arxiv.org/api/query?search_query="
        + quote(query)
        + "&sortBy=submittedDate&sortOrder=descending&max_results=25"
    )
    raw = fetch_bytes(api_url, timeout=30)
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    items = []
    for entry in root.findall(".//entry"):
        title = plain(entry.findtext("title") or "")
        summary = plain(entry.findtext("summary") or "")
        comment = plain(entry.findtext("comment") or "")
        entry_id = (entry.findtext("id") or "").strip()
        dt = parse_dt(entry.findtext("published") or entry.findtext("updated") or "")
        if not title or not entry_id or not dt:
            continue
        arxiv_url = entry_id.replace("http://", "https://")
        aid = extract_arxiv_id(arxiv_url)
        date = dt.astimezone(ZONE).date()
        age = (today - date).days
        if not -1 <= age <= 7:
            continue
        row = dict(
            category="papers",
            source=classify_paper_topic(title, summary, enabled_paper_topics),
            date=(today if age < 0 else date).isoformat(),
            age=max(0, age),
            title=title,
            summary=summary[:900],
            url=f"https://arxiv.org/abs/{aid}" if aid else arxiv_url,
            arxiv_id=aid,
        )
        if comment:
            row["arxiv_comment"] = comment[:220]
        items.append(row)
    return items


def fetch_arxiv_metadata_batch(arxiv_ids: list) -> dict:
    """Batch-fetch arXiv title, summary, published date, and comment (peer venue) in 1 API call."""
    clean_ids = list(dict.fromkeys(aid for aid in arxiv_ids if re.match(r"^\d{4}\.\d{4,5}$", str(aid or ""))))[:20]
    if not clean_ids:
        return {}
    try:
        raw = fetch_bytes("https://export.arxiv.org/api/query?id_list=" + ",".join(clean_ids), timeout=20)
        root = ET.fromstring(raw)
        for node in root.iter():
            node.tag = node.tag.rsplit("}", 1)[-1]
        out = {}
        for entry in root.findall(".//entry"):
            eid = (entry.findtext("id") or "").strip()
            aid = extract_arxiv_id(eid)
            if not aid:
                continue
            out[aid] = {
                "title": plain(entry.findtext("title") or ""),
                "summary": plain(entry.findtext("summary") or ""),
                "comment": plain(entry.findtext("comment") or ""),
                "published": (entry.findtext("published") or entry.findtext("updated") or "").strip(),
            }
        return out
    except Exception:
        return {}


def parse_hn_arxiv_hits(hits: list) -> dict:
    """Return {arxiv_id: (points, num_comments, hn_title, hn_url)} from HN Algolia story hits."""
    by_aid = {}
    for h in hits or []:
        if not isinstance(h, dict):
            continue
        url = str(h.get("url") or "").strip()
        aid = extract_arxiv_id(url)
        if not aid:
            continue
        pts = int(h.get("points") or 0)
        cm = int(h.get("num_comments") or 0)
        oid = str(h.get("objectID") or "").strip()
        hn_url = f"https://news.ycombinator.com/item?id={oid}" if oid else ""
        title = plain(h.get("title") or "")
        prev = by_aid.get(aid)
        if not prev or pts > prev[0]:
            by_aid[aid] = (pts, cm, title, hn_url)
    return by_aid


def read_hn_arxiv_eval_papers(today, enabled_paper_topics: list) -> list:
    """Discover recent (<=7d) arXiv eval papers with strong Hacker News engineering engagement."""
    if not enabled_paper_topics:
        return []
    url = "https://hn.algolia.com/api/v1/search_by_date?query=arxiv.org&tags=story&numericFilters=points%3E%3D20&hitsPerPage=35"
    raw = fetch_bytes(url, timeout=20)
    data = json.loads(raw.decode("utf-8", errors="ignore"))
    by_aid = parse_hn_arxiv_hits(data.get("hits") or [])
    if not by_aid:
        return []
    # Only query arXiv for recent-year IDs (e.g. YYMM within current/prev month)
    yymm_prefix = today.strftime("%y")
    recent_aids = [aid for aid in by_aid if aid.startswith(yymm_prefix)]
    if not recent_aids:
        return []
    meta_map = fetch_arxiv_metadata_batch(recent_aids)
    items = []
    for aid, meta in meta_map.items():
        pts, cm, hn_title, hn_url = by_aid[aid]
        title = meta.get("title") or hn_title
        summary = meta.get("summary") or ""
        comment = meta.get("comment") or ""
        dt = parse_dt(meta.get("published") or "")
        date = dt.astimezone(ZONE).date() if dt else today
        age = (today - date).days
        if not -1 <= age <= 7:
            continue
        if not matches_paper_scope(title, summary, enabled_paper_topics):
            continue
        row = dict(
            category="papers",
            source=classify_paper_topic(title, summary, enabled_paper_topics),
            date=(today if age < 0 else date).isoformat(),
            age=max(0, age),
            title=title,
            summary=summary[:900],
            url=f"https://arxiv.org/abs/{aid}",
            arxiv_id=aid,
            from_hn=True,
            hn_points=pts,
            hn_comments=cm,
            hn_url=hn_url,
        )
        if comment:
            row["arxiv_comment"] = comment[:220]
        items.append(row)
    return items


def fetch_hn_paper_metrics(arxiv_id: str) -> tuple:
    """Return (hn_points, hn_comments) for a specific arXiv ID via HN Algolia."""
    if not arxiv_id:
        return 0, 0
    try:
        raw = fetch_bytes(
            f"https://hn.algolia.com/api/v1/search?query={quote(arxiv_id)}&tags=story&hitsPerPage=5",
            timeout=8,
        )
        data = json.loads(raw.decode("utf-8", errors="ignore"))
        best_pts, best_cm = 0, 0
        for h in data.get("hits") or []:
            if extract_arxiv_id(str(h.get("url") or "")) == arxiv_id:
                pts = int(h.get("points") or 0)
                cm = int(h.get("num_comments") or 0)
                if pts > best_pts:
                    best_pts, best_cm = pts, cm
        return best_pts, best_cm
    except Exception:
        return 0, 0


def score_eval_record(rec: dict, want_agent: bool, want_skill: bool, want_prompt: bool = False) -> float:
    title = rec.get("title", "")
    summary = rec.get("summary", "")
    comment = rec.get("arxiv_comment", "")
    hay = f"{title} {summary}"
    score = 0.0

    # 1. Pure Evaluation or Prompt Optimization Focus (Title match >> Abstract mention)
    if EVAL_TITLE_RE.search(title) or (want_prompt and PROMPT_TOPIC_TITLE_RE.search(title)):
        score += 30.0
    elif EVAL_BODY_RE.search(summary) or (want_prompt and PROMPT_TOPIC_BODY_RE.search(summary)):
        score += 8.0

    # 2. Target Domain Alignment (Agent / Skill / Prompt / Tool / Coding eval)
    if want_agent and re.search(r"\b(agent|agents|agentic|tool-use|tool use|coding|swe-bench|terminal-bench)\b", title, re.I):
        score += 14.0
    elif want_agent and re.search(r"\b(agent|agents|agentic)\b", summary, re.I):
        score += 6.0
    if want_skill and SKILL_TOPIC_RE.search(hay):
        score += 12.0
    if want_prompt and PROMPT_TOPIC_TITLE_RE.search(title):
        score += 14.0
    elif want_prompt and PROMPT_TOPIC_BODY_RE.search(summary):
        score += 8.0

    # 3. Hacker News Engineering Signal (high anti-fluff trust)
    hn_pts = int(rec.get("hn_points") or 0)
    hn_cm = int(rec.get("hn_comments") or 0)
    has_hn = hn_pts >= 20 or hn_cm >= 10
    if has_hn:
        score += 10.0 + min(16.0, hn_pts * 0.15) + min(8.0, hn_cm * 0.25)

    # 4. Peer-Reviewed Top Venue from arXiv <comment>
    venue = extract_peer_venue(comment)
    if venue:
        score += 18.0
        if re.search(r"\b(oral|spotlight|best\s+paper)\b", comment, re.I):
            score += 4.0

    # 5. Hugging Face Daily Papers (capped lower to prevent upvote-farming domination)
    if rec.get("from_hf"):
        up = int(rec.get("hf_upvotes") or 0)
        cm = int(rec.get("hf_comments") or 0)
        score += 6.0 + min(14.0, up * 0.4) + min(4.0, cm * 0.8)

    # 6. AlphaXiv Inline Discussion (inline comments weighted higher than raw votes/views)
    ax_cm = int(rec.get("alphaxiv_comments") or 0)
    ax_v = int(rec.get("alphaxiv_votes") or 0)
    ax_views = int(rec.get("alphaxiv_views_7d") or 0)
    if rec.get("from_alphaxiv") or ax_cm > 0 or ax_v > 0 or ax_views >= 80:
        if rec.get("from_alphaxiv"):
            score += 4.0
        score += min(16.0, ax_cm * 4.0) + min(10.0, ax_v * 0.25) + min(6.0, ax_views / 200.0)

    # 7. Real Open-Source Eval Code / Public Dataset (guard against 'coming soon' vaporware)
    has_hf_dataset = bool(re.search(r"huggingface\.co/datasets/", summary, re.I))
    has_code_url = bool(rec.get("github_repo")) or bool(re.search(r"github\.com/", summary, re.I))
    is_coming_soon = bool(COMING_SOON_CODE_RE.search(summary)) and not (rec.get("github_repo") or has_hf_dataset)
    stars = int(rec.get("github_stars") or 0)
    has_verified_code = (has_code_url or has_hf_dataset) and not is_coming_soon
    if has_verified_code:
        score += 12.0
    elif is_coming_soon:
        score -= 4.0
    if has_hf_dataset:
        score += 6.0
    if stars >= 200:
        score += 12.0
    elif stars >= 20:
        score += 6.0

    # 8. Authoritative Eval Org / Lab Signal + Freshness
    org = rec.get("organization") or ""
    has_top_org = bool(TOP_ORG_RE.search(f"{org} {summary[:260]}"))
    if has_top_org:
        score += 14.0
    age = int(rec.get("age") or 0)
    if age <= 2:
        score += 6.0
    elif age <= 5:
        score += 3.0

    # 9. Anti-Fluff Penalty: HF-only hype paper with no real code, no top org, no venue, and no HN signal
    if rec.get("from_hf") and not (has_verified_code or has_top_org or venue or has_hn):
        score -= 12.0

    rec["eval_score"] = round(score, 1)
    signals = []
    if has_hn:
        signals.append(f"Hacker News ({hn_pts} pts, {hn_cm} comments)")
    if venue:
        signals.append(f"Peer-reviewed: {venue}")
    if rec.get("from_hf"):
        signals.append(f"HF Daily Papers ({rec.get('hf_upvotes', 0)} upvotes)")
    if rec.get("from_alphaxiv") or ax_cm > 0 or ax_v > 0 or ax_views >= 80:
        ax_parts = []
        if ax_cm:
            ax_parts.append(f"{ax_cm} inline comments")
        if ax_v:
            ax_parts.append(f"{ax_v} votes")
        if ax_views:
            ax_parts.append(f"{ax_views} 7d views")
        signals.append("AlphaXiv (" + (", ".join(ax_parts) if ax_parts else "trending") + ")")
    if org:
        signals.append(org)
    if has_verified_code:
        signals.append(f"open-source code ({stars} stars)" if stars else "open-source code/dataset")
    if signals:
        rec["signals"] = " | ".join(signals)
    return rec["eval_score"]


def rank_eval_papers(
    paper_candidates: list,
    enabled_paper_topics: list,
    exclude_arxiv_ids: set,
    paper_blocklist: list = None,
    enrich_alphaxiv: bool = True,
) -> list:
    """Merge HN + HF Daily Papers + AlphaXiv + arXiv RSS + arXiv API by arXiv ID, drop blocked/fluff papers, and rank."""
    blocklist = paper_blocklist if paper_blocklist is not None else DEFAULT_PAPER_BLOCKLIST
    merged = {}
    blocked_count = 0
    for c in paper_candidates:
        hay_block = f"{c.get('title', '')} {c.get('summary', '')}"
        if matches_paper_blocklist(hay_block, blocklist):
            blocked_count += 1
            continue
        aid = c.get("arxiv_id") or extract_arxiv_id(c.get("url", ""))
        key = aid or norm_url(c.get("url", ""))
        if not key:
            continue
        if aid and aid in exclude_arxiv_ids:
            continue
        if key not in merged:
            merged[key] = dict(c, arxiv_id=aid)
        else:
            cur = merged[key]
            if c.get("from_hn"):
                cur["from_hn"] = True
                cur["hn_points"] = max(cur.get("hn_points", 0), c.get("hn_points", 0))
                cur["hn_comments"] = max(cur.get("hn_comments", 0), c.get("hn_comments", 0))
                if c.get("hn_url") and not cur.get("hn_url"):
                    cur["hn_url"] = c["hn_url"]
            if c.get("from_hf"):
                cur["from_hf"] = True
                cur["hf_upvotes"] = max(cur.get("hf_upvotes", 0), c.get("hf_upvotes", 0))
                cur["hf_comments"] = max(cur.get("hf_comments", 0), c.get("hf_comments", 0))
            if c.get("from_alphaxiv"):
                cur["from_alphaxiv"] = True
                cur["alphaxiv_comments"] = max(cur.get("alphaxiv_comments", 0), c.get("alphaxiv_comments", 0))
                cur["alphaxiv_votes"] = max(cur.get("alphaxiv_votes", 0), c.get("alphaxiv_votes", 0))
                cur["alphaxiv_views_7d"] = max(cur.get("alphaxiv_views_7d", 0), c.get("alphaxiv_views_7d", 0))
            if c.get("arxiv_comment") and not cur.get("arxiv_comment"):
                cur["arxiv_comment"] = c["arxiv_comment"]
            if c.get("github_repo") and not cur.get("github_repo"):
                cur["github_repo"] = c["github_repo"]
            cur["github_stars"] = max(cur.get("github_stars", 0), c.get("github_stars", 0))
            if c.get("organization") and not cur.get("organization"):
                cur["organization"] = c["organization"]
            if len(c.get("summary", "")) > len(cur.get("summary", "")):
                cur["summary"] = c["summary"]

    topic_words = " ".join(enabled_paper_topics).lower()
    want_skill = "skill" in topic_words or "技能" in topic_words
    want_agent = "agent" in topic_words
    want_prompt = "prompt" in topic_words or "提示词" in topic_words

    scored = list(merged.values())
    for rec in scored:
        rec["source"] = classify_paper_topic(rec.get("title", ""), rec.get("summary", ""), enabled_paper_topics)
        score_eval_record(rec, want_agent, want_skill, want_prompt)
    scored.sort(key=lambda x: (x.get("eval_score", 0), x.get("hn_points", 0), -x.get("age", 99)), reverse=True)

    # Enrich top 12 candidates with arXiv peer-review comments, live AlphaXiv discussion, and Hacker News scores
    if enrich_alphaxiv and scored:
        top_slice = scored[:12]
        missing_comment_ids = [r["arxiv_id"] for r in top_slice if r.get("arxiv_id") and not r.get("arxiv_comment")]
        arxiv_meta_batch = fetch_arxiv_metadata_batch(missing_comment_ids) if missing_comment_ids else {}
        for rec in top_slice:
            aid = rec.get("arxiv_id")
            if not aid:
                continue
            changed = False
            if aid in arxiv_meta_batch and arxiv_meta_batch[aid].get("comment"):
                rec["arxiv_comment"] = arxiv_meta_batch[aid]["comment"][:220]
                changed = True
            cc, pv, v7 = fetch_alphaxiv_paper_metrics(aid)
            if cc or pv or v7:
                rec["alphaxiv_comments"] = max(int(rec.get("alphaxiv_comments") or 0), cc)
                rec["alphaxiv_votes"] = max(int(rec.get("alphaxiv_votes") or 0), pv)
                rec["alphaxiv_views_7d"] = max(int(rec.get("alphaxiv_views_7d") or 0), v7)
                changed = True
            if not rec.get("from_hn"):
                hn_pts, hn_cm = fetch_hn_paper_metrics(aid)
                if hn_pts or hn_cm:
                    rec["hn_points"] = max(int(rec.get("hn_points") or 0), hn_pts)
                    rec["hn_comments"] = max(int(rec.get("hn_comments") or 0), hn_cm)
                    changed = True
            if changed:
                score_eval_record(rec, want_agent, want_skill, want_prompt)
        scored.sort(
            key=lambda x: (
                x.get("eval_score", 0),
                x.get("hn_points", 0) + x.get("alphaxiv_comments", 0) * 5,
                -x.get("age", 99),
            ),
            reverse=True,
        )

    qualified = [r for r in scored if r.get("eval_score", 0) >= MIN_EVAL_SCORE]
    if blocked_count:
        print(f"Paper blocklist filtered out {blocked_count} candidates; {len(qualified)}/{len(scored)} met MIN_EVAL_SCORE={MIN_EVAL_SCORE}", flush=True)
    return qualified[:25]


def extract_json_object(raw_text: str):
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def ensure_single_lead(items: list) -> list:
    """Guarantee at most one non-paper item is flagged is_lead=True and placed first."""
    cat_rank = {"companies": 3, "blogs": 2, "x": 1, "papers": 0}
    non_papers = [it for it in items if it.get("category") != "papers"]
    if not non_papers:
        for it in items:
            it.pop("is_lead", None)
        return items

    flagged = [it for it in non_papers if it.get("is_lead")]
    if flagged:
        chosen = max(
            flagged,
            key=lambda it: (cat_rank.get(it.get("category", ""), 0), len(it.get("links") or []), len(it.get("summary") or "")),
        )
    else:
        chosen = max(
            non_papers,
            key=lambda it: (cat_rank.get(it.get("category", ""), 0), len(it.get("links") or []), len(it.get("summary") or "")),
        )

    for it in items:
        if it is chosen:
            it["is_lead"] = True
        else:
            it.pop("is_lead", None)

    return [chosen] + [it for it in items if it is not chosen]


def normalize_x_url(raw_url: str) -> tuple:
    """Validate and normalize an X/Twitter status or X Article URL. Returns (clean_url, handle_lower, item_id) or ('', '', '')."""
    u = (raw_url or "").strip()
    m_i = re.match(
        r"^https?://(?:(?:www|mobile)\.)?(?:x\.com|twitter\.com)/i/(?:web/)?(status|article|articles)/(\d+)",
        u,
        re.I,
    )
    if m_i:
        kind, item_id = m_i.group(1).lower(), m_i.group(2)
        if kind == "articles":
            kind = "article"
        return f"https://x.com/i/{kind}/{item_id}", "", item_id
    m = re.match(
        r"^https?://(?:(?:www|mobile)\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)/(status|article|articles)/(\d+)",
        u,
        re.I,
    )
    if m:
        handle, kind, item_id = m.group(1), m.group(2).lower(), m.group(3)
        if kind == "articles":
            kind = "article"
        return f"https://x.com/{handle}/{kind}/{item_id}", handle.lower(), item_id
    return "", "", ""


def extract_first_img_from_html(raw_html: str) -> str:
    for m in re.finditer(r'<img\b[^>]*\bsrc\s*=\s*["\']([^"\']+)["\']', raw_html or "", re.I):
        cand = html.unescape(m.group(1)).strip()
        low = cand.lower()
        if any(skip in low for skip in ("profile_images", "emoji", "twemoji", "abs.twimg.com/sticky")):
            continue
        if is_valid_cover_image(cand):
            return cand
    return ""


def parse_x_rss_xml(raw_xml: bytes, source_name: str, today) -> list:
    """Parse an RSS/Atom bridge feed (e.g. RSS.app, RSSHub) for a configured X handle."""
    root = ET.fromstring(raw_xml)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    entries = root.findall(".//item") + root.findall(".//entry")
    if not entries:
        return []
    canonical_src = source_name if str(source_name).startswith("@") else f"@{str(source_name).strip().lstrip('@')}"
    items = []
    seen_links = set()
    for entry in entries:
        raw_title = entry.findtext("title") or ""
        raw_desc = (
            entry.findtext("encoded")
            or entry.findtext("description")
            or entry.findtext("summary")
            or entry.findtext("content")
            or ""
        )
        title = plain(raw_title)
        summary = plain(raw_desc)
        link = next(
            (
                (n.get("href") or n.text or "").strip()
                for n in entry.findall("link")
                if n.get("rel", "alternate") == "alternate"
            ),
            "",
        )
        if not link:
            link = (entry.findtext("guid") or "").strip()
        norm_x, _, _ = normalize_x_url(link)
        if norm_x:
            link = norm_x
        elif urlsplit(link).scheme not in ("http", "https"):
            continue
        if not (title or summary):
            continue
        lk_key = norm_url(link)
        if lk_key in seen_links:
            continue
        stamp = (
            entry.findtext("pubDate")
            or entry.findtext("published")
            or entry.findtext("updated")
            or entry.findtext("date")
            or ""
        )
        dt = parse_dt(stamp)
        if dt:
            date = dt.astimezone(ZONE).date()
            age = (today - date).days
            if age > 2:
                continue
            date_str = (today if age < 0 else date).isoformat()
            age = max(0, age)
        else:
            date_str = today.isoformat()
            age = 0
        img_url = ""
        for media_tag in ("content", "thumbnail", "enclosure"):
            for m_node in entry.findall(f".//{media_tag}"):
                cand_img = (m_node.get("url") or "").strip()
                m_type = (m_node.get("type") or "").lower()
                if media_tag == "enclosure" and m_type and not m_type.startswith("image/"):
                    continue
                low = cand_img.lower()
                if any(skip in low for skip in ("profile_images", "emoji", "twemoji")):
                    continue
                if is_valid_cover_image(cand_img):
                    img_url = cand_img
                    break
            if img_url:
                break
        if not img_url:
            img_url = extract_first_img_from_html(raw_desc)
        seen_links.add(lk_key)
        row = dict(
            category="x",
            source=canonical_src,
            date=date_str,
            age=age,
            title=(title or summary)[:220],
            summary=(summary or title)[:1000],
            url=link,
            from_x_rss=True,
        )
        if img_url:
            row["image"] = img_url
        items.append(row)
    items.sort(key=lambda r: r.get("age", 99))
    return items[:6]


def read_x_rss_feed(source_name: str, rss_url: str, today) -> list:
    raw = fetch_bytes(rss_url, timeout=25)
    return parse_x_rss_xml(raw, source_name, today)


FXTWITTER_API_BASE = "https://api.fxtwitter.com"
FXTWITTER_USER_AGENT = "ai-daily-brief/1.0 (+https://github.com/Plutoxx28/ai-daily-brief)"


def fetch_fxtwitter_json(path: str, timeout: int = 12) -> dict:
    """Fetch JSON from FxTwitter / FxEmbed public API with an explicit descriptive User-Agent."""
    url = f"{FXTWITTER_API_BASE}/{path.lstrip('/')}"
    raw = subprocess.check_output(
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
            "-A",
            FXTWITTER_USER_AGENT,
            "-H",
            "Accept: application/json",
            url,
        ]
    )
    data = json.loads(raw.decode("utf-8", errors="ignore"))
    return data if isinstance(data, dict) else {}


def parse_fxtwitter_date(tweet_obj: dict):
    """Parse an authoritative Asia/Shanghai date from an FxTwitter tweet payload."""
    if not isinstance(tweet_obj, dict):
        return None
    ts = tweet_obj.get("created_timestamp")
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            return datetime.fromtimestamp(float(ts), tz=ZONE).date()
        except (ValueError, OSError, OverflowError):
            pass
    raw_dt = str(tweet_obj.get("created_at") or "").strip()
    if raw_dt:
        try:
            return datetime.strptime(raw_dt, "%a %b %d %H:%M:%S %z %Y").astimezone(ZONE).date()
        except ValueError:
            dt = parse_dt(raw_dt)
            if dt:
                return dt.astimezone(ZONE).date()
    return None


def _is_usable_fx_image(url: str) -> bool:
    u = (url or "").strip()
    if not is_valid_cover_image(u):
        return False
    low = u.lower()
    if any(skip in low for skip in ("profile_images", "emoji", "twemoji", "abs.twimg.com/sticky", ".mp4", ".m3u8")):
        return False
    return True


def extract_fxtwitter_image(tweet_obj: dict) -> str:
    """Extract the highest-signal cover image URL from an FxTwitter tweet or X Article payload."""
    if not isinstance(tweet_obj, dict):
        return ""
    article = tweet_obj.get("article")
    if isinstance(article, dict):
        cover_info = (article.get("cover_media") or {}).get("media_info") or {}
        cand = str(cover_info.get("original_img_url") or "").strip()
        if _is_usable_fx_image(cand):
            return cand
        for ent in article.get("media_entities") or []:
            if not isinstance(ent, dict):
                continue
            cand = str((ent.get("media_info") or {}).get("original_img_url") or "").strip()
            if _is_usable_fx_image(cand):
                return cand

    media = tweet_obj.get("media")
    if isinstance(media, dict):
        for photo in media.get("photos") or []:
            if isinstance(photo, dict):
                cand = str(photo.get("url") or "").strip()
                if _is_usable_fx_image(cand):
                    return cand
        mosaic = (media.get("mosaic") or {}).get("formats") or {}
        for fmt in ("jpeg", "webp"):
            cand = str(mosaic.get(fmt) or "").strip()
            if _is_usable_fx_image(cand):
                return cand
        for video in media.get("videos") or []:
            if isinstance(video, dict):
                cand = str(video.get("thumbnail_url") or "").strip()
                if _is_usable_fx_image(cand):
                    return cand
        for item in media.get("all") or []:
            if not isinstance(item, dict):
                continue
            cand = str(item.get("url") if item.get("type") == "photo" else item.get("thumbnail_url") or "").strip()
            if _is_usable_fx_image(cand):
                return cand
    return ""


def extract_fxtwitter_article_text(article_obj: dict, max_chars: int = 1200) -> str:
    """Extract readable body text from an FxTwitter X Article object (blocks when present, else preview_text)."""
    if not isinstance(article_obj, dict):
        return ""
    blocks = (article_obj.get("content") or {}).get("blocks") or []
    parts = []
    seen = set()
    total = 0
    for blk in blocks:
        if not isinstance(blk, dict):
            continue
        txt = plain(blk.get("text") or "")
        if not txt or txt in seen:
            continue
        seen.add(txt)
        parts.append(txt)
        total += len(txt) + 1
        if total >= max_chars:
            break
    if parts:
        return "\n".join(parts)[:max_chars].strip()
    return plain(article_obj.get("preview_text") or "")[:max_chars].strip()


def _fmt_compact_count(num: int) -> str:
    n = int(num or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def format_fxtwitter_signals(tweet_obj: dict, is_article: bool = False) -> str:
    parts = []
    if is_article:
        parts.append("X Article")
    likes = int(tweet_obj.get("likes") or 0)
    views = int(tweet_obj.get("views") or 0)
    reposts = int(tweet_obj.get("reposts") or tweet_obj.get("retweets") or 0)
    if likes > 0:
        parts.append(f"{_fmt_compact_count(likes)} likes")
    if views > 0:
        parts.append(f"{_fmt_compact_count(views)} views")
    if reposts > 0:
        parts.append(f"{_fmt_compact_count(reposts)} reposts")
    return " | ".join(parts)


def parse_fxtwitter_timeline_items(results: list, source_name: str, today, skip_keys=None) -> list:
    """Parse FxTwitter API v2 profile timeline items (/articles, /media, /statuses) into fresh X candidates."""
    clean_handle = str(source_name or "").strip().lstrip("@")
    if not clean_handle:
        return []
    handle_low = clean_handle.lower()
    canonical_src = source_name if str(source_name).startswith("@") else f"@{clean_handle}"
    skip_set = skip_keys or set()

    items = []
    for raw in results or []:
        if not isinstance(raw, dict):
            continue
        # Filter pure retweets and posts by other authors
        if raw.get("reposted_by"):
            continue
        author_sn = str((raw.get("author") or {}).get("screen_name") or "").strip()
        if author_sn and author_sn.lower() != handle_low:
            continue
        # Filter replies to other accounts while keeping self-threads
        reply_to = str(raw.get("replying_to") or "").strip().lstrip("@")
        if reply_to and reply_to.lower() != handle_low:
            continue

        status_id = str(raw.get("id") or "").strip()
        raw_url = str(raw.get("url") or "").strip() or (
            f"https://x.com/{author_sn or clean_handle}/status/{status_id}" if status_id else ""
        )
        clean_url, _, _ = normalize_x_url(raw_url)
        if not clean_url:
            continue
        if canonical_article_key(clean_url) in skip_set:
            continue

        dt_date = parse_fxtwitter_date(raw)
        if not dt_date:
            continue
        age = (today - dt_date).days
        if age > 2:
            continue
        date_str = (today if age < 0 else dt_date).isoformat()
        age = max(0, age)

        art = raw.get("article") if isinstance(raw.get("article"), dict) else None
        raw_text = str(raw.get("text") or "").strip()
        clean_text = plain(re.sub(r"https?://(?:t\.co|x\.com/i/article)/\S+", "", raw_text))
        art_title = plain(art.get("title") or "") if art else ""
        if art and art_title:
            is_article = True
            title = art_title
            art_body = extract_fxtwitter_article_text(art, max_chars=1200)
            if clean_text and clean_text.lower() not in (art_body or "").lower():
                summary = f"{clean_text} {art_body}".strip() if art_body else clean_text
            else:
                summary = art_body or clean_text or title
        else:
            is_article = False
            body = clean_text or plain(raw_text)
            if not body:
                continue
            first_line = next((ln.strip() for ln in raw_text.splitlines() if plain(re.sub(r"https?://t\.co/\S+", "", ln))), "")
            title = plain(re.sub(r"https?://t\.co/\S+", "", first_line)) or body
            summary = body

        img_url = extract_fxtwitter_image(raw)
        likes = int(raw.get("likes") or 0)
        views = int(raw.get("views") or 0)
        reposts = int(raw.get("reposts") or raw.get("retweets") or 0)
        signals = format_fxtwitter_signals(raw, is_article=is_article)

        rec = dict(
            category="x",
            source=canonical_src,
            date=date_str,
            age=age,
            title=title[:220],
            summary=summary[:1200],
            url=clean_url,
            from_fxtwitter=True,
            is_article=is_article,
            is_note_tweet=bool(raw.get("is_note_tweet")),
            likes=likes,
            views=views,
            reposts=reposts,
        )
        if img_url:
            rec["image"] = img_url
        if signals:
            rec["signals"] = signals
        items.append(rec)
    return items


def read_fxtwitter_handle(source_name: str, today, skip_keys=None) -> list:
    """Fetch recent X Articles, media posts, and timeline statuses (when available) via FxTwitter API v2."""
    clean_handle = str(source_name or "").strip().lstrip("@")
    if not clean_handle:
        return []
    enc = quote(clean_handle, safe="")
    merged = {}
    for endpoint in ("articles", "media", "statuses"):
        try:
            payload = fetch_fxtwitter_json(f"2/profile/{enc}/{endpoint}", timeout=12)
            if payload.get("code") != 200 or not isinstance(payload.get("results"), list):
                continue
            parsed = parse_fxtwitter_timeline_items(payload["results"], source_name, today, skip_keys=skip_keys)
            for rec in parsed:
                ck = canonical_article_key(rec["url"])
                if ck not in merged:
                    merged[ck] = rec
                else:
                    cur = merged[ck]
                    if rec.get("is_article") and not cur.get("is_article"):
                        cur["is_article"] = True
                        cur["title"] = rec["title"]
                    if len(rec.get("summary") or "") > len(cur.get("summary") or ""):
                        cur["summary"] = rec["summary"]
                    if rec.get("image") and not cur.get("image"):
                        cur["image"] = rec["image"]
                    for m in ("likes", "views", "reposts"):
                        cur[m] = max(int(cur.get(m) or 0), int(rec.get(m) or 0))
                    if rec.get("signals") and len(rec["signals"]) > len(cur.get("signals") or ""):
                        cur["signals"] = rec["signals"]
        except Exception:
            continue
    ranked = list(merged.values())
    ranked.sort(
        key=lambda r: (
            1 if r.get("is_article") else 0,
            int(r.get("likes") or 0) + int(r.get("views") or 0) / 1000.0,
            -int(r.get("age", 99)),
        ),
        reverse=True,
    )
    return ranked[:6]


def apply_fxtwitter_status_payload(rec: dict, payload: dict, today) -> tuple:
    """Enrich an X candidate with full status/article text, HD cover image, and authoritative date from FxTwitter."""
    tweet = payload.get("tweet") if isinstance(payload, dict) else None
    if not isinstance(tweet, dict):
        return rec, True
    if tweet.get("reposted_by"):
        return rec, False
    expected_handle = str(rec.get("source") or "").strip().lstrip("@").lower()
    author_sn = str((tweet.get("author") or {}).get("screen_name") or "").strip().lower()
    if expected_handle and author_sn and author_sn != expected_handle:
        return rec, False

    out = dict(rec)
    dt_date = parse_fxtwitter_date(tweet)
    if dt_date:
        age = (today - dt_date).days
        if age > 2:
            out["date"] = dt_date.isoformat()
            out["age"] = age
            return out, False
        out["date"] = (today if age < 0 else dt_date).isoformat()
        out["age"] = max(0, age)

    art = tweet.get("article") if isinstance(tweet.get("article"), dict) else None
    raw_text = str(tweet.get("text") or "").strip()
    clean_text = plain(re.sub(r"https?://(?:t\.co|x\.com/i/article)/\S+", "", raw_text))
    art_title = plain(art.get("title") or "") if art else ""
    if art and art_title:
        out["is_article"] = True
        out["title"] = art_title[:220]
        art_body = extract_fxtwitter_article_text(art, max_chars=1200)
        if art_body:
            if clean_text and clean_text.lower() not in art_body.lower():
                out["summary"] = f"{clean_text}\n{art_body}"[:1200]
            else:
                out["summary"] = art_body[:1200]
    elif clean_text and len(clean_text) > len(out.get("summary") or ""):
        out["summary"] = clean_text[:1000]

    img_url = extract_fxtwitter_image(tweet)
    if img_url:
        out["image"] = img_url

    out["likes"] = max(int(out.get("likes") or 0), int(tweet.get("likes") or 0))
    out["views"] = max(int(out.get("views") or 0), int(tweet.get("views") or 0))
    out["reposts"] = max(int(out.get("reposts") or 0), int(tweet.get("reposts") or tweet.get("retweets") or 0))
    signals = format_fxtwitter_signals(tweet, is_article=bool(out.get("is_article")))
    if signals:
        out["signals"] = signals
    out["fx_enriched"] = True
    return out, True


def enrich_x_candidate_with_fxtwitter(rec: dict, today) -> tuple:
    """Fetch single-status details from FxTwitter to hydrate X Article bodies, HD cover images, and real dates."""
    _, handle, status_id = normalize_x_url(rec.get("url", ""))
    if not status_id:
        return rec, True
    path = f"{handle}/status/{status_id}" if handle else f"i/status/{status_id}"
    try:
        payload = fetch_fxtwitter_json(path, timeout=12)
        return apply_fxtwitter_status_payload(rec, payload, today)
    except Exception:
        return rec, True


def fetch_fxtwitter_image_for_url(url: str) -> str:
    """Fallback cover-image lookup for a curated X status URL via FxTwitter API."""
    _, handle, status_id = normalize_x_url(url)
    if not status_id:
        return ""
    path = f"{handle}/status/{status_id}" if handle else f"i/status/{status_id}"
    try:
        payload = fetch_fxtwitter_json(path, timeout=10)
        return extract_fxtwitter_image(payload.get("tweet") or {})
    except Exception:
        return ""


def fetch_x_candidates_with_gemini(today, enabled_x: list) -> list:
    """Use a focused Gemini Google Search pass to discover recent verified x.com status posts for enabled X handles."""
    if not enabled_x:
        return []
    from google import genai
    from google.genai import types

    handle_map = {}
    search_hints = []
    for raw_name in enabled_x:
        clean_handle = str(raw_name or "").strip().lstrip("@")
        if not clean_handle:
            continue
        canonical = raw_name if str(raw_name).startswith("@") else f"@{clean_handle}"
        handle_map[clean_handle.lower()] = canonical
        search_hints.append(f"site:x.com/{clean_handle}")
    if not handle_map:
        return []

    today_str = today.isoformat()
    prompt = f"""请使用 Google Search 检索以下 X (Twitter) 官方/博主账号在 {today_str} 前 72 小时（若不足可放宽至近 7 天内最新）发布的有实质技术/产品/AI 进展价值的原帖：
账号列表：{", ".join(handle_map.values())}
建议检索关键词：{", ".join(search_hints)}

严格要求：
1. 只收录来自上述账号本人发布的真实原帖，每条必须带有搜索结果中确凿可验证的 `https://x.com/<handle>/status/<数字ID>` 链接；严禁猜测、拼凑或编造任何 status ID。
2. 过滤无实质内容的转发/寒暄/纯广告；每个账号最多返回 3 条最新且最有价值的原帖。
3. 若某个账号在近 7 天确实检索不到确凿的原帖链接，则不要输出该账号。

只输出合法 JSON 对象（不要 Markdown 代码块）：
{{
  "posts": [
    {{
      "handle": "@GoogleCloudTech",
      "date": "YYYY-MM-DD",
      "title": "原帖主题简述",
      "summary": "原帖核心内容与关键细节",
      "url": "https://x.com/GoogleCloudTech/status/1234567890123456789"
    }}
  ]
}}
"""

    client = genai.Client()
    for model in GEMINI_MODELS:
        try:
            cfg = types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.1,
            )
            response = client.models.generate_content(model=model, contents=prompt, config=cfg)
            parsed = extract_json_object(response.text or "")
            raw_posts = parsed.get("posts") if isinstance(parsed, dict) else []
            results = []
            seen_ids = set()
            for post in raw_posts or []:
                if not isinstance(post, dict):
                    continue
                clean_url, url_handle, status_id = normalize_x_url(post.get("url", ""))
                if not clean_url or url_handle not in handle_map or status_id in seen_ids:
                    continue
                date_str = str(post.get("date") or today_str).strip()
                try:
                    dt_d = datetime.fromisoformat(date_str[:10]).date()
                    age = (today - dt_d).days
                    if age > 2:
                        continue
                    date_str = (today if age < 0 else dt_d).isoformat()
                except ValueError:
                    age = 0
                    date_str = today_str
                title = plain(post.get("title") or "")
                summary = plain(post.get("summary") or "")
                if not (title or summary):
                    continue
                seen_ids.add(status_id)
                results.append(
                    dict(
                        category="x",
                        source=handle_map[url_handle],
                        date=date_str,
                        age=max(0, age),
                        title=(title or summary)[:180],
                        summary=(summary or title)[:800],
                        url=clean_url,
                    )
                )
            print(f"X search via {model} found {len(results)} verified posts", flush=True)
            return results
        except Exception as exc:
            print(f"X search attempt via {model} failed: {exc}", flush=True)
            continue
    return []


def fetch_company_search_candidates_with_gemini(today, search_companies: list) -> list:
    """Dedicated lightweight Google Search pass for companies lacking complete RSS feeds (e.g. DeepSeek, Meta)."""
    if not search_companies:
        return []
    from google import genai
    from google.genai import types

    comp_map = {str(c).strip().lower(): str(c).strip() for c in search_companies if str(c).strip()}
    if not comp_map:
        return []

    today_str = today.isoformat()
    prompt = f"""请使用 Google Search 检索以下 AI 公司在 {today_str} 前 72 小时内发布在**官方域名**上的重磅产品、模型、政策或技术博客公告：
目标公司：{", ".join(comp_map.values())}

严格要求：
1. 只收录公司**官方域名**的一手页面（例如 research.meta.ai、dev.meta.ai、about.fb.com、ai.meta.com、deepseek.com、api-docs.deepseek.com、github.com/deepseek-ai 等），严禁任何第三方媒体、转载站或聚合站。
2. 每条必须带有搜索结果中确凿可验证的原始 `https://...` URL，严禁猜测或编造链接。
3. 若某家公司近 72 小时没有新的官方公告，不要输出该公司。

只输出合法 JSON 对象（不要 Markdown 代码块）：
{{
  "articles": [
    {{
      "company": "Meta",
      "date": "YYYY-MM-DD",
      "title": "官方公告标题",
      "summary": "核心发布内容与关键指标",
      "url": "https://research.meta.ai/blog/..."
    }}
  ]
}}
"""
    blocked = ("cryptobriefing.com", "explainx.ai", "gptunnel.ru", "wisevoter.com", "af.net", "news.google.com", "techcrunch.com", "theverge.com", "reuters.com", "bloomberg.com", "medium.com")
    client = genai.Client()
    for model in GEMINI_MODELS:
        try:
            cfg = types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.1,
            )
            response = client.models.generate_content(model=model, contents=prompt, config=cfg)
            parsed = extract_json_object(response.text or "")
            raw_articles = parsed.get("articles") if isinstance(parsed, dict) else []
            results = []
            seen_u = set()
            for art in raw_articles or []:
                if not isinstance(art, dict):
                    continue
                comp_key = str(art.get("company") or "").strip().lower()
                if comp_key not in comp_map:
                    continue
                u = (art.get("url") or "").strip()
                host = urlsplit(u).netloc.lower()
                if not u.startswith("https://") or any(b in host for b in blocked):
                    continue
                nu = norm_url(u)
                if nu in seen_u:
                    continue
                date_str = str(art.get("date") or today_str).strip()
                try:
                    dt_d = datetime.fromisoformat(date_str[:10]).date()
                    age = (today - dt_d).days
                    if age > 1:
                        continue
                    date_str = (today if age < 0 else dt_d).isoformat()
                except ValueError:
                    age = 0
                    date_str = today_str
                title = plain(art.get("title") or "")
                summary = plain(art.get("summary") or "")
                if not (title or summary):
                    continue
                seen_u.add(nu)
                results.append(
                    dict(
                        category="companies",
                        source=comp_map[comp_key],
                        date=date_str,
                        age=max(0, age),
                        title=(title or summary)[:200],
                        summary=(summary or title)[:800],
                        url=u,
                    )
                )
            print(f"Company search via {model} found {len(results)} verified official posts", flush=True)
            return results
        except Exception as exc:
            print(f"Company search attempt via {model} failed: {exc}", flush=True)
            continue
    return []


def curate_with_gemini(today_str: str, candidates: list, enabled_summary: dict) -> list:
    from google import genai
    from google.genai import types

    allowed_url_map = {norm_url(c["url"]): c["url"] for c in candidates if c.get("url")}
    candidate_images = {norm_url(c["url"]): c["image"] for c in candidates if c.get("url") and c.get("image")}
    unmatched_companies = enabled_summary.get("search_companies", [])
    unmatched_x = enabled_summary.get("enabled_x", [])
    paper_blocklist = enabled_summary.get("paper_blocklist", DEFAULT_PAPER_BLOCKLIST)
    prior_published_keys = set(enabled_summary.get("prior_published_keys") or [])

    prompt = f"""你是「AI 资讯早报」资深主编，读者是一位深度关注前沿模型、产品形态与落地实践的 AI 产品经理。
今天日期是 {today_str}。请根据下方用户启用的订阅源清单与官方一手候选池整理今日中文早报 JSON。

当前用户启用的订阅源（仅允许输出这些已启用来源的内容）：
- 公司新鲜事：{", ".join(enabled_summary["companies"]) or "无"}
- 工程博客团队：{", ".join(enabled_summary["blogs"]) or "无"}
- X 关注博主：{", ".join(unmatched_x) or "无"}
- 论文方向：{", ".join(enabled_summary["papers"]) or "无"}

严格遵循以下 4 板块规则：
1. 公司新鲜事（category="companies"）：
   - source 必须严格使用上方已启用公司列表中的原名。
   - **严格时效**：只收录发布日期为今天或昨天（近 48 小时内）的最新官方动态，严禁收录 2 天前及更早的旧闻；若某公司近两天无新公告则不输出。
   - 每家公司最多整合为 1 条完整动态！如果同一家公司有多篇相关官方文章，合并进同一条 summary，并在 links 数组中附上对应的多个官方链接（每个链接配简短中文 label，不超过 16 字）。
   - 忽略纯客户营销软文；若安装了搜索工具，也可核查未提供 RSS 的已启用公司（{", ".join(unmatched_companies) or "无"}）近 24~48 小时内是否有官方网站一手重磅公告（严禁引用第三方聚合站）。
2. 工程博客进展（category="blogs"）：
   - source 必须严格属于上方已启用的工程博客团队列表。
   - **严格时效**：只收录发布日期为今天或昨天（近 48 小时内）的新工程技术文章，严禁收录 2 天前及更早的旧博客（宁缺毋滥，无新文则不输出）。
   - 每个有实质技术更新的团队最多整理为 1 条精华（同日多篇重要文章可合并为 1 条并附多个 links），过滤琐碎小改动。
3. X 最新动态（category="x"）：
   - source 必须严格使用上方已启用 X 博主列表中的原名（带 `@`，如 `@GoogleCloudTech`、`@karpathy`）。
   - **严格时效**：只收录近 48 小时内最新发布的原帖，严禁收录超过 2 天的旧帖；优先整合下方候选池中已抓到的 `category="x"` 原帖（尤其是 `X Article` 长文与高互动技术帖），若启用搜索工具也只收录近 48 小时确凿可验证的 `https://x.com/<handle>/status/<数字ID>` 原帖。
   - 每位有实质技术/产品价值的 X 博主最多整合为 1 条动态（多帖合并进同一条 summary 并附多个 links）；严禁猜测或编造任何链接，无新帖则不输出。
4. 论文精选（category="papers"）：
   - 若论文方向已启用，像严格的顶会审稿人一样挑选近 7 天内与「评测 / Benchmark / 验证」最相关、含金量最高的论文，最多 3 篇（Top 1~3；若高质量评测论文不足 3 篇，宁缺毋滥，可只选 1~2 篇或 0 篇，严禁凑数或收录超过 7 天的旧论文）！
   - 严禁收录任何命中用户屏蔽词的论文（当前屏蔽词：{", ".join(paper_blocklist) or "无"}）。
   - 严格防“水论文”：优先采信 `eval_score` 与 `signals` 中的硬信号（Hacker News 热议、顶会同行评审录用 `Peer-reviewed`、真实可复现开源代码/数据集、权威评测机构背书、AlphaXiv 深度划词讨论）；主动淘汰以下水论文：① 只用 LLM 批量合成几百道题再用 LLM-as-a-judge 自夸、缺乏真实环境验证的套壳 Benchmark；② 只有 HF 刷赞但无代码/空壳仓库（coming soon）的论文；③ 综述/观点文或“发新模型顺便跑个分”的论文。
   - source 必须严格根据论文实际研究内容，从上方已启用的论文方向中精准匹配最贴合的那一个（例如：核心研究自动提示词优化/改写/系统提示词设计的归「Prompt 优化」；研究 Agent 技能提取/演进/复用的归「Skill 评测」；其余通用 Agent 基准与验证归「Agent 评测」），严禁张冠李戴；tag 填 "arXiv:XXXX.XXXXX · Top 1"（以此类推 Top 1~3）。
5. 头版头条评选（is_lead）：
   - 综合评估本次所有非论文条目（优先公司新鲜事、其次重磅工程博客，仅在当日无公司/工程进展时考虑 X 动态）的行业影响力、技术突破性与读者实用价值，严格只选出 1 条当天最重磅的新闻标记 `"is_lead": true`（其余条目均为 `false`）。
   - 同板块内也请按重要程度从高到低排序输出。
6. 语言与字段规范：
   - title、summary、takeaway 全部使用自然、清晰的简体中文（保留模型名、基准名、CVE 编号等英文专有名词）。
   - keywords（1~4 个实体标签，严格按「公司 > 模型 > 公司产品」顺序排列，对象数组 `[{{"label": "...", "type": "company | model | product"}}]`）：
     * `company`：涉及的公司/机构主体（如 OpenAI、AWS、Google DeepMind、Anthropic；公司新闻与工程博客必须把主公司排在第一位）；
     * `model`：涉及的具体模型名（如 GPT-6 Cyber、Gemini 4、CellGemma、Claude Opus 5.5）；若该条目不涉及具体模型，则直接省略，绝不强行占位；
     * `product`：涉及的具体公司产品、开发工具、芯片或论文评测基准（如 Codex、Antigravity、Claude Projects、Ironwood TPU、JARVIS-Bench）；不要填“托管 Agent”“安全阈值”“科研文献”等泛概念词。
   - visual_motif（必选，从以下 9 个主题选 1 个最贴合内容的图式，用于无官图时自动降级展示概念图）：cloud_agent | bio_science | workspace | benchmark | memory_graph | search_corpus | security_audit | chip_compute | model_release。
   - summary（80~180 字）：讲清核心发布内容、关键数据指标与机制。
   - takeaway（1 句话，35~58 字，严格采用「AI 产品经理视角」）：直指这条动态背后的产品形态变化、用户痛点/交互解法、模型能力边界与成本取舍，或生态壁垒与商业化影响。严禁使用 AI 套话（禁用“正从…转向…的深度融合”“非常值得借鉴”“自己做个人产品时也可以…”“能大幅降低/提升…”等说教式模板），像资深 AI 产品负责人在周会上一针见血的 1 句判断。
   - 若未启用搜索工具，links 中的 url 必须逐字复制自下方候选池，绝不允许虚构任何 URL；严禁使用任何聚合转载站。

只输出合法的 JSON 对象（不要 Markdown 代码块，不要任何额外解释），格式如下：
{{
  "items": [
    {{
      "category": "companies | blogs | x | papers",
      "source": "与上方启用列表完全一致的名称",
      "tag": "仅论文填写如 arXiv:2611.37670 · Top 1，其他留空字符串",
      "date": "YYYY-MM-DD",
      "is_lead": true,
      "visual_motif": "cloud_agent",
      "keywords": [
        {{"label": "OpenAI", "type": "company"}},
        {{"label": "GPT-6 Cyber", "type": "model"}},
        {{"label": "Codex", "type": "product"}}
      ],
      "title": "中文标题",
      "summary": "精炼中文摘要（含核心指标）",
      "takeaway": "AI 产品经理视角的一句话锐评（35~58 字，无 AI 套话）",
      "links": [
        {{"label": "中文短标题", "url": "https://..."}}
      ]
    }}
  ]
}}

官方一手候选池 JSON：
{json.dumps(candidates, ensure_ascii=False)}
"""

    BLOCKED_DOMAINS = (
        "cryptobriefing.com",
        "explainx.ai",
        "gptunnel.ru",
        "wisevoter.com",
        "af.net",
        "news.google.com",
    )

    client = genai.Client()
    last_err = None
    x_source_map = {str(x).strip().lstrip("@").lower(): (x if str(x).startswith("@") else f"@{str(x).strip()}") for x in unmatched_x if str(x).strip()}
    search_x_list = enabled_summary.get("search_x", unmatched_x)
    search_modes = (True, False) if (unmatched_companies or search_x_list) else (False,)
    # Try Google Search across ALL candidate models before ever falling back to non-search mode.
    for use_search in search_modes:
        for model in GEMINI_MODELS:
            try:
                cfg = (
                    types.GenerateContentConfig(
                        tools=[types.Tool(google_search=types.GoogleSearch())],
                        temperature=0.2,
                    )
                    if use_search
                    else types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.2,
                    )
                )
                response = client.models.generate_content(model=model, contents=prompt, config=cfg)
                parsed = extract_json_object(response.text or "")
                raw_items = parsed.get("items", [])
                today_date = datetime.fromisoformat(today_str).date()
                curated = []
                papers_count = 0
                for raw_item in raw_items:
                    cat = raw_item.get("category", "")
                    if cat not in ("companies", "blogs", "x", "papers"):
                        continue
                    valid_links = []
                    for lk in raw_item.get("links", []):
                        if not isinstance(lk, dict):
                            continue
                        u = (lk.get("url") or "").strip()
                        if cat == "x":
                            norm_x, x_handle, _ = normalize_x_url(u)
                            cand_u = norm_x or u
                            if norm_url(cand_u) in allowed_url_map:
                                u = allowed_url_map[norm_url(cand_u)]
                            elif norm_url(u) in allowed_url_map:
                                u = allowed_url_map[norm_url(u)]
                            elif norm_x and (not x_source_map or not x_handle or x_handle in x_source_map):
                                u = norm_x
                            else:
                                continue
                        nu = norm_url(u)
                        host = urlsplit(u).netloc.lower()
                        if not u.startswith("https://") or any(b in host for b in BLOCKED_DOMAINS):
                            continue
                        if not use_search:
                            if nu not in allowed_url_map:
                                continue
                            u = allowed_url_map[nu]
                        elif nu in allowed_url_map:
                            u = allowed_url_map[nu]
                        # Drop links already published in prior days' briefs across companies / blogs / x
                        if cat != "papers" and canonical_article_key(u) in prior_published_keys:
                            continue
                        valid_links.append({"label": str(lk.get("label") or "阅读原文")[:24], "url": u})
                    if not valid_links or not raw_item.get("title") or not raw_item.get("summary"):
                        continue
                    src_name = str(raw_item.get("source") or "").strip()
                    if cat == "x":
                        x_key = src_name.lstrip("@").lower()
                        if x_key in x_source_map:
                            src_name = x_source_map[x_key]
                        else:
                            _, first_handle, _ = normalize_x_url(valid_links[0]["url"])
                            if first_handle in x_source_map:
                                src_name = x_source_map[first_handle]
                    item_date_str = raw_item.get("date") or today_str
                    # Enforce strict recency cutoffs across ALL categories (companies/blogs <= 1d, x <= 2d, papers <= 7d)
                    max_days_allowed = 7 if cat == "papers" else (2 if cat == "x" else 1)
                    try:
                        item_dt = datetime.fromisoformat(item_date_str[:10]).date()
                        if (today_date - item_dt).days > max_days_allowed:
                            continue
                    except ValueError:
                        pass
                    if cat == "papers":
                        if papers_count >= 3:
                            continue
                        paper_text_check = f"{raw_item.get('title', '')} {raw_item.get('summary', '')} {raw_item.get('takeaway', '')}"
                        if matches_paper_blocklist(paper_text_check, paper_blocklist):
                            continue
                        # Belt-and-suspenders guard: prevent mislabeling non-prompt papers as Prompt 优化
                        enabled_paper_list = enabled_summary.get("papers") or []
                        if enabled_paper_list:
                            low_src = src_name.lower()
                            if ("prompt" in low_src or "提示词" in src_name) and not re.search(
                                r"prompt|提示词|dspy|gepa", paper_text_check, re.I
                            ):
                                src_name = classify_paper_topic(
                                    raw_item.get("title", ""), raw_item.get("summary", ""), enabled_paper_list
                                )
                            elif src_name not in enabled_paper_list:
                                src_name = classify_paper_topic(
                                    raw_item.get("title", ""), raw_item.get("summary", ""), enabled_paper_list
                                )
                        papers_count += 1
                    item_id = hashlib.sha256(
                        (cat + "|" + src_name + "|" + norm_url(valid_links[0]["url"])).encode()
                    ).hexdigest()[:20]
                    entry = {
                        "id": item_id,
                        "category": cat,
                        "source": src_name,
                        "date": item_date_str,
                        "bucket": "latest",
                        "title": raw_item["title"].strip(),
                        "summary": raw_item["summary"].strip(),
                        "takeaway": (raw_item.get("takeaway") or "").strip(),
                        "links": valid_links,
                    }
                    if raw_item.get("tag"):
                        entry["tag"] = raw_item["tag"].strip()
                    raw_kws = raw_item.get("keywords")
                    if isinstance(raw_kws, list):
                        cleaned_kws = normalize_keywords(raw_kws, cat, entry["source"])
                        if cleaned_kws:
                            entry["keywords"] = cleaned_kws
                    raw_motif = str(raw_item.get("visual_motif") or "").strip().lower()
                    entry["visual_motif"] = raw_motif if raw_motif in VALID_VISUAL_MOTIFS else infer_visual_motif(entry)
                    if cat != "papers" and raw_item.get("is_lead") is True:
                        entry["is_lead"] = True
                    curated.append(entry)
                if curated:
                    curated = ensure_single_lead(curated)
                    for item in curated:
                        img_found = ""
                        if item.get("category") == "papers":
                            for lk in item.get("links") or []:
                                img_found = fetch_arxiv_figure(lk.get("url", ""))
                                if img_found:
                                    break
                        else:
                            for lk in item.get("links") or []:
                                nu = norm_url(lk.get("url", ""))
                                if nu in candidate_images and is_valid_cover_image(candidate_images[nu]):
                                    img_found = candidate_images[nu]
                                    break
                            if not img_found and item.get("category") == "x":
                                for lk in item.get("links") or []:
                                    img_found = fetch_fxtwitter_image_for_url(lk.get("url", ""))
                                    if img_found:
                                        break
                            if not img_found:
                                for lk in item.get("links") or []:
                                    img_found = fetch_og_image(lk.get("url", ""))
                                    if img_found:
                                        break
                        if img_found:
                            item["image"] = img_found
                    print(f"Curated {len(curated)} Chinese items via {model} (search={use_search})", flush=True)
                    return curated
                last_err = f"{model}(search={use_search}): 0 valid items out of {len(raw_items)} raw items"
                print(f"Attempt {last_err}", flush=True)
            except Exception as exc:
                last_err = f"{model}(search={use_search}): {exc}"
                print(f"Attempt {last_err}", flush=True)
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
        if age > 7:
            continue
        item = dict(item)
        if data.get("date") == today.isoformat() and item.get("bucket") == "latest":
            item["bucket"] = "latest"
        else:
            item["bucket"] = "latest" if age <= 0 else "recent"
        curated_items.append(item)
    return data.get("date"), curated_items


def write_outputs(data: dict):
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    (ROOT / "latest.json").write_text(serialized, encoding="utf-8")
    output = ROOT / "_site"
    output.mkdir(exist_ok=True)
    (output / "latest.json").write_text(serialized, encoding="utf-8")
    shutil.copy(ROOT / "index.html", output / "index.html")
    if (ROOT / "sources.json").is_file():
        shutil.copy(ROOT / "sources.json", output / "sources.json")
    if (ROOT / "logo.png").is_file():
        shutil.copy(ROOT / "logo.png", output / "logo.png")


def sync_site_only():
    output = ROOT / "_site"
    output.mkdir(exist_ok=True)
    for fname in ("latest.json", "index.html", "sources.json", "logo.png"):
        src = ROOT / fname
        if src.is_file():
            shutil.copy(src, output / fname)


def main():
    today = datetime.now(ZONE).date()
    today_str = today.isoformat()
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip()
    changed_sources = os.environ.get("SOURCES_CHANGED", "").strip() == "1"
    sources_cfg = load_sources_config()
    existing_date, existing_items = load_existing_curated(today)
    has_key = bool(os.environ.get("GEMINI_API_KEY", "").strip())

    print(
        f"Run context: event={event_name or 'local'}, today={today_str} (Asia/Shanghai), "
        f"existing_date={existing_date}, has_gemini_key={has_key}, sources_changed={changed_sources}",
        flush=True,
    )

    enabled_companies = [s["name"] for s in sources_cfg.get("companies", []) if s.get("enabled")]
    enabled_blogs = [s for s in sources_cfg.get("blogs", []) if s.get("enabled")]
    enabled_x_objs = [s for s in sources_cfg.get("x", []) if s.get("enabled")]
    enabled_x = [s["name"] for s in enabled_x_objs]
    enabled_papers = [s["name"] for s in sources_cfg.get("papers", []) if s.get("enabled")]

    # Routine code/UI push (not sources.json): only sync static site without rewriting latest.json or spending Gemini quota.
    if event_name == "push" and not changed_sources and (ROOT / "latest.json").is_file():
        print("Routine push event; preserving existing latest.json and syncing _site.", flush=True)
        sync_site_only()
        return

    # Idempotent skip for backup cron slot if today's edition is already curated.
    if (
        event_name == "schedule"
        and existing_date == today_str
        and any(i.get("bucket") == "latest" for i in existing_items)
    ):
        print(f"Scheduled brief for {today_str} is already up to date; syncing _site.", flush=True)
        sync_site_only()
        return

    if not has_key:
        if event_name in ("schedule", "workflow_dispatch") or changed_sources:
            raise RuntimeError(
                "GEMINI_API_KEY is empty! Check Repository secrets (GEMINI_API_KEY or GEMINI) in GitHub Actions settings."
            )
        if (ROOT / "latest.json").is_file():
            print("GEMINI_API_KEY not set in local run; syncing existing _site.", flush=True)
            sync_site_only()
            return
        raise RuntimeError("GEMINI_API_KEY is not set and no existing latest.json found.")

    # Build cross-day deduplication set of all non-paper URLs already published in prior days' briefs.
    prior_published_keys = set()
    for old_it in existing_items:
        if old_it.get("category") not in ("companies", "blogs", "x"):
            continue
        # On same-day manual re-runs, keep today's latest bucket eligible while still blocking prior days' recent items.
        if existing_date == today_str and old_it.get("bucket") == "latest":
            continue
        for lk in old_it.get("links") or []:
            ck = canonical_article_key(lk.get("url", ""))
            if ck:
                prior_published_keys.add(ck)

    raw_candidates, failed, search_companies = [], [], []
    seen_urls = set()

    want_anthropic_company = any(c.lower() == "anthropic" for c in enabled_companies)
    want_anthropic_blog = any("anthropic" in b["name"].lower() for b in enabled_blogs)
    want_meta_company = any(c.lower() == "meta" for c in enabled_companies)
    supplement_search_companies = {"meta", "deepseek"}

    for comp in enabled_companies:
        key_lower = comp.lower()
        if key_lower == "anthropic":
            continue
        feed_urls = COMPANY_FEED_CATALOG.get(key_lower, [])
        if not feed_urls or key_lower in supplement_search_companies:
            search_companies.append(comp)
        for url in feed_urls:
            try:
                for r in read_feed("companies", comp, url, today, skip_keys=prior_published_keys):
                    k = ("companies", r["url"])
                    if k not in seen_urls:
                        seen_urls.add(k)
                        raw_candidates.append(r)
            except Exception as exc:
                print(f"{comp} ({url}) failed: {exc}", flush=True)

    for blog in enabled_blogs:
        bname = blog["name"]
        key_lower = bname.lower()
        if "anthropic" in key_lower:
            continue
        feed_urls = BLOG_FEED_CATALOG.get(key_lower, [])
        if feed_urls:
            for url in feed_urls:
                try:
                    for r in read_feed("blogs", bname, url, today, skip_keys=prior_published_keys):
                        k = ("blogs", r["url"])
                        if k not in seen_urls:
                            seen_urls.add(k)
                            raw_candidates.append(r)
                except Exception as exc:
                    print(f"{bname} ({url}) failed: {exc}", flush=True)
        elif blog.get("url"):
            rows = try_custom_blog_feed("blogs", bname, blog["url"], today, skip_keys=prior_published_keys)
            for r in rows:
                k = ("blogs", r["url"])
                if k not in seen_urls:
                    seen_urls.add(k)
                    raw_candidates.append(r)

    if want_anthropic_company or want_anthropic_blog:
        try:
            for r in read_anthropic_sitemap(today, want_anthropic_company, want_anthropic_blog):
                k = (r["category"], r["url"])
                if k not in seen_urls:
                    seen_urls.add(k)
                    raw_candidates.append(r)
        except Exception as exc:
            print(f"Anthropic sitemap failed: {exc}", flush=True)
            failed.append("Anthropic")
        try:
            claude_rows = read_claude_blog(today, want_anthropic_company, want_anthropic_blog)
            print(f"claude.com/blog candidates: {len(claude_rows)}", flush=True)
            for r in claude_rows:
                k = (r["category"], r["url"])
                if k not in seen_urls:
                    seen_urls.add(k)
                    raw_candidates.append(r)
        except Exception as exc:
            print(f"claude.com/blog failed: {exc}", flush=True)

    if want_meta_company:
        try:
            meta_rows = read_meta_research_sitemap(today)
            print(f"research.meta.ai candidates: {len(meta_rows)}", flush=True)
            for r in meta_rows:
                k = (r["category"], r["url"])
                if k not in seen_urls:
                    seen_urls.add(k)
                    raw_candidates.append(r)
        except Exception as exc:
            print(f"research.meta.ai sitemap failed: {exc}", flush=True)

    if search_companies:
        try:
            for r in fetch_company_search_candidates_with_gemini(today, search_companies):
                k = (r["category"], r["url"])
                if k not in seen_urls:
                    seen_urls.add(k)
                    raw_candidates.append(r)
        except Exception as exc:
            print(f"Company search candidates failed: {exc}", flush=True)

    raw_paper_candidates = []
    raw_blocklist = sources_cfg.get("paperBlocklist")
    paper_blocklist = (
        [str(x).strip() for x in raw_blocklist if str(x).strip()]
        if isinstance(raw_blocklist, list)
        else list(DEFAULT_PAPER_BLOCKLIST)
    )
    if enabled_papers:
        try:
            hn_rows = read_hn_arxiv_eval_papers(today, enabled_papers)
            print(f"Hacker News arXiv eval candidates: {len(hn_rows)}", flush=True)
            raw_paper_candidates.extend(hn_rows)
        except Exception as exc:
            print(f"Hacker News arXiv fetch failed: {exc}", flush=True)
        try:
            hf_rows = read_hf_daily_papers(today, enabled_papers)
            print(f"HF Daily Papers eval candidates: {len(hf_rows)}", flush=True)
            raw_paper_candidates.extend(hf_rows)
        except Exception as exc:
            print(f"HF Daily Papers failed: {exc}", flush=True)
        try:
            ax_rows = read_alphaxiv_trending(today, enabled_papers)
            print(f"AlphaXiv Explore eval candidates: {len(ax_rows)}", flush=True)
            raw_paper_candidates.extend(ax_rows)
        except Exception as exc:
            print(f"AlphaXiv Explore failed: {exc}", flush=True)
        for feed_url in (
            "https://rss.arxiv.org/rss/cs.AI",
            "https://rss.arxiv.org/rss/cs.CL",
            "https://rss.arxiv.org/rss/cs.SE",
            "https://rss.arxiv.org/rss/cs.LG",
        ):
            try:
                raw_paper_candidates.extend(read_feed("papers", enabled_papers[0], feed_url, today, enabled_papers))
            except Exception as exc:
                print(f"arXiv RSS ({feed_url}) failed: {exc}", flush=True)
        try:
            raw_paper_candidates.extend(read_arxiv_recent(today, enabled_papers))
        except Exception as exc:
            print(f"arXiv API failed: {exc}", flush=True)

    # Exclude arXiv IDs already covered in past 7 days during scheduled, Cloudflare-dispatched, or source-refresh runs.
    exclude_arxiv_ids = set()
    if event_name in ("schedule", "workflow_dispatch") or changed_sources:
        for old_it in existing_items:
            if old_it.get("category") != "papers":
                continue
            # On same-day manual re-runs, keep today's latest papers eligible while still excluding prior days' papers.
            if existing_date == today_str and old_it.get("bucket") == "latest":
                continue
            for lk in old_it.get("links") or []:
                aid = extract_arxiv_id(lk.get("url", ""))
                if aid:
                    exclude_arxiv_ids.add(aid)

    ranked_papers = rank_eval_papers(raw_paper_candidates, enabled_papers, exclude_arxiv_ids, paper_blocklist=paper_blocklist)

    x_candidates = []
    search_x_handles = []
    for x_obj in enabled_x_objs:
        x_name = x_obj["name"]
        rss_url = (x_obj.get("rssUrl") or x_obj.get("url") or "").strip()
        has_rss = False
        if rss_url.startswith(("http://", "https://")):
            try:
                rows = read_x_rss_feed(x_name, rss_url, today)
                print(f"X RSS ({x_name}): {len(rows)} recent posts", flush=True)
                x_candidates.extend(rows)
                has_rss = True
            except Exception as exc:
                print(f"X RSS ({x_name} -> {rss_url}) failed: {exc}", flush=True)
                failed.append(x_name)
        try:
            fx_rows = read_fxtwitter_handle(x_name, today, skip_keys=prior_published_keys)
            print(f"X FxTwitter ({x_name}): {len(fx_rows)} recent posts", flush=True)
            x_candidates.extend(fx_rows)
        except Exception as exc:
            print(f"X FxTwitter ({x_name}) failed: {exc}", flush=True)
        # Keep Gemini Google Search fallback for handles without an RSS bridge (catches text-only posts while /statuses is unavailable)
        if not has_rss:
            search_x_handles.append(x_name)

    if search_x_handles:
        try:
            x_candidates.extend(fetch_x_candidates_with_gemini(today, search_x_handles))
        except Exception as exc:
            print(f"X candidates fetch failed: {exc}", flush=True)

    # Deduplicate X candidates across RSS + FxTwitter + Google Search by canonical URL
    merged_x = {}
    for rec in x_candidates:
        ck = canonical_article_key(rec.get("url", ""))
        if not ck or ck in prior_published_keys:
            continue
        if ck not in merged_x:
            merged_x[ck] = dict(rec)
        else:
            cur = merged_x[ck]
            if rec.get("is_article") and not cur.get("is_article"):
                cur["is_article"] = True
            if rec.get("from_fxtwitter"):
                cur["from_fxtwitter"] = True
                cur["date"] = rec["date"]
                cur["age"] = rec["age"]
            if rec.get("image") and not cur.get("image"):
                cur["image"] = rec["image"]
            if len(rec.get("summary") or "") > len(cur.get("summary") or ""):
                cur["summary"] = rec["summary"]
            if len(rec.get("title") or "") > len(cur.get("title") or "") and (rec.get("is_article") or not cur.get("is_article")):
                cur["title"] = rec["title"]
            for metric in ("likes", "views", "reposts"):
                cur[metric] = max(int(cur.get(metric) or 0), int(rec.get(metric) or 0))
            if rec.get("signals") and len(rec.get("signals", "")) > len(cur.get("signals", "")):
                cur["signals"] = rec["signals"]

    # Enrich fresh X candidates via FxTwitter single-status API (full X Article text, HD cover_media, authoritative date)
    fresh_x = []
    fx_enrich_calls = 0
    ordered_x = sorted(
        merged_x.values(),
        key=lambda r: (
            1 if r.get("is_article") else 0,
            int(r.get("likes") or 0) + int(r.get("views") or 0) / 1000.0,
            -int(r.get("age", 99)),
        ),
        reverse=True,
    )
    for rec in ordered_x:
        if rec.get("age", 99) > 2:
            continue
        need_enrich = (
            rec.get("is_article")
            or not rec.get("from_fxtwitter")
            or not rec.get("image")
            or rec.get("is_note_tweet")
        )
        if need_enrich and fx_enrich_calls < 12:
            fx_enrich_calls += 1
            rec, keep = enrich_x_candidate_with_fxtwitter(rec, today)
            if not keep or rec.get("age", 99) > 2:
                continue
        cleaned_rec = {
            k: v
            for k, v in rec.items()
            if k not in ("from_fxtwitter", "fx_enriched", "is_note_tweet", "likes", "views", "reposts")
        }
        fresh_x.append(cleaned_rec)
    fresh_x = fresh_x[:18]

    fresh_news = [
        c
        for c in raw_candidates
        if c["category"] in ("companies", "blogs")
        and c["age"] <= 1
        and canonical_article_key(c.get("url", "")) not in prior_published_keys
    ][:32]
    fresh_pool = fresh_news + fresh_x + ranked_papers
    print(
        f"Collected {len(raw_candidates)} news candidates ({len(fresh_news)} fresh/unseen) + "
        f"{len(x_candidates)} X candidates ({len(fresh_x)} fresh/unseen) + {len(raw_paper_candidates)} raw papers -> "
        f"{len(fresh_pool)} in fresh_pool ({len(ranked_papers)} ranked eval papers, "
        f"prior_published_keys={len(prior_published_keys)}, search_companies={search_companies}, enabled_x={enabled_x}, search_x={search_x_handles})",
        flush=True,
    )

    if not fresh_pool and not search_companies and not search_x_handles and (ROOT / "latest.json").is_file():
        print("No fresh candidates found; preserving existing latest.json and syncing _site.", flush=True)
        sync_site_only()
        return

    enabled_summary = {
        "companies": enabled_companies,
        "blogs": [b["name"] for b in enabled_blogs],
        "enabled_x": enabled_x,
        "search_x": search_x_handles,
        "papers": enabled_papers,
        "paper_blocklist": paper_blocklist,
        "search_companies": search_companies,
        "prior_published_keys": sorted(prior_published_keys),
    }

    try:
        today_curated = curate_with_gemini(today_str, fresh_pool, enabled_summary)
    except Exception as exc:
        print(f"Gemini curation error: {exc}", flush=True)
        if event_name in ("schedule", "workflow_dispatch") or changed_sources:
            raise
        if (ROOT / "latest.json").is_file():
            sync_site_only()
            return
        raise

    new_keys = {canonical_article_key(lk["url"]) for item in today_curated for lk in item.get("links", []) if lk.get("url")}
    merged = list(today_curated)
    for old_item in existing_items:
        old_keys = {canonical_article_key(lk["url"]) for lk in old_item.get("links", []) if lk.get("url")}
        if old_keys & new_keys:
            continue
        if old_item.get("bucket") == "latest":
            old_item = dict(old_item, bucket="recent")
            old_item.pop("is_lead", None)
        merged.append(old_item)

    write_outputs({"date": today_str, "failed": failed, "items": merged})


if __name__ == "__main__":
    main()
