"""Finance news: RSS headlines rewritten by the LLM into original briefs.

A run (``run_news_cycle``) reads the RSS feeds, records every new item for
dedupe, drops stories that are not finance news or that another feed already
carried, writes briefs for the best pending stories in small batches, checks
each brief (no number may appear that is not in the source), attaches a
licensed stock photo, and prunes old rows. Only facts from the RSS headline
and snippet are used; the source article itself is never fetched.
"""

import email.utils
import hashlib
import html
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import UTC, timedelta

import requests
from django.core.cache import cache
from django.db.models import Count
from django.utils import timezone
from django.utils.text import slugify

from . import llm, push
from .models import NewsArticle, NewsSourceItem

logger = logging.getLogger(__name__)

FEEDS = [
    ("Economic Times", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    ("Economic Times", "https://economictimes.indiatimes.com/mf/rssfeeds/359241701.cms"),
    ("Economic Times", "https://economictimes.indiatimes.com/wealth/rssfeeds/837555174.cms"),
    ("LiveMint", "https://www.livemint.com/rss/markets"),
    ("LiveMint", "https://www.livemint.com/rss/money"),
    ("Business Standard", "https://www.business-standard.com/rss/markets-106.rss"),
    ("Hindu BusinessLine", "https://www.thehindubusinessline.com/markets/feeder/default.rss"),
    ("RBI", "https://www.rbi.org.in/pressreleases_rss.xml"),
]
# Sources whose items are always finance news.
ALWAYS_RELEVANT_SOURCES = {"RBI"}

FEED_TIMEOUT = 20
MAX_ITEM_AGE = timedelta(hours=36)
DUPLICATE_WINDOW = timedelta(hours=48)
DUPLICATE_SIMILARITY = 0.5
MAX_ATTEMPTS = 3
MAX_PER_SOURCE_PER_RUN = 4
# One story per LLM call: full articles are long answers, and a short, simple
# job per call avoids cut-off answers, broken JSON and per-minute token limits
# on the free tiers. Batching still works if this is raised.
BATCH_SIZE = 1
SNIPPET_MAX_CHARS = 2500
# Snippet length sent to the LLM; keeps each batch inside free per-minute
# token limits (RBI press releases are long).
PROMPT_SNIPPET_CHARS = 1200
# Pause between LLM batches so per-minute limits can recover.
BATCH_PAUSE_SECONDS = float(os.getenv("NEWS_BATCH_PAUSE_SECONDS", "20"))
RUN_TIME_LIMIT = timedelta(minutes=int(os.getenv("NEWS_RUN_TIME_LIMIT_MINUTES", "25")))
ARTICLE_RETENTION = timedelta(days=365)
SOURCE_ITEM_RETENTION = timedelta(days=30)
# The website lists this much; older articles stay reachable by slug.
LIST_WINDOW = timedelta(days=30)
LOCK_KEY = "news-cycle-lock"

CATEGORIES = dict(NewsArticle.CATEGORY_CHOICES)
CATEGORY_IMAGE_QUERIES = {
    "markets": "stock market chart",
    "mutual_funds": "investment growth savings",
    "economy": "india economy business",
    "personal_finance": "personal finance planning",
    "commodities": "gold commodities",
}

STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "at", "by",
    "with", "from", "as", "is", "are", "was", "be", "its", "it", "this", "that",
    "after", "over", "amid", "says", "said", "new", "how", "why", "what", "will",
}
FINANCE_KEYWORDS = {
    "market", "markets", "nifty", "sensex", "stock", "stocks", "share", "shares",
    "ipo", "ipos", "fund", "funds", "sip", "sips", "mutual", "rbi", "repo",
    "inflation", "gdp", "rupee", "gold", "silver", "crude", "oil", "bank", "banks",
    "banking", "tax", "taxes", "rate", "rates", "bond", "bonds", "yield", "yields",
    "investor", "investors", "investment", "earnings", "profit", "revenue", "fii",
    "fiis", "fpi", "fpis", "dii", "sebi", "nse", "bse", "equity", "equities", "debt",
    "loan", "loans", "emi", "insurance", "pension", "nps", "epf", "ppf", "deposit",
    "deposits", "crypto", "bitcoin", "dividend", "buyback", "stake", "valuation",
    "economy", "fiscal", "budget", "exports", "imports", "monetary", "liquidity",
    "credit", "smallcap", "midcap", "largecap", "index", "etf", "etfs", "commodity",
    "commodities", "metal", "metals", "brokerage", "quarter", "q1", "q2", "q3",
    "q4", "results", "listing", "demat", "forex", "dollar", "rally", "crore",
    "lakh", "price", "prices", "trading", "traders", "portfolio", "returns",
}


