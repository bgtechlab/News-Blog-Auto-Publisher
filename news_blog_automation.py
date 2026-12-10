import asyncio
from datetime import datetime, timezone, timedelta
import base64
import json
import logging
import os
import re
import sys
import time
from html import escape
import xml.etree.ElementTree as ET
import requests
import urllib3
from urllib.parse import urlparse, urljoin
from bs4 import BeautifulSoup
from g4f.client import Client
from github import Auth, Github
from github.GithubException import UnknownObjectException, GithubException
from telegram import Bot
from buffer_publisher import send_news_post_to_buffer

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# ================= 0. IST DATE / TIME HELPERS =================
# GitHub Actions UTC me chalta hai, isliye hamesha IST (UTC+5:30) use karo.
IST = timezone(timedelta(hours=5, minutes=30))
HINDI_MONTHS = ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून",
                "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"]


def ist_now():
    return datetime.now(IST)


def ist_date_hi(dt=None):
    dt = dt or ist_now()
    return f"{dt.day:02d} {HINDI_MONTHS[dt.month - 1]} {dt.year}"


# ================= 1. CONFIGURATION =================
# SURAKSHA NOTE: koi bhi secret yahan hardcode NAHI karna — sirf GitHub Secrets
# (environment variables) se aayega. Isse accidentally public commit hone par
# bhi koi token leak nahi hota.
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
REPO_NAME = os.getenv("GITHUB_REPO", "bgnewswab/sgnewswab")
SITE_BASE_URL = os.getenv("SITE_BASE_URL", "https://bgnewswab.github.io/sgnewswab").rstrip("/")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

if not GITHUB_TOKEN:
    raise ValueError("GITHUB_TOKEN environment variable / secret me nahi mila!")

DEFAULT_FALLBACK_IMAGE = f"{SITE_BASE_URL}/assets/images/default-news.jpg"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "hi,en-US;q=0.9,en;q=0.8",
}

client = Client()

# AI: सिर्फ़ मुफ़्त g4f providers (कोई API key नहीं). एक fail हो तो अगला आज़माया जाता है।
G4F_PROVIDERS = [p.strip() for p in os.getenv(
    "G4F_PROVIDERS",
    "Cloudflare"  # आखिरी विकल्प: 10-Dec run में हर बार timeout हुआ
).split(",") if p.strip()]
G4F_AUTO_MODELS = [m.strip() for m in os.getenv("G4F_AUTO_MODELS", "gpt-4o-mini,gpt-4o").split(",") if m.strip()]
AI_ROUNDS = int(os.getenv("AI_ROUNDS", "3"))          # पूरी list कितनी बार घूमे
AI_CALL_TIMEOUT = int(os.getenv("AI_CALL_TIMEOUT", "90"))   # एक call का max समय (सेकंड); सफल calls 20-70s लेती हैं
META_BUDGET_SEC = int(os.getenv("META_BUDGET_SEC", "120"))  # मेटा/सारांश के लिए कुल समय — fail हो तो title-fallback चलता है
BODY_BUDGET_SEC = int(os.getenv("BODY_BUDGET_SEC", "600"))  # पूरे लेख के लिए कुल समय; इसके बाद संक्षिप्त खबर publish होती है
_AI_DEADLINE = 0.0
_DEAD_LABELS = set()   # जो provider/model इस run में 402 (credits ख़त्म) दे चुका, उसे दोबारा नहीं आज़माना
_STRIKES = {}          # label -> लगातार कितनी बार fail/बेकार जवाब
MAX_STRIKES = 3


def _start_ai_budget(seconds):
    global _AI_DEADLINE
    _AI_DEADLINE = time.time() + seconds


def _ai_time_left():
    return _AI_DEADLINE - time.time()

# ================= 2. ADVANCED SCRAPER =================
def _has_keyword(text_lower, keywords):
    """English keywords ko poore shabd ki tarah match karta hai (jaise 'ai' ab 'rain' me nahi milega).
    Hindi keywords substring se match hote hain."""
    for k in keywords:
        if k.isascii():
            if re.search(rf"\b{re.escape(k)}\b", text_lower):
                return True
        elif k in text_lower:
            return True
    return False


def fallback_category_detection(text):
    text_lower = text.lower()
    if _has_keyword(text_lower, ["cricket", "match", "dpl", "score", "ipl", "football", "trophy", "sports", "खेल"]):
        return "Sports"
    elif _has_keyword(text_lower, ["election", "bjp", "congress", "parliament", "minister", "modi", "governance", "राजनीति"]):
        return "Politics"
    elif _has_keyword(text_lower, ["ai", "mobile", "app", "tech", "software", "google", "apple", "टेक"]):
        return "Tech"
    elif _has_keyword(text_lower, ["recruitment", "vacancy", "admit card", "exam", "railway", "jobs", "नौकरी"]):
        return "Jobs"
    elif _has_keyword(text_lower, ["sensex", "nifty", "tax", "budget", "bank", "economy", "बिजनेस"]):
        return "Business"
    elif _has_keyword(text_lower, ["movie", "actor", "box office", "bollywood", "cinema", "मनोरंजन"]):
        return "Entertainment"
    return "National"


def _fetch_rendered_html(url):
    """JavaScript-heavy publisher pages ko headless Chromium se load karein.

    scrape_news_article() async main loop ke andar synchronous chal raha hai.
    Playwright Sync API ko usi event-loop thread mein chalane par error aata hai,
    isliye active asyncio loop ho to browser fetch ko dedicated thread mein chalayein.
    """
    def _run_browser():
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
                try:
                    page = browser.new_page(
                        user_agent=HEADERS["User-Agent"],
                        locale="hi-IN",
                        extra_http_headers={"Accept-Language": "hi,en-US;q=0.9,en;q=0.8"}
                    )
                    response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:
                        pass
                    page.wait_for_timeout(2500)
                    html = page.content()
                    status = response.status if response else None
                    logging.info("Rendered browser fetch status=%s, html_chars=%s", status, len(html))
                    # CAPTCHA/denial page ko article samajh kar use na karein.
                    if len(html) > 1500 and not re.search(
                        r"access denied|verify you are human|captcha", html, re.I
                    ):
                        return html
                finally:
                    browser.close()
        except Exception as e:
            logging.warning("Rendered browser fallback failed: %s", e)
        return ""

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _run_browser()

    # Sync Playwright ko running asyncio loop ke same thread mein na chalayein.
    import threading
    result = {"html": ""}
    def _worker():
        result["html"] = _run_browser()
    worker = threading.Thread(target=_worker, name="playwright-rendered-fetch", daemon=True)
    worker.start()
    worker.join(timeout=65)
    if worker.is_alive():
        logging.warning("Rendered browser fallback timed out after 65 seconds.")
        return ""
    return result["html"]


