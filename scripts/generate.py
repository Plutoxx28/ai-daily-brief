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


def read_feed(category: str, source: str, url: str, today, paper_keywords=None):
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
        if source.lower() == "openai" and "/business/customer-stories/" in link:
            continue
        if category == "papers":
            hay = f"{title} {summary}"
            extra_pat = ""
            if paper_keywords:
                cleaned_kws = [re.escape(k) for k in paper_keywords if re.match(r"^[A-Za-z0-9_-]+$", k)]
                if cleaned_kws:
                    extra_pat = "|" + "|".join(cleaned_kws)
            if not (
                re.search(rf"\b(agent|agents|agentic|skill|skills|rag|prompt{extra_pat})\b", hay, re.I)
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
        row = dict(
            category=category,
            source=source,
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


def try_custom_blog_feed(category: str, name: str, raw_url: str, today):
    base = (raw_url or "").strip().rstrip("/")
    if not base.startswith("http"):
        return []
    candidates = [base]
    if not base.endswith((".xml", ".rss", ".atom", "feed")):
        candidates.extend([f"{base}/rss.xml", f"{base}/feed.xml", f"{base}/feed", f"{base}/atom.xml"])
    for feed_url in candidates:
        try:
            rows = read_feed(category, name, feed_url, today)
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


def read_arxiv_recent(today, enabled_paper_topics: list):
    if not enabled_paper_topics:
        return []
    clauses = [
        '"agent evaluation"',
        '"agent benchmark"',
        '"skill evolution"',
        '"skill evaluation"',
        '"self-evolving agents"',
        '"agent-as-a-verifier"',
    ]
    for topic in enabled_paper_topics:
        if "rag" in topic.lower():
            clauses.append('"RAG evaluation"')
        if "multi-agent" in topic.lower():
            clauses.append('"multi-agent benchmark"')
        if "prompt" in topic.lower():
            clauses.append('"prompt optimization"')
    query = "all:(" + " OR ".join(dict.fromkeys(clauses)) + ")"
    api_url = (
        "https://export.arxiv.org/api/query?search_query="
        + quote(query)
        + "&sortBy=submittedDate&sortOrder=descending&max_results=20"
    )
    raw = fetch_bytes(api_url, timeout=30)
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.rsplit("}", 1)[-1]
    default_topic = enabled_paper_topics[0]
    skill_topic = next((t for t in enabled_paper_topics if "skill" in t.lower()), default_topic)
    agent_topic = next((t for t in enabled_paper_topics if "agent" in t.lower()), default_topic)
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
                source=skill_topic if is_skill else agent_topic,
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


def curate_with_gemini(today_str: str, candidates: list, enabled_summary: dict) -> list:
    from google import genai
    from google.genai import types

    allowed_url_map = {norm_url(c["url"]): c["url"] for c in candidates if c.get("url")}
    candidate_images = {norm_url(c["url"]): c["image"] for c in candidates if c.get("url") and c.get("image")}
    unmatched_companies = enabled_summary.get("search_companies", [])
    unmatched_x = enabled_summary.get("enabled_x", [])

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
   - 每家公司最多整合为 1 条完整动态！如果同一家公司有多篇相关官方文章，合并进同一条 summary，并在 links 数组中附上对应的多个官方链接（每个链接配简短中文 label，不超过 16 字）。
   - 忽略纯客户营销软文；若安装了搜索工具，也可核查未提供 RSS 的已启用公司（{", ".join(unmatched_companies) or "无"}）近 24 小时内是否有官方网站一手重磅公告（严禁引用第三方聚合站）。
2. 工程博客进展（category="blogs"）：
   - source 必须严格属于上方已启用的工程博客团队列表。
   - 每个有实质技术更新的团队最多整理为 1 条精华（同日多篇重要文章可合并为 1 条并附多个 links），过滤琐碎小改动。
3. X 最新动态（category="x"）：
   - 仅当上方已启用 X 博主在近 24~48 小时有确凿可验证的 x.com 原帖链接时才收录，否则不输出 x 条目（严禁猜测或编造链接）。
4. 论文精选（category="papers"）：
   - 若论文方向已启用，严格挑选与已启用方向最相关的热门前 3 篇（Top 3）！
   - source 必须使用上方已启用的论文方向名称（如 "Agent 评测" 或 "Skill 评测"）；tag 填 "arXiv:XXXX.XXXXX · Top 1"（以此类推 Top 1~3）。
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
    search_modes = (True, False) if (unmatched_companies or unmatched_x) else (False,)
    for model in GEMINI_MODELS:
        for use_search in search_modes:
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
                curated = []
                for raw_item in raw_items:
                    valid_links = []
                    for lk in raw_item.get("links", []):
                        if not isinstance(lk, dict):
                            continue
                        u = (lk.get("url") or "").strip()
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
                        valid_links.append({"label": str(lk.get("label") or "阅读原文")[:24], "url": u})
                    if not valid_links or not raw_item.get("title") or not raw_item.get("summary"):
                        continue
                    cat = raw_item.get("category", "")
                    if cat not in ("companies", "blogs", "x", "papers"):
                        continue
                    item_id = hashlib.sha256(
                        (cat + "|" + raw_item.get("source", "") + "|" + norm_url(valid_links[0]["url"])).encode()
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
                        if item.get("category") == "papers":
                            continue
                        img_found = ""
                        for lk in item.get("links") or []:
                            nu = norm_url(lk.get("url", ""))
                            if nu in candidate_images and is_valid_cover_image(candidate_images[nu]):
                                img_found = candidate_images[nu]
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
    enabled_x = [s["name"] for s in sources_cfg.get("x", []) if s.get("enabled")]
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

    raw_candidates, failed, search_companies = [], [], []
    seen_urls = set()

    want_anthropic_company = any(c.lower() == "anthropic" for c in enabled_companies)
    want_anthropic_blog = any("anthropic" in b["name"].lower() for b in enabled_blogs)

    for comp in enabled_companies:
        key_lower = comp.lower()
        if key_lower == "anthropic":
            continue
        feed_urls = COMPANY_FEED_CATALOG.get(key_lower, [])
        if not feed_urls:
            search_companies.append(comp)
            continue
        for url in feed_urls:
            try:
                for r in read_feed("companies", comp, url, today):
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
                    for r in read_feed("blogs", bname, url, today):
                        k = ("blogs", r["url"])
                        if k not in seen_urls:
                            seen_urls.add(k)
                            raw_candidates.append(r)
                except Exception as exc:
                    print(f"{bname} ({url}) failed: {exc}", flush=True)
        elif blog.get("url"):
            rows = try_custom_blog_feed("blogs", bname, blog["url"], today)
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

    if enabled_papers:
        for feed_url in ("https://rss.arxiv.org/rss/cs.AI", "https://rss.arxiv.org/rss/cs.CL"):
            try:
                for r in read_feed("papers", enabled_papers[0], feed_url, today, enabled_papers):
                    k = ("papers", r["url"])
                    if k not in seen_urls:
                        seen_urls.add(k)
                        raw_candidates.append(r)
            except Exception as exc:
                print(f"arXiv RSS ({feed_url}) failed: {exc}", flush=True)
        try:
            for r in read_arxiv_recent(today, enabled_papers):
                k = ("papers", r["url"])
                if k not in seen_urls:
                    seen_urls.add(k)
                    raw_candidates.append(r)
        except Exception as exc:
            print(f"arXiv API failed: {exc}", flush=True)

    fresh_pool = [
        c for c in raw_candidates if (c["category"] in ("companies", "blogs") and c["age"] <= 1)
    ][:28] + [c for c in raw_candidates if c["category"] == "papers"][:15]
    print(
        f"Collected {len(raw_candidates)} raw candidates, {len(fresh_pool)} in fresh_pool "
        f"(search_companies={search_companies}, enabled_x={enabled_x})",
        flush=True,
    )

    if not fresh_pool and not search_companies and (ROOT / "latest.json").is_file():
        print("No fresh candidates found; preserving existing latest.json and syncing _site.", flush=True)
        sync_site_only()
        return

    enabled_summary = {
        "companies": enabled_companies,
        "blogs": [b["name"] for b in enabled_blogs],
        "enabled_x": enabled_x,
        "papers": enabled_papers,
        "search_companies": search_companies,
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

    new_urls = {norm_url(lk["url"]) for item in today_curated for lk in item.get("links", [])}
    merged = list(today_curated)
    for old_item in existing_items:
        old_urls = {norm_url(lk["url"]) for lk in old_item.get("links", [])}
        if old_urls & new_urls:
            continue
        if old_item.get("bucket") == "latest":
            old_item = dict(old_item, bucket="recent")
            old_item.pop("is_lead", None)
        merged.append(old_item)

    write_outputs({"date": today_str, "failed": failed, "items": merged})


if __name__ == "__main__":
    main()