# --------------------------------------------------------------------------
# Feeds
# --------------------------------------------------------------------------
def _clean_text(value):
    text = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _parse_date(value, fallback):
    if not value:
        return fallback
    try:
        parsed = email.utils.parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return fallback
    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def parse_feed(xml_bytes, source_name, now=None):
    """Return RSS items as dicts; raises ET.ParseError for broken XML."""
    now = now or timezone.now()
    root = ET.fromstring(xml_bytes)
    items = []
    for node in root.iter("item"):
        title = _clean_text(node.findtext("title"))
        if not title:
            continue
        link = (node.findtext("link") or "").strip()
        guid_source = (node.findtext("guid") or "").strip() or link or title
        items.append(
            {
                "guid": hashlib.sha256(guid_source.encode("utf-8")).hexdigest(),
                "source_name": source_name,
                "title": title[:500],
                "snippet": _clean_text(node.findtext("description"))[:SNIPPET_MAX_CHARS],
                "link": link[:1000],
                "published_at": _parse_date(node.findtext("pubDate"), now),
            }
        )
    return items


def fetch_feed(source_name, url, now=None):
    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; SolidWealthNews/1.0)"},
        timeout=FEED_TIMEOUT,
    )
    response.raise_for_status()
    return parse_feed(response.content, source_name, now=now)


def _title_words(title):
    words = re.findall(r"[a-z0-9]+", title.lower())
    return {w for w in words if w not in STOPWORDS and len(w) > 1}


def _similarity(a, b):
    if len(a) < 4 or len(b) < 4:
        return 0.0
    return len(a & b) / len(a | b)


def is_finance_news(item):
    if item["source_name"] in ALWAYS_RELEVANT_SOURCES:
        return True
    words = set(re.findall(r"[a-z0-9]+", f"{item['title']} {item['snippet']}".lower()))
    return bool(words & FINANCE_KEYWORDS)


def collect_items(now=None, feeds=None):
    """Store new RSS items; returns counts of what happened."""
    now = now or timezone.now()
    counts = {"new": 0, "duplicate": 0, "skipped": 0, "feeds_failed": []}
    recent = [
        (item, _title_words(item.title))
        for item in NewsSourceItem.objects.filter(
            published_at__gte=now - DUPLICATE_WINDOW
        ).exclude(status=NewsSourceItem.STATUS_SKIPPED)
    ]
    known = set(
        NewsSourceItem.objects.filter(
            created_at__gte=now - SOURCE_ITEM_RETENTION
        ).values_list("guid", flat=True)
    )

    for source_name, url in feeds or FEEDS:
        try:
            items = fetch_feed(source_name, url, now=now)
        except Exception as exc:
            logger.warning("News feed failed: %s %s (%s)", source_name, url, exc)
            counts["feeds_failed"].append(f"{source_name}: {type(exc).__name__}")
            continue

        for data in items:
            if data["guid"] in known or data["published_at"] < now - MAX_ITEM_AGE:
                continue
            known.add(data["guid"])
            item = NewsSourceItem(**data)
            words = _title_words(item.title)

            if not is_finance_news(data):
                item.status = NewsSourceItem.STATUS_SKIPPED
                item.save()
                counts["skipped"] += 1
                continue

            match = next(
                (
                    other
                    for other, other_words in recent
                    if _similarity(words, other_words) >= DUPLICATE_SIMILARITY
                ),
                None,
            )
            if match is not None:
                primary = match.duplicate_of or match
                item.status = NewsSourceItem.STATUS_DUPLICATE
                item.duplicate_of = primary
                item.save()
                if primary.article_id:
                    NewsArticle.objects.filter(pk=primary.article_id).update(
                        source_count=primary.duplicates.count() + 1
                    )
                counts["duplicate"] += 1
            else:
                item.save()
                counts["new"] += 1
            recent.append((item, words))
    return counts


