import json
import os
from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from . import llm, news
from .models import EmailSubscriber, LLMProviderUsage, NewsArticle, NewsSourceItem

FAKE_KEYS = {
    "LLM_PROVIDER_ORDER": "groq,nvidia",
    "GROQ_API_KEY": "fake-groq",
    "NVIDIA_API_KEY": "fake-nvidia",
}

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<item>
  <title>GQG Partners pares 1% stake in JSW Energy for Rs 713 crore</title>
  <link>https://example.com/a</link>
  <guid>https://example.com/a</guid>
  <description><![CDATA[<p>GQG sold a 0.84% stake for Rs 713 crore &amp; halved its holding.</p>]]></description>
  <pubDate>Fri, 11 Dec 2026 05:00:00 +0530</pubDate>
</item>
<item>
  <title>Second story</title>
  <link>https://example.com/b</link>
</item>
</channel></rss>"""


def make_item(title, source="LiveMint", snippet="", hours_ago=1, **kwargs):
    data = {
        "guid": f"{source}-{title}"[:64],
        "source_name": source,
        "title": title,
        "snippet": snippet,
        "link": "https://example.com/x",
        "published_at": timezone.now() - timedelta(hours=hours_ago),
    }
    data.update(kwargs)
    return NewsSourceItem.objects.create(**data)


def make_article(title="Nifty hits record high as banks rally", **kwargs):
    data = {
        "title": title,
        "slug": f"slug-{NewsArticle.objects.count()}-{abs(hash(title)) % 10000}",
        "summary": "Summary text " * 10,
        "key_points": ["One", "Two"],
        "investor_impact": "Impact text for investors.",
        "category": "markets",
        "importance": 5,
        "source_name": "LiveMint",
        "source_url": "https://example.com/source",
        "source_published_at": timezone.now(),
        "published_at": timezone.now(),
    }
    data.update(kwargs)
    return NewsArticle.objects.create(**data)


def good_brief(item_id, **overrides):
    brief = {
        "id": item_id,
        "title": "GQG halves its JSW Energy holding in Rs 713 crore sale",
        "summary": (
            "Global investor GQG Partners sold a 0.84% stake in JSW Energy, raising "
            "about Rs 713 crore and cutting its holding in the power producer by half."
        ),
        "body": [
            "Global investment firm GQG Partners has sold a 0.84% stake in JSW Energy, "
            "raising about Rs 713 crore from the transaction. The sale roughly halves the "
            "firm's holding in the power producer, according to the report, and comes as "
            "large foreign investors continue to rebalance their positions in Indian "
            "companies.",
            "A stake sale of this kind usually happens through a block deal, where a large "
            "number of shares change hands in a single negotiated transaction rather than "
            "through ordinary trading on the exchange. Institutional investors use block "
            "deals to buy or sell big positions without moving the share price too much "
            "during regular market hours. Details of such deals are disclosed publicly "
            "by the exchanges after the trading session ends.",
            "For investors, changes in holdings by well-known foreign funds are often watched "
            "as a signal of sentiment, although a single sale can reflect many reasons, "
            "including portfolio rebalancing. Shareholders may want to follow future "
            "shareholding disclosures to see whether other institutions change positions, "
            "and how the company's own business updates compare with expectations.",
        ],
        "key_points": ["Stake sold: 0.84%", "Deal size: Rs 713 crore"],
        "investor_impact": "Large foreign investors trimming stakes can add short-term selling pressure.",
        "category": "markets",
        "importance": 6,
        "image_query": "power plant",
    }
    brief.update(overrides)
    return brief


class FeedParsingTests(TestCase):
    def test_parses_items_and_cleans_html(self):
        items = news.parse_feed(RSS, "Economic Times")
        self.assertEqual(len(items), 2)
        first = items[0]
        self.assertEqual(first["source_name"], "Economic Times")
        self.assertEqual(
            first["snippet"], "GQG sold a 0.84% stake for Rs 713 crore & halved its holding."
        )
        self.assertEqual(first["published_at"].isoformat(), "2026-12-11T05:00:00+05:30")
        self.assertEqual(len(first["guid"]), 64)
        # Missing pubDate falls back to "now".
        self.assertIsNotNone(items[1]["published_at"])

    def test_collect_skips_non_finance_dedupes_and_ignores_old(self):
        now = timezone.now()

        def item(title, source, hours_ago=1, snippet=""):
            return {
                "guid": f"{source}:{title}",
                "source_name": source,
                "title": title,
                "snippet": snippet,
                "link": "",
                "published_at": now - timedelta(hours=hours_ago),
            }

        feeds = {
            "ET": [
                item("Sensex jumps 800 points as banking stocks rally", "ET"),
                item("Monsoon festival draws record crowds in Kerala", "ET"),
                item("Old Nifty story about markets", "ET", hours_ago=72),
            ],
            "Mint": [item("Sensex jumps 800 points as banking stocks rally strongly", "Mint")],
        }
        with patch.object(news, "fetch_feed", side_effect=lambda name, url, now: feeds[name]):
            counts = news.collect_items(now=now, feeds=[("ET", "u1"), ("Mint", "u2")])

        self.assertEqual(counts["new"], 1)
        self.assertEqual(counts["duplicate"], 1)
        self.assertEqual(counts["skipped"], 1)
        dup = NewsSourceItem.objects.get(status=NewsSourceItem.STATUS_DUPLICATE)
        self.assertEqual(dup.duplicate_of.source_name, "ET")

        # A second run sees the same guids and adds nothing.
        with patch.object(news, "fetch_feed", side_effect=lambda name, url, now: feeds[name]):
            counts = news.collect_items(now=now, feeds=[("ET", "u1"), ("Mint", "u2")])
        self.assertEqual(counts["new"] + counts["duplicate"] + counts["skipped"], 0)

    def test_failing_feed_is_reported_not_raised(self):
        with patch.object(news, "fetch_feed", side_effect=requests.ConnectionError()):
            counts = news.collect_items(feeds=[("Broken", "u")])
        self.assertEqual(counts["feeds_failed"], ["Broken: ConnectionError"])

    def test_pending_items_prefers_widely_carried_and_caps_per_source(self):
        lone = make_item("Lone market story", source="ET", hours_ago=1)
        big = make_item("Big market story", source="Mint", hours_ago=5)
        make_item(
            "Big market story elsewhere",
            source="BS",
            status=NewsSourceItem.STATUS_DUPLICATE,
            duplicate_of=big,
        )
        for i in range(6):
            make_item(f"ET story {i}", source="ET", hours_ago=2 + i)

        chosen = news.pending_items(limit=10)
        self.assertEqual(chosen[0], big)
        self.assertIn(lone, chosen)
        self.assertEqual(
            sum(1 for c in chosen if c.source_name == "ET"), news.MAX_PER_SOURCE_PER_RUN
        )


class BriefValidationTests(TestCase):
    def setUp(self):
        self.item = make_item(
            "GQG Partners pares 1% stake in JSW Energy for Rs 713 crore",
            snippet="GQG Partners sold a 0.84% stake in JSW Energy for Rs 713 crore.",
        )

    def test_accepts_good_brief(self):
        brief = news.validate_brief(good_brief(self.item.pk), self.item)
        self.assertEqual(brief["category"], "markets")
        self.assertEqual(brief["image_query"], "power plant")

    def test_rejects_short_or_missing_body(self):
        with self.assertRaisesRegex(ValueError, "body"):
            news.validate_brief(good_brief(self.item.pk, body=[]), self.item)
        with self.assertRaisesRegex(ValueError, "body"):
            news.validate_brief(
                good_brief(self.item.pk, body=["Too short.", "Also short."]), self.item
            )

    def test_rejects_invented_numbers_in_body(self):
        body = good_brief(0)["body"]
        body = [body[0], body[1] + " Such deals often settle in 15 minutes.", body[2]]
        with self.assertRaisesRegex(ValueError, "numbers not in source"):
            news.validate_brief(good_brief(self.item.pk, body=body), self.item)

    def test_rejects_amounts_spelled_out_in_words(self):
        summary = good_brief(0)["summary"].replace("Rs 713 crore", "seven hundred thirteen crore")
        with self.assertRaisesRegex(ValueError, "spelled out"):
            news.validate_brief(good_brief(self.item.pk, summary=summary), self.item)

    def test_rejects_invented_numbers(self):
        data = good_brief(self.item.pk, summary=good_brief(0)["summary"] + " Shares fell 4.5%.")
        with self.assertRaisesRegex(ValueError, "numbers not in source"):
            news.validate_brief(data, self.item)

    def test_rejects_bad_category_and_missing_fields(self):
        with self.assertRaisesRegex(ValueError, "category"):
            news.validate_brief(good_brief(self.item.pk, category="sports"), self.item)
        with self.assertRaisesRegex(ValueError, "title"):
            news.validate_brief(good_brief(self.item.pk, title=""), self.item)

    def test_allows_small_counts_and_current_year(self):
        year = timezone.localtime(self.item.published_at).year
        data = good_brief(
            self.item.pk,
            key_points=["Stake sold: 0.84%", f"Second sale in {year}", "2 big deals"],
        )
        news.validate_brief(data, self.item)


@patch.object(news, "find_image", return_value=dict(news.NO_IMAGE))
class WriteBriefsTests(TestCase):
    def setUp(self):
        self.item = make_item(
            "GQG Partners pares 1% stake in JSW Energy for Rs 713 crore",
            snippet="GQG Partners sold a 0.84% stake in JSW Energy for Rs 713 crore.",
        )

    def test_writes_article_from_batch_answer(self, _img):
        other = make_item("Local cricket club elects new president")
        answer = json.dumps([good_brief(self.item.pk), {"id": other.pk, "skip": True}])
        with patch.object(llm, "complete", return_value=(f"```json\n{answer}\n```", "groq")):
            written, rejected = news.write_briefs([self.item, other])

        self.assertEqual((written, rejected), (1, 0))
        article = NewsArticle.objects.get()
        self.assertEqual(article.llm_provider, "groq")
        self.assertEqual(article.source_name, "LiveMint")
        self.assertEqual(len(article.body), 3)
        self.assertTrue(article.slug.startswith("gqg-halves-its-jsw-energy-holding"))
        self.item.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.item.status, NewsSourceItem.STATUS_WRITTEN)
        self.assertEqual(other.status, NewsSourceItem.STATUS_SKIPPED)

    @patch.object(news, "BATCH_SIZE", 2)
    def test_malformed_batch_is_retried_one_by_one(self, _img):
        second = make_item("Sensex rises 500 points", snippet="Sensex rose 500 points.")
        answers = [
            ("not json at all", "groq"),
            (json.dumps(good_brief(self.item.pk)), "groq"),
            ("still broken", "nvidia"),
        ]
        with patch.object(llm, "complete", side_effect=answers):
            written, rejected = news.write_briefs([self.item, second])
        self.assertEqual((written, rejected), (1, 1))
        second.refresh_from_db()
        self.assertEqual(second.attempts, 1)
        self.assertEqual(second.status, NewsSourceItem.STATUS_PENDING)
        self.assertEqual(second.last_error, "missing from LLM answer")

    def test_single_story_answer_with_wrong_id_is_still_used(self, _img):
        answer = json.dumps([good_brief(999999)])
        with patch.object(llm, "complete", return_value=(answer, "groq")):
            self.assertEqual(news.write_briefs([self.item]), (1, 0))
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, NewsSourceItem.STATUS_WRITTEN)

    def test_item_fails_after_max_attempts(self, _img):
        bad = json.dumps([good_brief(self.item.pk, category="sports")])
        with patch.object(llm, "complete", return_value=(bad, "groq")):
            for _ in range(news.MAX_ATTEMPTS):
                news.write_briefs([self.item])
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, NewsSourceItem.STATUS_FAILED)
        self.assertEqual(self.item.last_error, "unknown category 'sports'")
        self.assertFalse(NewsArticle.objects.exists())


class NewsCycleTests(TestCase):
    def setUp(self):
        cache.delete(news.LOCK_KEY)

    @patch.object(news, "collect_items", return_value={"new": 1})
    def test_llm_outage_leaves_items_pending(self, _collect):
        item = make_item("Sensex rises 500 points", snippet="Sensex rose 500 points.")
        with patch.object(llm, "complete", side_effect=llm.LLMUnavailable("all down")):
            summary = news.run_news_cycle()
        self.assertTrue(summary["status"].startswith("LLM unavailable"))
        item.refresh_from_db()
        self.assertEqual(item.status, NewsSourceItem.STATUS_PENDING)
        self.assertEqual(item.attempts, 0)
        self.assertIsNone(cache.get(news.LOCK_KEY))

    def test_second_run_is_skipped_while_locked(self):
        cache.add(news.LOCK_KEY, "1", timeout=60)
        self.assertEqual(news.run_news_cycle()["status"], "skipped")

    def test_cleanup_keeps_a_year_of_articles(self):
        old = make_article(published_at=timezone.now() - timedelta(days=400))
        recent = make_article(title="Recent story", published_at=timezone.now() - timedelta(days=200))
        news.cleanup()
        self.assertFalse(NewsArticle.objects.filter(pk=old.pk).exists())
        self.assertTrue(NewsArticle.objects.filter(pk=recent.pk).exists())


def _response(status=200, payload=None, headers=None):
    response = Mock()
    response.status_code = status
    response.headers = headers or {}
    response.json.return_value = payload or {}
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(response=response)
    else:
        response.raise_for_status.return_value = None
    return response


def _chat(text):
    return _response(payload={"choices": [{"message": {"content": text}}]})


@patch.dict(os.environ, FAKE_KEYS)
class LLMChainTests(TestCase):
    @patch("api.llm.requests.post")
    def test_rate_limited_provider_falls_through_and_cools_down(self, post):
        post.side_effect = [
            _response(429, headers={"Retry-After": "30"}),
            _chat("hello"),
            _chat("again"),
        ]
        self.assertEqual(llm.complete([{"role": "user", "content": "hi"}]), ("hello", "nvidia"))
        groq = LLMProviderUsage.objects.get(provider="groq")
        self.assertGreater(groq.disabled_until, timezone.now())
        self.assertEqual(groq.last_error, "HTTP 429")

        # Groq is cooling down, so the next call goes straight to NVIDIA.
        self.assertEqual(llm.complete([{"role": "user", "content": "hi"}]), ("again", "nvidia"))
        self.assertEqual(post.call_count, 3)
        self.assertIn("nvidia", post.call_args.args[0])

    @patch("api.llm.requests.post")
    def test_auth_error_disables_provider_for_the_day(self, post):
        post.side_effect = [_response(401), _chat("ok")]
        llm.complete([{"role": "user", "content": "hi"}])
        groq = LLMProviderUsage.objects.get(provider="groq")
        self.assertEqual(timezone.localtime(groq.disabled_until).date(), timezone.localdate())
        self.assertEqual(timezone.localtime(groq.disabled_until).hour, 23)

    @patch("api.llm.requests.post")
    def test_daily_cap_is_respected(self, post):
        LLMProviderUsage.objects.create(
            provider="groq", date=timezone.localdate(), calls=llm.daily_cap("groq")
        )
        post.return_value = _chat("ok")
        self.assertEqual(llm.complete([{"role": "user", "content": "hi"}])[1], "nvidia")

    @patch("api.llm.requests.post")
    def test_all_failing_raises_unavailable(self, post):
        post.side_effect = requests.Timeout()
        with self.assertRaises(llm.LLMUnavailable):
            llm.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(
            LLMProviderUsage.objects.get(provider="nvidia").failures, 1
        )

    @patch("api.llm.requests.post")
    def test_groq_reasoning_model_thinks_briefly_and_cutoffs_fall_through(self, post):
        cut_off = _response(
            payload={"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
        )
        post.side_effect = [cut_off, _chat("ok")]
        self.assertEqual(llm.complete([{"role": "user", "content": "hi"}]), ("ok", "nvidia"))
        groq_payload = post.call_args_list[0].kwargs["json"]
        nvidia_payload = post.call_args_list[1].kwargs["json"]
        self.assertEqual(groq_payload["reasoning_effort"], "low")
        self.assertNotIn("reasoning_effort", nvidia_payload)
        self.assertIn("cut off", LLMProviderUsage.objects.get(provider="groq").last_error)

    @patch("api.llm.time.sleep")
    @patch("api.llm.requests.post")
    def test_waits_out_short_cooldown_when_all_providers_are_limited(self, post, sleep):
        post.side_effect = [
            _response(429, headers={"Retry-After": "20"}),
            _response(429, headers={"Retry-After": "10"}),
        ]
        # After the wait, both are still "cooling down" in the DB, so clear them
        # the way time passing would.
        def pass_time(_seconds):
            LLMProviderUsage.objects.update(disabled_until=None)
            post.side_effect = [_chat("after wait")]

        sleep.side_effect = pass_time
        self.assertEqual(
            llm.complete([{"role": "user", "content": "hi"}]), ("after wait", "groq")
        )
        self.assertTrue(9 <= sleep.call_args.args[0] <= 12)

    @patch("api.llm.time.sleep")
    @patch("api.llm.requests.post")
    def test_long_cooldown_is_not_waited_for(self, post, sleep):
        post.side_effect = [
            _response(429, headers={"Retry-After": "600"}),
            _response(429, headers={"Retry-After": "600"}),
        ]
        with self.assertRaises(llm.LLMUnavailable):
            llm.complete([{"role": "user", "content": "hi"}])
        sleep.assert_not_called()

    @patch("api.llm.requests.post")
    def test_nvidia_uses_its_default_model_and_longer_timeout(self, post):
        post.side_effect = [_response(401), _chat("ok")]
        with patch.dict(os.environ, {"NVIDIA_MODEL": ""}):
            llm.complete([{"role": "user", "content": "hi"}])
        nvidia_call = post.call_args_list[1]
        self.assertEqual(nvidia_call.kwargs["json"]["model"], "minimaxai/minimax-m3.1-flash")
        self.assertEqual(nvidia_call.kwargs["timeout"], 180)
        self.assertEqual(post.call_args_list[0].kwargs["timeout"], llm.REQUEST_TIMEOUT)

    @patch.dict(os.environ, {"GROQ_API_KEY": "", "NVIDIA_API_KEY": ""})
    def test_no_keys_raises_unavailable(self):
        with self.assertRaisesRegex(llm.LLMUnavailable, "no LLM provider"):
            llm.complete([{"role": "user", "content": "hi"}])


class ImageTests(TestCase):
    def _pexels(self, urls):
        return _response(
            payload={
                "photos": [
                    {
                        "src": {"large": u},
                        "photographer": "Asha",
                        "url": "https://www.pexels.com/photo/1",
                    }
                    for u in urls
                ]
            }
        )

    @patch.dict(os.environ, {"PEXELS_API_KEY": "k", "UNSPLASH_ACCESS_KEY": ""})
    @patch("api.news.requests.get")
    def test_uses_pexels_and_avoids_recent_reuse(self, get):
        make_article(image_url="https://img/1.jpg")
        get.return_value = self._pexels(["https://img/1.jpg", "https://img/2.jpg"])
        image = news.find_image("gold bars", "commodities")
        self.assertEqual(image["image_url"], "https://img/2.jpg")
        self.assertEqual(image["image_credit"], "Photo by Asha on Pexels")
        self.assertEqual(image["image_source"], "pexels")

    @patch.dict(os.environ, {"PEXELS_API_KEY": "", "UNSPLASH_ACCESS_KEY": ""})
    def test_no_keys_gives_no_image(self):
        self.assertEqual(news.find_image("gold", "commodities"), news.NO_IMAGE)

    @patch.dict(os.environ, {"PEXELS_API_KEY": "k", "UNSPLASH_ACCESS_KEY": "u"})
    @patch("api.news.requests.get")
    def test_falls_back_to_unsplash(self, get):
        unsplash = _response(
            payload={
                "results": [
                    {
                        "urls": {"regular": "https://unsplash/1.jpg"},
                        "user": {"name": "Ravi", "links": {"html": "https://unsplash.com/@ravi"}},
                        "links": {"download_location": "https://api.unsplash.com/dl/1"},
                    }
                ]
            }
        )
        get.side_effect = [requests.ConnectionError(), unsplash, _response()]
        image = news.find_image("gold", "commodities")
        self.assertEqual(image["image_source"], "unsplash")
        self.assertIn("utm_source=solidwealth", image["image_credit_url"])
        self.assertEqual(get.call_args.args[0], "https://api.unsplash.com/dl/1")


class EmailPickTests(TestCase):
    def test_pinned_first_then_importance(self):
        low = make_article(title="Low", importance=2)
        high = make_article(title="High", importance=9)
        pinned = make_article(title="Pinned", importance=1, pinned=True)
        make_article(title="Old", importance=10, published_at=timezone.now() - timedelta(days=2))

        picks = news.select_daily_picks(limit=3)
        self.assertEqual(picks, [pinned, high, low])
        self.assertEqual(
            set(NewsArticle.objects.filter(email_pick_date=timezone.localdate())),
            {pinned, high, low},
        )
        self.assertEqual(news.get_daily_picks(limit=3), [pinned, high, low])

    def test_hidden_articles_are_never_picked(self):
        make_article(status=NewsArticle.STATUS_HIDDEN, importance=10)
        self.assertEqual(news.get_daily_picks(), [])


class NewsApiTests(TestCase):
    def setUp(self):
        self.markets = make_article(title="Nifty hits record high", category="markets")
        self.gold = make_article(title="Gold prices climb", category="commodities")
        make_article(title="Hidden one", status=NewsArticle.STATUS_HIDDEN)
        self.old = make_article(
            title="Old but linkable", published_at=timezone.now() - timedelta(days=45)
        )

    def test_list_shows_last_30_days_published_only(self):
        data = self.client.get("/api/news/").json()
        titles = {a["title"] for a in data["results"]}
        self.assertEqual(titles, {"Nifty hits record high", "Gold prices climb"})
        self.assertNotIn("source_url", data["results"][0])
        self.assertTrue(data["results"][0]["ai_generated"])

    def test_filters(self):
        data = self.client.get("/api/news/", {"category": "commodities"}).json()
        self.assertEqual([a["title"] for a in data["results"]], ["Gold prices climb"])
        data = self.client.get("/api/news/", {"search": "nifty"}).json()
        self.assertEqual([a["title"] for a in data["results"]], ["Nifty hits record high"])

    def test_detail_by_slug_works_beyond_list_window(self):
        response = self.client.get(f"/api/news/{self.old.slug}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["title"], "Old but linkable")
        hidden = NewsArticle.objects.get(title="Hidden one")
        self.assertEqual(self.client.get(f"/api/news/{hidden.slug}/").status_code, 404)

    def test_categories_have_counts(self):
        data = self.client.get("/api/news/categories/").json()
        counts = {c["value"]: c["count"] for c in data}
        self.assertEqual(counts["markets"], 1)
        self.assertEqual(counts["commodities"], 1)
        self.assertEqual(len(data), 5)


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="noreply@test.local",
)
@patch("api.services._fetch_amfi_nav_snapshot", return_value=[])
class NewsEmailTests(TestCase):
    def setUp(self):
        EmailSubscriber.objects.create(name="Jane", email="jane@example.com")
        self.article = make_article(
            title="RBI keeps repo rate unchanged", image_url="https://img/rbi.jpg"
        )

    @patch.dict(os.environ, {"NEWS_PAGE_BASE_URL": "https://solidwealthindia.com/news/"})
    def test_daily_email_links_top_news_to_website(self, _nav):
        call_command("send_daily_subscription_emails")
        message = mail.outbox[0]
        url = f"https://solidwealthindia.com/news/{self.article.slug}"
        html_content = message.alternatives[0][0]
        self.assertIn("Today&#x27;s Top News", html_content)
        self.assertIn(f"href='{url}'", html_content)
        self.assertIn("https://img/rbi.jpg", html_content)
        self.assertNotIn("example.com/source", html_content)
        self.assertIn(f"- RBI keeps repo rate unchanged: {url}", message.body)

    @patch.dict(os.environ, {"NEWS_PAGE_BASE_URL": ""})
    def test_news_section_hidden_without_page_url(self, _nav):
        call_command("send_daily_subscription_emails")
        self.assertNotIn("Top News", mail.outbox[0].alternatives[0][0])
        self.assertNotIn("RBI keeps repo rate", mail.outbox[0].body)
