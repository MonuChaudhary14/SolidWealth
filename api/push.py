"""Push notifications to the SolidWealth app through Firebase Cloud Messaging.

Messages go to FCM topics, which every app install subscribes to ("all" and
"news"), so no device tokens are stored here. Sent with the FCM HTTP v1 API.

Set up with one of these environment variables (from Firebase console →
Project settings → Service accounts → Generate new private key):

- ``FIREBASE_CREDENTIALS_FILE``: path to the service-account JSON file, or
- ``FIREBASE_CREDENTIALS_JSON``: the file's contents.

Without either, nothing is sent and the news run carries on as before.

What the app reads from a message's ``data``: ``type`` is ``news``, ``blog``
or ``nav``, and ``slug`` names the story or article that tapping opens.
"""

import json
import logging
import os
from datetime import time as dtime
from datetime import timedelta

import requests
from django.db.models import Q
from django.utils import timezone

from .models import NewsArticle

logger = logging.getLogger(__name__)

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
SEND_TIMEOUT = 15

NEWS_TOPIC = "news"
ALL_TOPIC = "all"

# Only stories at least this important (the LLM's 1-10 score) are pushed.
MIN_IMPORTANCE = int(os.getenv("PUSH_NEWS_MIN_IMPORTANCE", "7"))
# No news pushes overnight (IST): between these times nothing is sent.
QUIET_START = dtime(22, 0)
QUIET_END = dtime(6, 0)
BODY_MAX_CHARS = 180


class PushError(Exception):
    """FCM refused the message, or push is not set up."""


def _service_account_info():
    raw = os.getenv("FIREBASE_CREDENTIALS_JSON", "").strip()
    if raw:
        return json.loads(raw)
    path = os.getenv("FIREBASE_CREDENTIALS_FILE", "").strip()
    if path:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return None


def is_configured():
    return bool(
        os.getenv("FIREBASE_CREDENTIALS_JSON", "").strip()
        or os.getenv("FIREBASE_CREDENTIALS_FILE", "").strip()
    )


def _access_token():
    """An OAuth token for FCM, and the Firebase project id."""
    # Imported here so the rest of the app runs without google-auth.
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    info = _service_account_info()
    if not info:
        raise PushError("push is not configured")
    creds = service_account.Credentials.from_service_account_info(
        info, scopes=[FCM_SCOPE]
    )
    creds.refresh(Request())
    return creds.token, info["project_id"]


def send_to_topic(topic, title, body, data=None):
    """Sends one notification to every install subscribed to ``topic``.

    Returns FCM's message name. Raises PushError if FCM refuses it.
    """
    token, project = _access_token()
    message = {
        "topic": topic,
        "notification": {"title": title, "body": body},
        # FCM requires every data value to be a string.
        "data": {k: str(v) for k, v in (data or {}).items()},
        "android": {"priority": "high"},
    }
    try:
        res = requests.post(
            FCM_SEND_URL.format(project=project),
            headers={"Authorization": f"Bearer {token}"},
            json={"message": message},
            timeout=SEND_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise PushError(f"FCM request failed: {exc}") from exc
    if res.status_code != 200:
        raise PushError(f"FCM answered {res.status_code}: {res.text[:300]}")
    return res.json().get("name", "")


def _shorten(text, limit=BODY_MAX_CHARS):
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(",.;:") + "…"


def push_article(article, topic=NEWS_TOPIC, now=None):
    """Pushes one story and records when. Raises PushError on failure."""
    name = send_to_topic(
        topic,
        title=article.title,
        body=_shorten(article.summary),
        data={"type": "news", "slug": article.slug},
    )
    article.pushed_at = now or timezone.now()
    article.save(update_fields=["pushed_at"])
    logger.info("Pushed news %s as %s", article.slug, name)
    return name


def in_quiet_hours(now=None):
    local = timezone.localtime(now or timezone.now()).time()
    return local >= QUIET_START or local < QUIET_END


def pick_story_to_push(since, now=None):
    """The best story published since ``since`` that is worth a push, or None.

    Never one already pushed, and never one below MIN_IMPORTANCE unless
    it is pinned.
    """
    from .news import _score  # news imports this module; avoid a cycle.

    now = now or timezone.now()
    # Pinned stories qualify whatever their importance.
    candidates = list(
        NewsArticle.objects.filter(
            Q(importance__gte=MIN_IMPORTANCE) | Q(pinned=True),
            status=NewsArticle.STATUS_PUBLISHED,
            published_at__gte=since,
            pushed_at__isnull=True,
        )
    )
    if not candidates:
        return None
    return max(candidates, key=lambda a: _score(a, now))


def push_top_story(since, now=None):
    """After a news run: pushes its single best new story, if any.

    Returns a short status for the run's log. Never raises.
    """
    now = now or timezone.now()
    if not is_configured():
        return "not configured"
    if in_quiet_hours(now):
        return "quiet hours"
    article = pick_story_to_push(since - timedelta(seconds=1), now=now)
    if article is None:
        return "nothing important enough"
    try:
        push_article(article, now=now)
    except Exception as exc:  # noqa: BLE001 - a push must never break the run
        logger.warning("News push failed for %s: %s", article.slug, exc)
        return f"failed ({exc})"[:200]
    return f"sent {article.slug}"