def pending_items(limit, now=None):
    """The best stories to write next: most widely carried, then newest."""
    now = now or timezone.now()
    candidates = (
        NewsSourceItem.objects.filter(
            status=NewsSourceItem.STATUS_PENDING,
            attempts__lt=MAX_ATTEMPTS,
            published_at__gte=now - MAX_ITEM_AGE,
        )
        .annotate(carried_by=Count("duplicates"))
        .order_by("-carried_by", "-published_at")
    )
    chosen, per_source = [], {}
    for item in candidates:
        if per_source.get(item.source_name, 0) >= MAX_PER_SOURCE_PER_RUN:
            continue
        per_source[item.source_name] = per_source.get(item.source_name, 0) + 1
        chosen.append(item)
        if len(chosen) >= limit:
            break
    return chosen


# --------------------------------------------------------------------------
# Writing briefs
# --------------------------------------------------------------------------
SYSTEM_PROMPT = """You write original finance news articles for Indian retail investors on the SolidWealth website.

For each story you get only a headline and a short snippet from a news feed. Rules:
- Facts about the story (what happened, who, how much, when, why) must come ONLY from the headline or snippet. Never add numbers, dates, names, quotes or reasons that are not there.
- Write numbers as digits, exactly as they appear in the headline or snippet (e.g. "Rs 4,843 crore", "0.84%"). Never spell amounts out in words, and never use a number that is not in the headline or snippet.
- The background paragraph explains concepts in general terms and contains no specific figures.
- Write in your own words. Do not copy sentences from the snippet.
- Neutral and factual. No buy/sell/hold advice and no predictions.
- If a story is not useful finance news for Indian investors, return {"id": <id>, "skip": true}.

Return ONLY a JSON array, one object per story, with these keys:
- "id": the story id you were given
- "title": a new headline, 6-14 words
- "summary": 2-3 sentences, 40-90 words, used as the article's intro
- "body": an array of exactly 3 paragraphs, each 80-130 words:
    1. What happened: the facts from the headline and snippet, explained clearly.
    2. Background: explain the concepts involved for a non-expert (e.g. what a DRHP or a price band is, how bond yields affect debt funds, what the RBI's role is). General knowledge only; no new claims about this story.
    3. Why it matters: the wider context and what investors may want to keep an eye on, without advice or predictions.
- "key_points": 2-4 short bullet strings
- "investor_impact": 1-2 sentences on what it means for investors, without advice
- "category": one of markets, mutual_funds, economy, personal_finance, commodities
- "importance": 1-10 for an Indian retail investor (10 = RBI rate decision or a market crash; 1 = minor company news)
- "image_query": 2-4 generic words for a stock photo (no company, brand or person names), e.g. "stock market screen", "gold bars", "bank building\""""


def _build_messages(items):
    stories = [
        {
            "id": item.pk,
            "source": item.source_name,
            "headline": item.title,
            "snippet": item.snippet[:PROMPT_SNIPPET_CHARS],
        }
        for item in items
    ]
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(stories, ensure_ascii=False)},
    ]


def _parse_llm_json(text):
    text = re.sub(r"```(?:json)?", "", text or "")
    # The outermost JSON value is whichever bracket comes first; a single
    # object also contains "[" (key_points), so order matters.
    starts = [i for i in (text.find("["), text.find("{")) if i != -1]
    if not starts:
        raise ValueError("no JSON in LLM answer")
    start = min(starts)
    end = text.rfind("]" if text[start] == "[" else "}")
    if end <= start:
        raise ValueError("no JSON in LLM answer")
    data = json.loads(text[start : end + 1])
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        raise ValueError("LLM answer is not a list")
    return data


def _numbers(text):
    found = set()
    for match in re.findall(r"\d+(?:[.,]\d+)*", text or ""):
        value = match.replace(",", "").rstrip(".")
        if "." in value:
            value = value.rstrip("0").rstrip(".")
        found.add(value)
    return found