def _jsonld_articles(soup):
    """JSON-LD blocks se Article/NewsArticle metadata collect karo."""
    found = []
    for script in soup.find_all("script", attrs={"type": re.compile(r"application/ld\+json", re.I)}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            parsed = json.loads(raw.strip())
        except Exception:
            continue
        stack = parsed if isinstance(parsed, list) else [parsed]
        while stack:
            item = stack.pop(0)
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                if isinstance(item.get("@graph"), list):
                    stack.extend(item["@graph"])
                typ = item.get("@type", [])
                if isinstance(typ, str):
                    typ = [typ]
                if any(t in ("Article", "NewsArticle", "ReportageNewsArticle", "BlogPosting") for t in typ):
                    found.append(item)
    return found


def _meta_content(soup, *keys):
    for key in keys:
        tag = (soup.find("meta", attrs={"property": key}) or
               soup.find("meta", attrs={"name": key}))
        if tag and tag.get("content"):
            value = tag.get("content").strip()
            if value:
                return value
    return ""


def _is_cricinfo_url(url):
    try:
        host = urlparse(url).netloc.lower().split(":")[0]
        return host == "cricinfo.com" or host.endswith(".cricinfo.com") or host == "espncricinfo.com" or host.endswith(".espncricinfo.com")
    except Exception:
        return False


def _resolve_cricinfo_homepage(url, session):
    """Homepage/section URL diya ho to usme se pehla actual Hindi story URL choose karo."""
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    if not _is_cricinfo_url(url) or path not in ("/hindi", ""):
        return url
    try:
        response = session.get(url, timeout=20)
        if response.status_code != 200:
            logging.warning("Cricinfo homepage HTTP status: %s", response.status_code)
            return url
        soup = BeautifulSoup(response.content, "html.parser")
        for anchor in soup.select('a[href*="/hindi/story/"]'):
            href = (anchor.get("href") or "").strip()
            if not href:
                continue
            story_url = urljoin(response.url, href).split("#")[0]
            story_path = urlparse(story_url).path
            if "/hindi/story/" in story_path and story_path.rstrip("/") != "/hindi/story":
                logging.info("🏏 Cricinfo homepage se latest story mili: %s", story_url)
                return story_url
    except Exception as e:
        logging.warning("Cricinfo homepage story discovery failed: %s", e)
    logging.warning("Cricinfo homepage par koi /hindi/story/ link nahi mila.")
    return None


def _find_alternative_news_urls(url, limit=5):
    """Cricinfo 403 hone par Google News RSS se same match/topic ki doosri publisher links dhoondo."""
    try:
        path_words = urlparse(url).path.strip("/").split("/")
        slug = path_words[-2] if len(path_words) > 1 and path_words[-1].lower() in ("match-report", "match-details", "scorecard") else (path_words[-1] if path_words else "")
        # Match IDs and generic suffixes search query ko noisy na banayein.
        query = re.sub(r"-\d{5,}", " ", slug)
        query = re.sub(r"[-_]+", " ", query)
        query = re.sub(r"\b(match report|match details|scorecard)\b", " ", query, flags=re.I)
        query = re.sub(r"\s+", " ", query).strip()
        if not query:
            return []
        rss_url = "https://news.google.com/rss/search?q=" + requests.utils.quote(query + " cricket", safe="") + "&hl=en-IN&gl=IN&ceid=IN:en"
        response = requests.get(rss_url, headers=HEADERS, timeout=20)
        response.raise_for_status()
        root = ET.fromstring(response.content)
        candidates = []
        seen = {url.rstrip("/")}
        for item in root.findall(".//item"):
            link = (item.findtext("link") or "").strip()
            if not link:
                continue
            try:
                resolved = requests.get(link, headers=HEADERS, timeout=15, allow_redirects=True, stream=True)
                final_url = resolved.url.split("#")[0]
                resolved.close()
            except Exception:
                final_url = link
            host = urlparse(final_url).netloc.lower().split(":")[0]
            if not final_url.startswith("http") or _is_cricinfo_url(final_url):
                continue
            if host.endswith("google.com") or host.endswith("google.co.in") or final_url.rstrip("/") in seen:
                continue
            seen.add(final_url.rstrip("/"))
            candidates.append(final_url)
            if len(candidates) >= limit:
                break
        logging.info("Alternative publisher candidates found: %s", len(candidates))
        return candidates
    except Exception as e:
        logging.warning("Alternative source discovery failed: %s", e)
        return []


def scrape_news_article(url):
    logging.info(f"🔄 Processing Source URL: {url[:100]}...")

    session = requests.Session()
    session.headers.update(HEADERS)

    # User homepage URL de sakta hai; Cricinfo Hindi homepage se actual story choose karo.
    url = _resolve_cricinfo_homepage(url, session)
    if not url:
        return None

    now_ist = ist_now()
    data = {
        "title": "",
        "image": "",
        "content": "",
        "category": "Sports" if _is_cricinfo_url(url) else "National",
        "source_url": url,
        "published_date": ist_date_hi(now_ist),
        "published_time": now_ist.strftime("%I:%M %p") + " IST",
        "published_iso": now_ist.isoformat(),
    }

    res = None
    rendered_html = ""

    # Cricinfo ka article HTML kabhi anti-bot/JS ke peeche hota hai.
    # Browser fallback pehle try karo; agar na chale to regular requests use honge.
    if _is_cricinfo_url(url):
        rendered_html = _fetch_rendered_html(url)

    if not rendered_html:
        for attempt in range(3):
            try:
                res = session.get(url, timeout=25)
                if res.status_code == 200:
                    break
                logging.warning("Scrape HTTP status %s (attempt %s)", res.status_code, attempt + 1)
            except Exception as e:
                logging.warning(f"⚠️ Scraping attempt {attempt + 1} failed: {e}")
                time.sleep(2)

    if not rendered_html and (not res or res.status_code != 200):
        logging.error("❌ Website inaccessible via HTTP and browser fallback.")
        return None

    try:
        html_source = rendered_html if rendered_html else res.content
        soup = BeautifulSoup(html_source, "html.parser")
        structured = _jsonld_articles(soup)
        article_meta = structured[0] if structured else {}

        # Cricinfo pages can render story text in metadata / non-standard DOM;
        # structured metadata and OpenGraph are tried before generic selectors.
        title_candidates = [
            article_meta.get("headline", ""),
            article_meta.get("name", ""),
            _meta_content(soup, "og:title", "twitter:title"),
            (soup.find("h1").get_text(" ", strip=True) if soup.find("h1") else ""),
            (soup.title.get_text(" ", strip=True) if soup.title else ""),
        ]
        for candidate in title_candidates:
            candidate = re.sub(r"\s+", " ", str(candidate or "")).strip()
            candidate = re.sub(r"\s*[-|]\s*(NDTV|AajTak|Jagran|News18|AmarUjala|Dainik|ESPNcricinfo|Cricinfo).*$", "", candidate, flags=re.IGNORECASE)
            if len(candidate) > 5:
                data["title"] = candidate
                break

        img = article_meta.get("image", "")
        if isinstance(img, list):
            img = next((x for x in img if isinstance(x, str)), "")
        if isinstance(img, dict):
            img = img.get("url") or img.get("contentUrl") or ""
        if not isinstance(img, str) or not img.startswith("http"):
            img = _meta_content(soup, "og:image", "twitter:image")
        data["image"] = img if isinstance(img, str) and img.startswith("http") else DEFAULT_FALLBACK_IMAGE

        # First prefer publisher article containers, then known body selectors.
        content_selectors = [
            '[data-testid*="article"]', '[class*="StoryBody"]', '[class*="story-body"]',
            '[class*="article-body"]', '[class*="ArticleBody"]', '[class*="content"]',
            "article", ".article-content", ".story-content", ".detail-content",
            ".news-content", ".main-content", ".post-content", ".entry-content",
            "#articleBody", "#storyContent"
        ]
        full_content = ""
        for selector in content_selectors:
            content_elem = soup.select_one(selector)
            if not content_elem:
                continue
            for unwanted in content_elem.select("script, style, iframe, nav, footer, .social-share, .advertisement, .related-stories"):
                unwanted.decompose()
            content_parts = [
                re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
                for p in content_elem.find_all("p")
            ]
            content_parts = [p for p in content_parts if len(p) > 35]
            candidate_text = "\n\n".join(content_parts[:30])
            if len(candidate_text) > len(full_content):
                full_content = candidate_text
            if len(full_content) >= 250:
                break

        # Some publishers expose the story body directly in NewsArticle JSON-LD.
        if len(full_content) < 120:
            body = article_meta.get("articleBody") or article_meta.get("description") or ""
            if isinstance(body, str) and len(body.strip()) > len(full_content):
                full_content = body.strip()

        # Last fallback: visible paragraphs, excluding menus and tiny fragments.
        if len(full_content) < 120:
            paragraphs = []
            for p in soup.find_all("p"):
                text = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
                if len(text) > 45 and text not in paragraphs:
                    paragraphs.append(text)
            full_content = "\n\n".join(paragraphs[:20])

        if not data["title"] or not full_content.strip():
            logging.warning("Initial extraction incomplete (title=%s, content_chars=%s); retrying with rendered browser HTML.",
                bool(data["title"]), len(full_content.strip()))
            retry_html = _fetch_rendered_html(url) if _is_cricinfo_url(url) and not rendered_html else ""
            if retry_html:
                retry_soup = BeautifulSoup(retry_html, "html.parser")
                retry_structured = _jsonld_articles(retry_soup)
                retry_meta = retry_structured[0] if retry_structured else {}
                if not data["title"]:
                    retry_title = retry_meta.get("headline") or retry_meta.get("name") or _meta_content(retry_soup, "og:title", "twitter:title")
                    if not retry_title and retry_soup.find("h1"):
                        retry_title = retry_soup.find("h1").get_text(" ", strip=True)
                    if retry_title:
                        data["title"] = re.sub(r"\s+", " ", str(retry_title)).strip()
                if not data["image"] or data["image"] == DEFAULT_FALLBACK_IMAGE:
                    retry_image = retry_meta.get("image", "")
                    if isinstance(retry_image, dict):
                        retry_image = retry_image.get("url") or retry_image.get("contentUrl") or ""
                    if isinstance(retry_image, list):
                        retry_image = next((x for x in retry_image if isinstance(x, str)), "")
                    data["image"] = retry_image or _meta_content(retry_soup, "og:image", "twitter:image") or data["image"]
                if len(full_content.strip()) < 120:
                    retry_parts = [re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
                                   for p in retry_soup.find_all("p")]
                    retry_parts = [p for p in retry_parts if len(p) > 45]
                    full_content = "\n\n".join(retry_parts[:25]) or str(retry_meta.get("articleBody") or "")
            if not data["title"]:
                logging.error("Article title extraction failed. URL=%s, HTTP_status=%s, rendered=%s",
                              url, getattr(res, "status_code", None), bool(rendered_html or retry_html))
                return None
            if len(full_content.strip()) < 80:
                logging.error("Article body extraction failed. URL=%s, title=%r, content_chars=%s, HTTP_status=%s, rendered=%s",
                              url, data["title"], len(full_content.strip()), getattr(res, "status_code", None), bool(rendered_html or retry_html))
                return None

        data["content"] = full_content.strip()
        data["category"] = "Sports" if _is_cricinfo_url(url) else fallback_category_detection(f"{data['title']} {data['content']}")
        logging.info("✅ Extracted article: title=%r, content_chars=%s", data["title"], len(data["content"]))

    except Exception as e:
        logging.exception(f"⚠️ Scraping Error: {e}")
        return None

    return data


# ================= 3. ENHANCED SEO & AI GENERATOR =================
def _strip_fences(text):
    text = re.sub(r"^```[a-zA-Z]*\n?", "", (text or "").strip())
    return re.sub(r"\n?```$", "", text).strip()


def _call_with_timeout(fn, timeout):
    import concurrent.futures as cf
    ex = cf.ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(fn)
    try:
        return fut.result(timeout=timeout)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _g4f_candidates(prompt):
    """पहले तय providers एक-एक करके, फिर g4f का auto-routing — हर जवाब yield होता है।"""
    import g4f.Provider as gp
    attempts = [(f"auto:{m}", None, m) for m in G4F_AUTO_MODELS]
    for name in G4F_PROVIDERS:
        prov = getattr(gp, name, None)
        if prov is not None and getattr(prov, "working", True):
            attempts.append((name, prov, getattr(prov, "default_model", "") or ""))
    attempts = [a for a in attempts if a[0] not in _DEAD_LABELS]
    # लगातार fail होने वाले छोड़ो; सब ऐसे ही हों तो सबको फिर मौका दो
    healthy = [a for a in attempts if _STRIKES.get(a[0], 0) < MAX_STRIKES]
    if not healthy:
        _STRIKES.clear()
        healthy = attempts

    for label, prov, model in healthy:
        left = _ai_time_left()
        if left <= 5:
            logging.warning("⏱️ AI का समय-बजट ख़त्म — आगे कोशिश नहीं।")
            return
        def _run():
            kwargs = {"model": model, "messages": [{"role": "user", "content": prompt}]}
            if prov is not None:
                kwargs["provider"] = prov
            return client.chat.completions.create(**kwargs).choices[0].message.content
        try:
            content = _call_with_timeout(_run, min(AI_CALL_TIMEOUT, left))
        except Exception as e:
            _STRIKES[label] = _STRIKES.get(label, 0) + 1
            logging.warning(f"⚠️ g4f {label} fail: {type(e).__name__} {str(e)[:150]}")
            if "402" in str(e):
                _DEAD_LABELS.add(label)
                logging.warning(f"🚫 {label} में credits नहीं — इस run में दोबारा नहीं आज़माऊँगा।")
            continue
        if content and len(content.strip()) > 10:
            logging.info(f"🤖 g4f {label} से जवाब मिला")
            yield label, _strip_fences(content)
        else:
            _STRIKES[label] = _STRIKES.get(label, 0) + 1


def get_ai_response(prompt, validate=None, rounds=None):
    """मुफ़्त g4f providers बारी-बारी से; validate(text) -> (ok, reason) पास न हो तो अगला।"""
    total_rounds = rounds or AI_ROUNDS
    for rnd in range(1, total_rounds + 1):
        for label, text in _g4f_candidates(prompt):
            ok, reason = validate(text) if validate else (True, "")
            if ok:
                _STRIKES.pop(label, None)
                return text
            _STRIKES[label] = _STRIKES.get(label, 0) + 1
            logging.warning(f"⚠️ AI जवाब रिजेक्ट ({label}): {reason} | जवाब: {' '.join(text.split())[:120]!r}")
        if rnd < total_rounds:
            if _ai_time_left() <= 25:
                break
            logging.info(f"🔁 Round {rnd} में सही जवाब नहीं मिला, 20 सेकंड बाद फिर कोशिश...")
            time.sleep(20)
    return ""


def _shingles(text, n=6):
    words = re.findall(r"\w+", re.sub(r"<[^>]+>", " ", text or "").lower())
    return {" ".join(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


def copy_overlap(article_html, source_text):
    """AI article के कितने 6-शब्द टुकड़े स्रोत से हूबहू मिलते हैं (0.0 – 1.0)।"""
    a = _shingles(article_html)
    if not a:
        return 1.0
    return len(a & _shingles(source_text)) / len(a)


# पूरे लेख की सीमा. 8-Dec के सफल run में असली मिलान 4% था; fail runs में छोटे/सूची-वाले स्रोत (नाम, award, स्कोर)
# पर 25-39% मिलान आया जो स्वाभाविक दोहराव है, इसलिए हिस्सा-स्तर की सीमा थोड़ी ढीली, अंतिम जाँच सख़्त।
MAX_COPY_OVERLAP = float(os.getenv("MAX_COPY_OVERLAP", "0.30"))
SECTION_COPY_OVERLAP = float(os.getenv("SECTION_COPY_OVERLAP", "0.40"))


SECTION_FIND = re.compile(r"@@\s*([A-Za-z_ ]+?)\s*@@")
SECTION_KEYS = {
    "SEO_TITLE": "seo_title", "META_DESCRIPTION": "meta_description", "URL_SLUG": "url_slug",
    "FOCUS_KEYWORD": "focus_keyword", "CATEGORY": "category", "TAGS": "tags",
    "SHORT_SUMMARY": "short_summary", "QUICK_SUMMARY": "quick_summary",
    "FEATURED_SNIPPET": "featured_snippet", "ARTICLE_BODY": "article_body", "FAQS": "faqs",
}


def _loose_json(text):
    """AI का JSON अक्सर थोड़ा टूटा होता है (कच्ची newline, आगे-पीछे text) — जितना हो सके पढ़ो।"""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return {}
    for candidate in (m.group(0), re.sub(r",\s*([}\]])", r"\1", m.group(0))):
        try:
            data = json.loads(candidate, strict=False)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def parse_ai_output(text):
    """@@SECTION@@ format पढ़ो; न मिले तो JSON. हमेशा dict लौटाता है।"""
    text = _strip_fences(text or "")
    parts = re.split(r"@@\s*([A-Za-z_ ]{3,30}?)\s*@@", text)
    data = {}
    if len(parts) > 2:
        for key, val in zip(parts[1::2], parts[2::2]):
            k = re.sub(r"[\s_]+", "_", key.strip().upper())
            field = SECTION_KEYS.get(k) or ("article_body" if "BODY" in k or k.startswith("ARTICLE") else None)
            val = re.sub(r"^[\s#*`]+|[\s#*`]+$", "", re.sub(r"^```[a-z]*\s*|\s*```$", "", val.strip()))
            if not field or not val:
                continue
            if field == "tags":
                data[field] = [t.strip(" #") for t in re.split(r"[,\n]", val) if t.strip(" #")][:8]
            elif field == "quick_summary":
                data[field] = [re.sub(r"^[-*•\d.)\s]+", "", l).strip() for l in val.splitlines() if l.strip()][:6]
            elif field == "faqs":
                qa = re.findall(r"(?:Q|प्रश्न)\s*[:：]\s*(.+?)\s*\n\s*(?:A|उत्तर)\s*[:：]\s*(.+?)(?=\n\s*(?:Q|प्रश्न)\s*[:：]|\Z)", val, re.S)
                data[field] = [{"question": q.strip(), "answer": a.strip()} for q, a in qa]
            elif field in ("short_summary", "article_body") and "<" not in val:
                data[field] = "".join(f"<p>{p.strip()}</p>" for p in re.split(r"\n\s*\n", val) if p.strip())
            else:
                data[field] = val if field == "article_body" else " ".join(val.split())
    if not data.get("article_body") and len(parts) > 2:
        # नाम गड़बड़ हो तो सबसे लंबा हिस्सा ही article मानो
        longest = max(parts[2::2], key=lambda v: len(v.strip()), default="").strip()
        if len(longest.split()) >= 250:
            data["article_body"] = longest if "<" in longest else "".join(f"<p>{q.strip()}</p>" for q in re.split(r"\n\s*\n", longest) if q.strip())
    if not data.get("article_body"):
        j = _loose_json(text)
        if j:
            data = {**j, **{k: v for k, v in data.items() if v}}
    return data



def build_brief(title, content, source_url, ai_parts):
    """AI पूरा लेख न बना पाए तब भी खबर छपे: AI के बने हिस्से + स्रोत का छोटा उद्धरण और लिंक।
    पूरा स्रोत कभी कॉपी नहीं होता (अधिकतम 2 वाक्य / 45 शब्द)।"""
    sentences = [x.strip() for x in re.split(r"(?<=[।?!])\s+|(?<=\.)\s+", content.strip()) if x.strip()]
    words = " ".join(sentences[:2]).split()
    quote = " ".join(words[:45]) + ("…" if len(words) > 45 else "")
    link = f'<a href="{escape(source_url)}" target="_blank" rel="nofollow noopener">पूरी खबर मूल स्रोत पर पढ़ें</a>'
    return "\n".join([
        f"<h2>खबर संक्षेप में</h2><p>{escape(title)}</p>",
        *ai_parts,
        f"<h2>स्रोत से</h2><blockquote><p>{escape(quote)}</p></blockquote><p>{link}</p>",
    ])


def generate_seo_content_hinglish(news_data):
    title = re.sub(r"\s+[-|–]\s+[A-Za-z0-9][^\u0900-\u097F]*$", "", news_data["title"]).strip() or news_data["title"]
    content = news_data["content"]
    source_url = news_data["source_url"]

    prompt = f"""
    तुम एक Professional Hindi News Editor हो। नीचे दी गई Reference Material सिर्फ़ तथ्यों का स्रोत है।
    इसी खबर पर SG News के लिए एक बिल्कुल नई, मौलिक हिंदी रिपोर्ट लिखो जो Google Search, Google News
    और AI Search (ChatGPT, Gemini, Perplexity) में उद्धृत (cite) होने लायक हो।

    सख़्त नियम:
    1. अपने शब्दों में लिखो — स्रोत का कोई भी वाक्य या 6 से ज़्यादा शब्दों का टुकड़ा हूबहू कॉपी मत करो।
       (किसी व्यक्ति का सीधा बयान quote कर सकते हो, पर "उन्होंने कहा" के साथ और छोटा।)
    2. सिर्फ़ Reference Material में दिए तथ्य लिखो। कोई नया आँकड़ा, तारीख, नाम या बयान मत गढ़ो।
       जो पता नहीं, उसके बारे में अनुमान मत लगाओ।
    3. article_body का पहला <p> 40-60 शब्दों में पूरी खबर बताए: कौन, क्या, कब, कहाँ, क्यों।
    4. हर <h2> के ठीक नीचे पहला वाक्य उस heading के सवाल का सीधा जवाब हो; पैराग्राफ 2-4 वाक्य के रखो।
    5. आँकड़े/स्कोर/तारीखें स्पष्ट लिखो; जहाँ उचित हो एक छोटी <table> या <ul> सूची दो।
    6. "स्रोत के अनुसार", "रिपोर्ट के मुताबिक" जैसे attribution वाक्य इस्तेमाल करो।
    7. भाषा सरल, निष्पक्ष हिंदी; clickbait नहीं। seo_title पूरा वाक्य हो, बीच में कटा न हो।
    8. जवाब ठीक नीचे दिए गए @@SECTION@@ format में ही दो — हर section नई लाइन पर, कोई JSON या ``` नहीं।

    Headline: {title}
    Reference Material: {content}

    Output Format (हर @@नाम@@ अलग लाइन पर, उसके नीचे उसका content):
    @@SEO_TITLE@@
    60-70 अक्षरों का पूरा, बिना clickbait वाला हिंदी शीर्षक
    @@META_DESCRIPTION@@
    150-160 अक्षरों का विवरण
    @@URL_SLUG@@
    english-seo-friendly-slug (सिर्फ़ english छोटे अक्षर और -)
    @@FOCUS_KEYWORD@@
    2-4 शब्दों का मुख्य keyword
    @@CATEGORY@@
    इनमें से एक: Politics, Sports, Tech, Jobs, Business, Entertainment, National
    @@TAGS@@
    Tag1, Tag2, Tag3, Tag4, Tag5
    @@SHORT_SUMMARY@@
    2-3 वाक्यों में खबर की भूमिका
    @@QUICK_SUMMARY@@
    - बिंदु 1
    - बिंदु 2
    - बिंदु 3
    - बिंदु 4
    @@FEATURED_SNIPPET@@
    40-60 शब्दों में सीधा उत्तर: क्या हुआ
    @@FAQS@@
    Q: प्रश्न 1?
    A: उत्तर 1
    Q: प्रश्न 2?
    A: उत्तर 2
    Q: प्रश्न 3?
    A: उत्तर 3
    @@END@@
    """

    # दो चरण: (1) मेटा/सारांश/FAQ छोटे जवाब में, (2) लेख अलग call में — मुफ़्त models लंबा
    # structured जवाब बीच में छोड़ देते थे, अलग call में पूरा लेख देते हैं।
    def _validate_meta(text):
        d = parse_ai_output(text)
        if not d.get("seo_title") or not (d.get("short_summary") or d.get("featured_snippet")):
            return False, f"मेटा अधूरा; मिले sections: {SECTION_FIND.findall(text or '')}"
        return True, ""

    def _clean_body(text):
        t = _strip_fences(text or "")
        t = re.sub(r"^\s*[#*\s]*@@[A-Za-z_ ]+@@[*\s]*$", "", t, flags=re.M).strip()
        if "<p" not in t:
            t = "".join(f"<p>{q.strip()}</p>" for q in re.split(r"\n\s*\n", t) if q.strip())
        return t

    # मुफ़्त models एक बार में ~150-200 शब्द ही देते हैं, इसलिए लेख हिस्सों में बनता है
    # (हर call = एक <h2> + पैराग्राफ); स्रोत भी ~350 शब्द का होता है, इसलिए लक्ष्य 250-450 शब्द।
    SECTIONS = [
        ("intro", "बिना heading के सिर्फ़ एक <p> (40-60 शब्द) जिसमें पूरी खबर हो: कौन, क्या, कब, कहाँ, क्यों।"),
        ("क्या है मामला?", "<h2>क्या है मामला?</h2> और उसके नीचे 2 <p> (कुल 80-120 शब्द)। पहला वाक्य सीधा जवाब हो।"),
        ("मुख्य बातें और बयान", "<h2> (खबर के हिसाब से उचित heading) और उसके नीचे 2 <p> या <ul> (कुल 80-120 शब्द): किसने क्या कहा, आँकड़े/तथ्य।"),
        ("आगे क्या?", "<h2>आगे क्या होगा?</h2> और 1-2 <p> (कुल 50-90 शब्द): आगे की संभावित कार्रवाई, सिर्फ़ खबर में दिए तथ्यों के आधार पर।"),
    ]

    def _section_validator(text):
        body = _clean_body(text)
        words = len(re.sub(r"<[^>]+>", " ", body).split())
        if words < 35:
            return False, f"हिस्सा बहुत छोटा ({words} शब्द)"
        overlap = copy_overlap(body, content)
        if overlap > SECTION_COPY_OVERLAP:
            return False, f"स्रोत से {overlap:.0%} हूबहू कॉपी"
        return True, ""

    def _generate_body():
        _start_ai_budget(BODY_BUDGET_SEC)
        parts, done, failed = [], [], 0
        for name, instr in SECTIONS:
            earlier = ("पहले लिखे जा चुके हिस्से (दोहराना मत): " + " | ".join(done)) if done else ""
            sec_prompt = f"""
    तुम एक Professional Hindi News Editor हो। नीचे की Reference Material सिर्फ़ तथ्यों का स्रोत है।
    इस खबर के लेख का सिर्फ़ यह हिस्सा अपने शब्दों में लिखो: {instr}
    सिर्फ़ HTML लिखो — कोई भूमिका, markdown, JSON या ``` नहीं।
    नियम: स्रोत का कोई वाक्य या 6+ शब्दों का टुकड़ा हूबहू कॉपी मत करो; कोई नया आँकड़ा/नाम/बयान मत गढ़ो;
    भाषा सरल और निष्पक्ष हिंदी।
    {earlier}

    Headline: {title}
    Reference Material: {content}
    """
            raw = get_ai_response(sec_prompt, validate=_section_validator, rounds=4)
            if raw:
                html_part = _clean_body(raw)
                parts.append(html_part)
                done.append(re.sub(r"<[^>]+>", " ", html_part).split("।")[0].strip()[:80])
                logging.info(f"✅ हिस्सा '{name}' बन गया")
            else:
                logging.warning(f"⚠️ हिस्सा '{name}' नहीं बना")
                failed += 1
                if failed >= 2:   # 2 हिस्से fail = 3 का लक्ष्य अब पूरा नहीं हो सकता
                    logging.warning("⚠️ 2 हिस्से fail — आगे कोशिश बेकार, रुक रहा हूँ।")
                    break
        body = "\n".join(parts)
        words = len(re.sub(r"<[^>]+>", " ", body).split())
        overlap = copy_overlap(body, content)
        logging.info(f"📝 लेख: {len(parts)}/{len(SECTIONS)} हिस्से, {words} शब्द, स्रोत से मिलान {overlap:.0%}")
        if len(parts) >= 3 and words >= 200 and overlap <= MAX_COPY_OVERLAP:
            return body
        logging.warning("📰 पूरा AI लेख नहीं बना — संक्षिप्त खबर (स्रोत उद्धरण + लिंक) publish होगी।")
        return build_brief(title, content, source_url, parts if overlap <= MAX_COPY_OVERLAP else [])

    _start_ai_budget(META_BUDGET_SEC)
    meta_raw = get_ai_response(prompt, validate=_validate_meta)
    if not meta_raw:
        logging.warning("⚠️ मेटा नहीं बना; title-आधारित fallback मेटा इस्तेमाल होगा।")
    body_raw = _generate_body()
    raw_response = meta_raw or ""

    # Structured fallback (agar AI ka JSON kharab ya adhura ho)
    cat_fallback = fallback_category_detection(f"{title} {content}")
    fallback_slug = re.sub(r"[^\w\s-]", "", news_data["title"].lower()).strip().replace(" ", "-")[:50]
    fallback_data = {
        "seo_title": title[:65],
        "meta_description": f"{title[:140]}... पूरा विवरण पढ़ें।",
        "url_slug": fallback_slug or f"news-{int(time.time())}",
        "focus_keyword": title.split()[0] if title.split() else "News",
        "related_keywords": ["Breaking News", "Latest Update"],
        "short_summary": f"<p>{title}</p>",
        "quick_summary": [title],
        "featured_snippet": title[:60],
        "article_body": f"<h2>मुख्य समाचार</h2><p>{content}</p>",
        "faqs": [],
        "category": cat_fallback,
        "tags": ["News", "Updates"],
    }

    parsed = parse_ai_output(raw_response)
    parsed["article_body"] = _clean_body(body_raw)

    # AI ke khali/missing fields fallback se bhar jaate hain (KeyError nahi aayega)
    ai_data = {**fallback_data, **{k: v for k, v in parsed.items() if v}}

    # static पेज का URL इसी slug से बनता है — सिर्फ़ english a-z, 0-9 और "-"
    clean_slug = re.sub(r"[^a-z0-9]+", "-", str(ai_data.get("url_slug", "")).lower()).strip("-")
    ai_data["url_slug"] = "-".join(clean_slug.split("-")[:9]) or f"news-{int(time.time())}"

    valid_categories = ["Politics", "Sports", "Tech", "Jobs", "Business", "Entertainment", "National"]
    if ai_data.get("category") not in valid_categories:
        ai_data["category"] = cat_fallback

    faqs = [
        f for f in ai_data.get("faqs", [])
        if isinstance(f, dict) and f.get("question") and f.get("answer")
    ]

    # Generate Google FAQ Schema (JSON-LD)
    faq_schema = ""
    if faqs:
        schema_dict = {
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": [
                {
                    "@type": "Question",
                    "name": item["question"],
                    "acceptedAnswer": {
                        "@type": "Answer",
                        "text": item["answer"]
                    }
                } for item in faqs
            ]
        }
        faq_schema = f'<script type="application/ld+json">\n{json.dumps(schema_dict, ensure_ascii=False, indent=2)}\n</script>'

    # Construct Clean HTML Code for Rendering
    quick_bullets = "".join([f"<li>{item}</li>" for item in ai_data.get("quick_summary", [])])

    faq_html_list = ""
    for faq in faqs:
        faq_html_list += f"<h4>Q: {faq['question']}</h4><p>A: {faq['answer']}</p>"

    final_html = f"""
    <div class="short-summary-box">
        {ai_data.get('short_summary', '')}
    </div>

    <div class="quick-summary-box">
        <h3>📌 मुख्य बिंदु (Quick Summary)</h3>
        <ul>
            {quick_bullets}
        </ul>
    </div>

    <div class="featured-snippet-box">
        <p><strong>संक्षेप में:</strong> {ai_data.get('featured_snippet', '')}</p>
    </div>

    {ai_data.get('article_body', '')}

    <div class="article-faq-section">
        <h2>अक्सर पूछे जाने वाले प्रश्न (FAQ)</h2>
        {faq_html_list}
    </div>

    <div class="source-credit">
        <p><strong>स्रोत और संदर्भ:</strong> यह रिपोर्ट प्राथमिक जानकारी एवं <a href="{source_url}" target="_blank" rel="nofollow noopener">आधिकारिक स्रोत</a> के आधार पर निष्पक्ष रूप से तैयार की गई है।</p>
    </div>

    {faq_schema}
    """

    return {
        "seo_title": ai_data["seo_title"],
        "meta_description": ai_data["meta_description"],
        "article_html": final_html,
        "category": ai_data["category"],
        "url_slug": ai_data["url_slug"],
        "focus_keyword": ai_data.get("focus_keyword", ""),
        "tags": ai_data.get("tags", [])
    }


# ================= 4. SITEMAP & ROBOTS GENERATORS =================
def generate_sitemap_xml(news_list):
    urlset = ET.Element("urlset", xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")

    today_ist = ist_now().strftime("%Y-%m-%d")

    u_node = ET.SubElement(urlset, "url")
    ET.SubElement(u_node, "loc").text = f"{SITE_BASE_URL}/"
    ET.SubElement(u_node, "lastmod").text = today_ist
    ET.SubElement(u_node, "changefreq").text = "always"
    ET.SubElement(u_node, "priority").text = "1.0"

    for item in news_list[:100]:
        node = ET.SubElement(urlset, "url")
        ET.SubElement(node, "loc").text = f"{SITE_BASE_URL}/article.html?id={item['id']}"
        # Har khabar ki apni asli tarikh (purani khabron me 'published' na ho to aaj ki)
        ET.SubElement(node, "lastmod").text = (item.get("published") or today_ist)[:10]
        ET.SubElement(node, "changefreq").text = "weekly"
        ET.SubElement(node, "priority").text = "0.8"

    return ET.tostring(urlset, encoding="utf-8", method="xml").decode("utf-8")


def generate_robots_txt():
    return f"""User-agent: *
Allow: /

Sitemap: {SITE_BASE_URL}/sitemap.xml
"""


# ================= 5. PUBLISH TO GITHUB =================
def publish_to_github_batch(seo_data, news_data):
    if not GITHUB_TOKEN or GITHUB_TOKEN == "YOUR_GITHUB_TOKEN":
        logging.error("❌ GITHUB_TOKEN सेट नहीं है!")
        return None

    try:
        auth = Auth.Token(GITHUB_TOKEN)
        g = Github(auth=auth)
        repo = g.get_repo(REPO_NAME)

        json_file_path = "data/news.json"

        try:
            file_content = repo.get_contents(json_file_path, ref="main")
            # GitHub Contents API may return encoding="none" for large files.
            # In that case ContentFile.decoded_content cannot be used; read the blob directly.
            if getattr(file_content, "encoding", None) == "base64":
                raw_json = file_content.decoded_content
            else:
                logging.info("ℹ️ data/news.json returned encoding=%s; reading Git blob directly.", getattr(file_content, "encoding", None))
                blob = repo.get_git_blob(file_content.sha)
                # PyGithub GitBlob exposes base64 text in .content, not .decoded_content.
                raw_json = base64.b64decode(blob.content)
            existing_data = json.loads(raw_json.decode("utf-8"))
            file_sha = file_content.sha
        except UnknownObjectException as e:
            if getattr(e, "status", None) != 404:
                raise
            logging.warning(f"ℹ️ {json_file_path} does not exist; creating it.")
            existing_data = []
            file_sha = None
        except Exception:
            logging.exception(f"❌ Cannot read {json_file_path}; not treating it as missing.")
            raise


        for article in existing_data:
            if article.get("source_url") == news_data["source_url"] or article.get("slug") == seo_data["url_slug"]:
                logging.warning("⚠️ यह खबर पहले से मौजूद है। Skipping...")
                return f"{SITE_BASE_URL}/article.html?id={article['id']}"

        new_id = max([item.get("id", 0) for item in existing_data], default=0) + 1
        related_ids = [item["id"] for item in existing_data if item.get("category") == seo_data["category"]][:3]

        img_alt_text = f"{seo_data['focus_keyword']} - {seo_data['seo_title']}"

        new_article = {
            "id": new_id,
            "slug": seo_data["url_slug"],
            "title": seo_data["seo_title"],
            "summary": seo_data["meta_description"],
            "content": seo_data["article_html"],
            "author": "SG News Team",
            "date": news_data["published_date"],
            "time": news_data["published_time"],
            "published": news_data["published_iso"],
            "category": seo_data["category"],
            "image": news_data["image"],
            "image_alt": img_alt_text,
            "tags": seo_data.get("tags", ["News"]),
            "isHero": True,
            "isTrending": True,
            "views": f"{round(1.2 + (new_id % 5) * 0.4, 1)}k",
            "readTime": f"{max(2, len(seo_data['article_html'].split()) // 150)} मिनट",
            "source_url": news_data["source_url"],
            "related_ids": related_ids
        }

        for item in existing_data:
            item["isHero"] = False

        existing_data.insert(0, new_article)

        if len(existing_data) > 100:
            existing_data = existing_data[:100]

        updated_json_str = json.dumps(existing_data, ensure_ascii=False, indent=2)
        published_url = f"{SITE_BASE_URL}/article.html?id={new_id}"

        if file_sha:
            try:
                latest_file = repo.get_contents(json_file_path, ref="main")
                repo.update_file(json_file_path, f"Auto Publish ID {new_id}: {seo_data['seo_title']}", updated_json_str, latest_file.sha, branch="main")
            except GithubException as e:
                if getattr(e, "status", None) == 422:
                    latest_file = repo.get_contents(json_file_path, ref="main")
                    repo.update_file(json_file_path, f"Auto Publish ID {new_id}: {seo_data['seo_title']} (retry)", updated_json_str, latest_file.sha, branch="main")
                else:
                    raise
        else:
            repo.create_file(json_file_path, f"Auto Create ID {new_id}: {seo_data['seo_title']}", updated_json_str, branch="main")


        # अगर site repo में scripts/build_static.py है तो sitemap/robots/static पेज वही
        # GitHub Action बनाता है — यहाँ से overwrite नहीं करते। न हो तो पुराना तरीका।
        try:
            repo.get_contents("scripts/build_static.py", ref="main")
            site_builder = True
        except UnknownObjectException:
            site_builder = False

        if not site_builder:
            for path, text in (("robots.txt", generate_robots_txt()),
                               ("sitemap.xml", generate_sitemap_xml(existing_data))):
                try:
                    f = repo.get_contents(path, ref="main")
                    repo.update_file(path, f"Auto Update {path}", text, f.sha, branch="main")
                except UnknownObjectException as e:
                    if getattr(e, "status", None) != 404:
                        raise
                    repo.create_file(path, f"Auto Create {path}", text, branch="main")

        logging.info(f"✅ पब्लिश सफल! URL: {published_url}")
        return published_url

    except Exception as e:
        logging.exception(f"❌ GitHub Batch Commit Error: {e}")
        raise


# ================= 6. TELEGRAM POSTING =================
async def send_telegram_post(news_data, seo_data, post_url):
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        return

    caption = f"""📰 <b>{seo_data['seo_title']}</b>

📂 <b>श्रेणी:</b> #{seo_data['category']}
📅 <b>प्रकाशित:</b> {news_data['published_date']}, {news_data['published_time']}
📖 <b>पूरी रिपोर्ट:</b> {post_url}"""

    temp_img_path = f"temp_tg_{int(time.time())}.jpg"
    photo_sent = False

    try:
        async with Bot(token=TELEGRAM_BOT_TOKEN) as bot:
            if news_data.get("image") and news_data["image"].startswith("http"):
                try:
                    img_res = requests.get(news_data["image"], headers=HEADERS, timeout=10)
                    if img_res.status_code == 200:
                        with open(temp_img_path, "wb") as f:
                            f.write(img_res.content)
                        with open(temp_img_path, "rb") as photo_file:
                            await bot.send_photo(chat_id=TELEGRAM_CHAT_ID, photo=photo_file, caption=caption[:1024], parse_mode="HTML")
                        photo_sent = True
                except Exception as e:
                    logging.warning(f"⚠️ Telegram Photo Upload Error: {e}")
                finally:
                    if os.path.exists(temp_img_path):
                        os.remove(temp_img_path)

            if not photo_sent:
                try:
                    await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=caption, parse_mode="HTML")
                except Exception as e:
                    logging.error(f"⚠️ Telegram Delivery Error: {e}")
    except Exception as e:
        logging.error(f"❌ Telegram Bot Error: {e}")


# ================= 7. MAIN PROCESS =================
async def process_news(url):
    news_data = scrape_news_article(url)

    # Cricinfo frequently returns HTTP 403 in GitHub Actions. If that happens,
    # discover accessible coverage of the same match/topic and clearly use that
    # publisher's URL as the credited source instead of pretending it came from Cricinfo.
    if not news_data and _is_cricinfo_url(url):
        logging.warning("Cricinfo source failed; searching alternative publisher coverage.")
        for alternative_url in _find_alternative_news_urls(url):
            if _is_cricinfo_url(alternative_url):
                continue
            logging.info("Trying alternative source: %s", alternative_url)
            alternative_data = scrape_news_article(alternative_url)
            if alternative_data and alternative_data.get("title") and len(alternative_data.get("content", "").strip()) >= 80:
                news_data = alternative_data
                news_data["source_url"] = alternative_url
                logging.info("Using alternative publisher source: %s", alternative_url)
                break

    if not news_data:
        raise RuntimeError("Scrape failed: Cricinfo HTTP 403/blocked and no accessible alternative article could be extracted.")

    seo_data = generate_seo_content_hinglish(news_data)
    if not seo_data:
        raise RuntimeError("AI generation failed: valid SEO response nahi mila.")

    post_url = publish_to_github_batch(seo_data, news_data)
    if not post_url:
        raise RuntimeError("Publish failed: GitHub URL return nahi hua.")

    if post_url:
        await send_telegram_post(news_data, seo_data, post_url)
        # Buffer failure must never undo or fail the website article publication.
        send_news_post_to_buffer(news_data, seo_data, post_url)

    return post_url


async def _notify_telegram_plain(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        async with Bot(token=TELEGRAM_BOT_TOKEN) as bot:
            await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=message, parse_mode="HTML")
    except Exception as e:
        logging.error(f"Telegram notify failed: {e}")


async def main():
    # GitHub Actions ke liye: URLs env var (NEWS_URLS, space/comma separated) se aate hain.
    # Agar woh nahi mila to command line args, warna (local testing ke liye) manually poochega.
    env_urls = os.getenv("NEWS_URLS", "").strip()
    if env_urls:
        input_urls = env_urls
    elif len(sys.argv) > 1:
        input_urls = " ".join(sys.argv[1:])
    else:
        input_urls = input("\n🔗 News URL(s) - Space separated: ").strip()

    urls_list = [u.strip() for u in re.split(r"[\s,]+", input_urls) if u.strip().startswith("http")]

    if not urls_list:
        logging.error("❌ कोई वैध URL नहीं मिला।")
        await _notify_telegram_plain("⚠️ Koi valid news URL provide nahi hui.")
        return

    await _notify_telegram_plain(f"🚀 <b>News automation shuru hua</b>\n{len(urls_list)} URL(s) process honge.")

    any_success = False
    for url in urls_list:
        try:
            post_url = await process_news(url)
            logging.info(f"✅ Completed: {post_url}")
            any_success = True
        except Exception as e:
            logging.exception(f"❌ Error processing {url}")
            await _notify_telegram_plain(
                f"❌ Process fail ho gaya.\n🔗 {url}\n\n"
                f"<b>Exact error:</b> <code>{str(e)[:1200]}</code>"
            )
        await asyncio.sleep(5)

    if not any_success:
        await _notify_telegram_plain("⚠️ Kisi bhi URL se news publish nahi ho payi. GitHub Actions run ko failed mark kiya ja raha hai; logs me exact error dekhein.")
        # Telegram notification ke baad bhi non-zero exit code dein, taaki
        # GitHub Actions galat tarike se green/success na dikhaye.
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Process stopped by user.")
    except Exception as e:
        logging.error(f"Execution Error: {e}")
        try:
            asyncio.run(_notify_telegram_plain(f"❌ <b>Automation CRASH ho gaya</b>\n<code>{e}</code>"))
        except Exception:
            pass
        raise
