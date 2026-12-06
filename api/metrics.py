from datetime import timedelta

from django.apps import apps
from django.contrib.auth import get_user_model
from django.utils import timezone
from prometheus_client import REGISTRY
from prometheus_client.core import GaugeMetricFamily


class UserStatsCollector:
    """Expose simplified new and active user counts to Prometheus."""

    def collect(self):
        new_users = 0
        active_users = 0
        if apps.ready:
            try:
                User = get_user_model()
                cutoff = timezone.now() - timedelta(hours=24)
                new_users = User.objects.filter(date_joined__gte=cutoff).count()
                active_users = User.objects.filter(is_active=True).count()
            except Exception:
                pass

        yield GaugeMetricFamily(
            "solidwealth_new_users_24h",
            "Number of new users registered in the last 24 hours",
            value=new_users,
        )
        yield GaugeMetricFamily(
            "solidwealth_active_users",
            "Number of active registered users",
            value=active_users,
        )


_registered = False


def register_user_metrics():
    global _registered
    if _registered:
        return
    try:
        REGISTRY.register(UserStatsCollector())
        _registered = True
    except ValueError:
        _registered = True