def _allowed_numbers(item):
    allowed = _numbers(f"{item.title} {item.snippet}") | {str(n) for n in range(11)}
    year = timezone.localtime(item.published_at).year
    for y in (year - 1, year, year + 1):
        allowed |= {str(y), str(y % 100)}
    return allowed


# "four thousand eight hundred crore" and the like: amounts must be digits so
# the number check can compare them with the source.
SPELLED_AMOUNT = re.compile(
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|"
    r"forty|fifty|sixty|seventy|eighty|ninety|hundred)[\s-]+(?:\w+[\s-]+){0,4}?"
    r"(?:thousand|lakh|crore|million|billion|trillion)\b",
    re.IGNORECASE,
)


def validate_brief(data, item):
    """Return a cleaned brief dict, or raise ValueError saying what is wrong."""
    if not isinstance(data, dict):
        raise ValueError("not an object")
    title = str(data.get("title") or "").strip()
    summary = str(data.get("summary") or "").strip()
    body = data.get("body") or []
    impact = str(data.get("investor_impact") or "").strip()
    points = data.get("key_points") or []
    category = str(data.get("category") or "").strip()
    image_query = str(data.get("image_query") or "").strip()[:60]
    try:
        importance = int(data.get("importance"))
    except (TypeError, ValueError) as exc:
        raise ValueError("importance is not a number") from exc

    if not 15 <= len(title) <= 160:
        raise ValueError("title length")
    if not 100 <= len(summary) <= 900:
        raise ValueError("summary length")
    if not isinstance(body, list) or not 2 <= len(body) <= 4:
        raise ValueError("body must have 2-4 paragraphs")
    body = [str(p).strip() for p in body if str(p).strip()]
    if len(body) < 2 or any(not 150 <= len(p) <= 1200 for p in body):
        raise ValueError("body paragraph length")
    if not 150 <= len(" ".join(body).split()) <= 550:
        raise ValueError("body word count")
    if not 30 <= len(impact) <= 700:
        raise ValueError("investor_impact length")
    if not isinstance(points, list) or not 2 <= len(points) <= 5:
        raise ValueError("key_points count")
    points = [str(p).strip() for p in points if str(p).strip()]
    if len(points) < 2 or any(len(p) > 300 for p in points):
        raise ValueError("key_points content")
    if category not in CATEGORIES:
        raise ValueError(f"unknown category {category!r}")
    if not 1 <= importance <= 10:
        raise ValueError("importance out of range")

    all_text = " ".join([title, summary, *body, impact, *points])
    if SPELLED_AMOUNT.search(all_text):
        raise ValueError("amount spelled out in words")
    invented = _numbers(all_text) - _allowed_numbers(item)
    if invented:
        raise ValueError(f"numbers not in source: {sorted(invented)[:5]}")

    return {
        "title": title,
        "summary": summary,
        "body": body,
        "investor_impact": impact,
        "key_points": points,
        "category": category,
        "importance": importance,
        "image_query": image_query or CATEGORY_IMAGE_QUERIES[category],
    }


def _unique_slug(title, item):
    base = slugify(title)[:100].strip("-") or "news"
    return f"{base}-{item.guid[:8]}"


def _create_article(item, brief, provider, now):
    image = find_image(brief["image_query"], brief["category"], now=now)
    article = NewsArticle.objects.create(
        title=brief["title"],
        slug=_unique_slug(brief["title"], item),
        summary=brief["summary"],
        body=brief["body"],
        key_points=brief["key_points"],
        investor_impact=brief["investor_impact"],
        category=brief["category"],
        importance=brief["importance"],
        source_count=item.duplicates.count() + 1,
        source_name=item.source_name,
        source_url=item.link,
        source_published_at=item.published_at,
        llm_provider=provider,
        published_at=now,
        **image,
    )
    item.status = NewsSourceItem.STATUS_WRITTEN
    item.article = article
    item.last_error = ""
    item.save(update_fields=["status", "article", "last_error"])
    return article


def _mark_attempt_failed(item, reason):
    item.attempts += 1
    item.last_error = str(reason)[:255]
    if item.attempts >= MAX_ATTEMPTS:
        item.status = NewsSourceItem.STATUS_FAILED
    item.save(update_fields=["attempts", "status", "last_error"])
    logger.info("News brief rejected for item %s: %s", item.pk, reason)


