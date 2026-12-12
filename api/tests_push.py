from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.management import CommandError, call_command
from django.test import RequestFactory, TestCase

from . import push
from .admin import NewsArticleAdmin
from .models import NewsArticle

IST = ZoneInfo("Asia/Kolkata")
# 09:00 IST: outside quiet hours.
MORNING = datetime(2026, 12, 12, 9, 0, tzinfo=IST)
CONFIGURED = {"FIREBASE_CREDENTIALS_JSON": '{"project_id": "demo"}'}


def make_article(slug, importance=8, minutes_ago=0, now=MORNING, **kwargs):
    data = {
        "title": f"Story {slug}",
        "slug": slug,
        "summary": "Prices fell across five cities. " * 10,
        "category": "markets",
        "importance": importance,
        "source_name": "Wire",
        "source_published_at": now,
        "published_at": now - timedelta(minutes=minutes_ago),
    }
    data.update(kwargs)
    return NewsArticle.objects.create(**data)


def fcm_ok(name="projects/demo/messages/1"):
    return Mock(status_code=200, json=Mock(return_value={"name": name}))


@patch.object(push, "_access_token", return_value=("token", "demo"))
class SendTests(TestCase):
    @patch.object(push.requests, "post", return_value=fcm_ok())
    def test_topic_message_shape(self, post, _token):
        name = push.send_to_topic(
            "news", "Title", "Body", {"type": "news", "slug": "a", "n": 3}
        )
        self.assertEqual(name, "projects/demo/messages/1")
        url = post.call_args.args[0]
        self.assertEqual(
            url, "https://fcm.googleapis.com/v1/projects/demo/messages:send"
        )
        self.assertEqual(
            post.call_args.kwargs["headers"], {"Authorization": "Bearer token"}
        )
        message = post.call_args.kwargs["json"]["message"]
        self.assertEqual(message["topic"], "news")
        self.assertEqual(message["notification"], {"title": "Title", "body": "Body"})
        # FCM only accepts string data values.
        self.assertEqual(message["data"], {"type": "news", "slug": "a", "n": "3"})

    @patch.object(
        push.requests, "post", return_value=Mock(status_code=403, text="denied")
    )
    def test_refusal_raises(self, _post, _token):
        with self.assertRaisesMessage(push.PushError, "403"):
            push.send_to_topic("all", "T", "B")

    @patch.object(push.requests, "post", return_value=fcm_ok())
    def test_push_article_marks_it_and_shortens_the_summary(self, post, _token):
        article = make_article("gold")
        push.push_article(article, now=MORNING)
        article.refresh_from_db()
        self.assertEqual(article.pushed_at, MORNING)
        message = post.call_args.kwargs["json"]["message"]
        self.assertEqual(message["data"], {"type": "news", "slug": "gold"})
        body = message["notification"]["body"]
        self.assertLessEqual(len(body), push.BODY_MAX_CHARS)
        self.assertTrue(body.endswith("…"))


@patch.dict("os.environ", CONFIGURED)
@patch.object(push, "_access_token", return_value=("token", "demo"))
@patch.object(push.requests, "post", return_value=fcm_ok())
class TopStoryTests(TestCase):
    def test_sends_only_the_best_new_story_of_the_run(self, post, _token):
        run_start = MORNING
        make_article("old-big", importance=10, minutes_ago=600)  # an earlier run
        make_article("small", importance=6)
        make_article("good", importance=8)
        make_article("best", importance=9)
        make_article("hidden", importance=10, status=NewsArticle.STATUS_HIDDEN)

        self.assertEqual(push.push_top_story(since=run_start, now=MORNING), "sent best")
        self.assertEqual(post.call_count, 1)
        self.assertIsNotNone(NewsArticle.objects.get(slug="best").pushed_at)

        # The next best of the same run goes out on a later call, never twice.
        self.assertEqual(push.push_top_story(since=run_start, now=MORNING), "sent good")
        self.assertEqual(
            push.push_top_story(since=run_start, now=MORNING),
            "nothing important enough",
        )

    def test_pinned_stories_qualify_below_the_bar(self, post, _token):
        make_article("pinned", importance=3, pinned=True)
        self.assertEqual(push.push_top_story(since=MORNING, now=MORNING), "sent pinned")

    def test_quiet_hours_send_nothing(self, post, _token):
        make_article("late", importance=10)
        for hour, minute in [(22, 0), (23, 30), (5, 59)]:
            night = MORNING.replace(hour=hour, minute=minute)
            self.assertEqual(
                push.push_top_story(since=MORNING, now=night), "quiet hours"
            )
        # The 06:15 news run is outside them.
        self.assertFalse(push.in_quiet_hours(MORNING.replace(hour=6, minute=15)))
        post.assert_not_called()

    def test_a_failed_push_never_raises(self, post, _token):
        post.return_value = Mock(status_code=500, text="boom")
        make_article("big", importance=9)
        status = push.push_top_story(since=MORNING, now=MORNING)
        self.assertTrue(status.startswith("failed"))
        self.assertIsNone(NewsArticle.objects.get(slug="big").pushed_at)