def write_briefs(items, now=None):
    """Write briefs for items in batches; returns (written, rejected).

    Raises llm.LLMUnavailable when no provider can answer, leaving the
    remaining items pending for the next run.
    """
    now = now or timezone.now()
    written = rejected = 0
    for start in range(0, len(items), BATCH_SIZE):
        batch = items[start : start + BATCH_SIZE]
        text, provider = llm.complete(_build_messages(batch))
        try:
            answers = {str(a.get("id")): a for a in _parse_llm_json(text) if isinstance(a, dict)}
        except ValueError:
            answers = None

        if answers is None and len(batch) > 1:
            # Malformed batch answer: retry the stories one at a time.
            for item in batch:
                w, r = write_briefs([item], now=now)
                written, rejected = written + w, rejected + r
            continue

        # With one story per call there is nothing to mix up, so a lone answer
        # is used even if the model got the id wrong.
        if answers and len(batch) == 1 and len(answers) == 1:
            answers = {str(batch[0].pk): next(iter(answers.values()))}

        for item in batch:
            answer = (answers or {}).get(str(item.pk))
            if answer is None:
                _mark_attempt_failed(item, "missing from LLM answer")
                rejected += 1
            elif answer.get("skip"):
                item.status = NewsSourceItem.STATUS_SKIPPED
                item.save(update_fields=["status"])
            else:
                try:
                    brief = validate_brief(answer, item)
                except ValueError as exc:
                    _mark_attempt_failed(item, str(exc))
                    rejected += 1
                    continue
                _create_article(item, brief, provider, now)
                written += 1
    return written, rejected


# --------------------------------------------------------------------------
# Images (Pexels, then Unsplash; free, licensed for commercial use)
# --------------------------------------------------------------------------
IMAGE_TIMEOUT = 15
UNSPLASH_UTM = "utm_source=solidwealth&utm_medium=referral"
NO_IMAGE = {"image_url": "", "image_credit": "", "image_credit_url": "", "image_source": ""}


def _pexels_photos(query):
    key = os.getenv("PEXELS_API_KEY")
    if not key:
        return []
    response = requests.get(
        "https://api.pexels.com/v1/search",
        params={"query": query, "per_page": 15, "orientation": "landscape"},
        headers={"Authorization": key},
        timeout=IMAGE_TIMEOUT,
    )
    response.raise_for_status()
    return [
        {
            "image_url": p["src"]["large"],
            "image_credit": f"Photo by {p['photographer']} on Pexels",
            "image_credit_url": p.get("url") or "https://www.pexels.com",
            "image_source": "pexels",
        }
        for p in response.json().get("photos", [])
    ]


def _unsplash_photos(query):
    key = os.getenv("UNSPLASH_ACCESS_KEY")
    if not key:
        return []
    response = requests.get(
        "https://api.unsplash.com/search/photos",
        params={"query": query, "per_page": 15, "orientation": "landscape"},
        headers={"Authorization": f"Client-ID {key}"},
        timeout=IMAGE_TIMEOUT,
    )
    response.raise_for_status()
    return [
        {
            "image_url": p["urls"]["regular"],
            "image_credit": f"Photo by {p['user']['name']} on Unsplash",
            "image_credit_url": f"{p['user']['links']['html']}?{UNSPLASH_UTM}",
            "image_source": "unsplash",
            "_download_location": p["links"].get("download_location", ""),
        }
        for p in response.json().get("results", [])
    ]


def _track_unsplash_download(location):
    # Unsplash's API terms ask apps to hit this when a photo is used.
    key = os.getenv("UNSPLASH_ACCESS_KEY")
    if location and key:
        try:
            requests.get(
                location,
                headers={"Authorization": f"Client-ID {key}"},
                timeout=IMAGE_TIMEOUT,
            )
        except requests.RequestException:
            pass


def find_image(query, category, now=None):
    """A photo not used in the last 30 days; empty fields if none is found."""
    now = now or timezone.now()
    used = set(
        NewsArticle.objects.filter(created_at__gte=now - LIST_WINDOW)
        .exclude(image_url="")
        .values_list("image_url", flat=True)
    )
    for search in (_pexels_photos, _unsplash_photos):
        for q in dict.fromkeys([query, CATEGORY_IMAGE_QUERIES.get(category, "finance")]):
            try:
                photos = search(q)
            except Exception as exc:
                logger.warning("Image search failed (%s, %r): %s", search.__name__, q, exc)
                break
            for photo in photos:
                if photo["image_url"] not in used:
                    _track_unsplash_download(photo.pop("_download_location", ""))
                    return photo
    return dict(NO_IMAGE)


# --------------------------------------------------------------------------
# Email picks
# --------------------------------------------------------------------------
def _score(article, now, use_recency=True):
    score = article.importance * 2 + min(article.source_count, 4) * 1.5
    if use_recency:
        hours_old = max((now - article.published_at).total_seconds() / 3600, 0)
        score -= hours_old / 12
    return score + (100 if article.pinned else 0)


def _published():
    return NewsArticle.objects.filter(status=NewsArticle.STATUS_PUBLISHED)


def rank_recent(window, limit, now=None, use_recency=True):
    now = now or timezone.now()
    candidates = list(_published().filter(published_at__gte=now - window))
    candidates.sort(key=lambda a: _score(a, now, use_recency), reverse=True)
    return candidates[:limit]


def select_daily_picks(day=None, limit=5, now=None):
    """Mark the day's email picks: pinned first, then the highest scores."""
    day = day or timezone.localdate()
    picks = rank_recent(timedelta(hours=24), limit, now=now)
    NewsArticle.objects.filter(email_pick_date=day).update(email_pick_date=None)
    NewsArticle.objects.filter(pk__in=[a.pk for a in picks]).update(email_pick_date=day)
    return picks


def get_daily_picks(day=None, limit=5, now=None):
    """The day's picks, or the current best if the morning run made none."""
    day = day or timezone.localdate()
    picks = list(_published().filter(email_pick_date=day)[:limit])
    if picks:
        now = now or timezone.now()
        return sorted(picks, key=lambda a: _score(a, now), reverse=True)
    return rank_recent(timedelta(hours=24), limit, now=now)


def get_weekly_top(limit=5, now=None):
    return rank_recent(timedelta(days=7), limit, now=now, use_recency=False)


def article_page_url(article):
    base = os.getenv("NEWS_PAGE_BASE_URL", "").strip()
    if not base:
        return ""
    return f"{base.rstrip('/')}/{article.slug}"


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------
def cleanup(now=None):
    now = now or timezone.now()
    articles, _ = NewsArticle.objects.filter(
        published_at__lt=now - ARTICLE_RETENTION
    ).delete()
    items, _ = NewsSourceItem.objects.filter(
        created_at__lt=now - SOURCE_ITEM_RETENTION
    ).delete()
    return {"articles_deleted": articles, "items_deleted": items}


def run_news_cycle(max_articles=15, select_picks=False):
    """Fetch, write and publish news; returns a summary dict for the logs."""
    if not cache.add(LOCK_KEY, "1", timeout=int(RUN_TIME_LIMIT.total_seconds()) + 300):
        return {"status": "skipped", "reason": "another news run is in progress"}

    started = time.monotonic()
    now = timezone.now()
    summary = {"status": "ok", "written": 0, "rejected": 0}
    try:
        summary.update(collect_items(now=now))
        items = pending_items(max_articles, now=now)
        for start in range(0, len(items), BATCH_SIZE):
            if time.monotonic() - started > RUN_TIME_LIMIT.total_seconds():
                summary["status"] = "time limit reached"
                break
            if start:
                time.sleep(BATCH_PAUSE_SECONDS)
            try:
                written, rejected = write_briefs(items[start : start + BATCH_SIZE], now=now)
            except llm.LLMUnavailable as exc:
                summary["status"] = f"LLM unavailable ({exc})"
                break
            summary["written"] += written
            summary["rejected"] += rejected
        if select_picks:
            summary["email_picks"] = len(select_daily_picks(now=now))
        # The run's single most important new story goes to the app.
        summary["push"] = push.push_top_story(since=now, now=timezone.now())
        summary.update(cleanup(now=now))
    finally:
        cache.delete(LOCK_KEY)
    summary["seconds"] = round(time.monotonic() - started, 1)
    return summary