class NotConfiguredTests(TestCase):
    @patch.dict(
        "os.environ", {"FIREBASE_CREDENTIALS_JSON": "", "FIREBASE_CREDENTIALS_FILE": ""}
    )
    @patch.object(push.requests, "post")
    def test_without_credentials_nothing_is_sent(self, post):
        make_article("big", importance=10)
        self.assertEqual(
            push.push_top_story(since=MORNING, now=MORNING), "not configured"
        )
        post.assert_not_called()


@patch.object(push, "_access_token", return_value=("token", "demo"))
@patch.object(push.requests, "post", return_value=fcm_ok())
class CommandTests(TestCase):
    def test_send_push_to_a_story(self, post, _token):
        call_command(
            "send_push",
            title="Gold slips",
            body="Read why",
            type="news",
            slug="gold",
            topic="news",
            stdout=Mock(),
        )
        message = post.call_args.kwargs["json"]["message"]
        self.assertEqual(message["topic"], "news")
        self.assertEqual(message["data"], {"type": "news", "slug": "gold"})

    def test_plain_note_to_everyone(self, post, _token):
        call_command("send_push", title="Markets shut today", stdout=Mock())
        message = post.call_args.kwargs["json"]["message"]
        self.assertEqual(message["topic"], "all")
        self.assertEqual(message["data"], {})

    def test_story_type_needs_a_slug(self, post, _token):
        with self.assertRaisesMessage(CommandError, "--slug"):
            call_command("send_push", title="T", type="news")
        post.assert_not_called()


@patch.dict("os.environ", CONFIGURED)
@patch.object(push, "_access_token", return_value=("token", "demo"))
@patch.object(push.requests, "post", return_value=fcm_ok())
class AdminActionTests(TestCase):
    def setUp(self):
        self.admin = NewsArticleAdmin(NewsArticle, AdminSite())
        self.user = User.objects.create_superuser("admin", "admin@example.com", "pw")

    def _request(self):
        request = RequestFactory().post("/")
        request.user = self.user
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def _messages(self, request):
        return [str(m) for m in request._messages]

    def test_pushes_exactly_one_published_story(self, post, _token):
        make_article("a")
        make_article("b")
        request = self._request()
        self.admin.send_push(request, NewsArticle.objects.all())
        post.assert_not_called()
        self.assertIn("exactly one", self._messages(request)[0])

        request = self._request()
        self.admin.send_push(request, NewsArticle.objects.filter(slug="a"))
        self.assertEqual(post.call_count, 1)
        self.assertIsNotNone(NewsArticle.objects.get(slug="a").pushed_at)
        self.assertIn("Pushed", self._messages(request)[0])

    def test_hidden_stories_are_refused(self, post, _token):
        make_article("h", status=NewsArticle.STATUS_HIDDEN)
        request = self._request()
        self.admin.send_push(request, NewsArticle.objects.all())
        post.assert_not_called()
        self.assertIn("published", self._messages(request)[0])
