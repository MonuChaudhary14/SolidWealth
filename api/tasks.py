from celery import shared_task

from .services import (
    send_daily_subscription_emails,
    send_monthly_subscription_emails,
    send_weekly_subscription_emails,
    upsert_market_snapshot,
)


@shared_task(bind=True, name="api.send_daily_subscription_emails_task")
def send_daily_subscription_emails_task(self):
    return send_daily_subscription_emails()


@shared_task(bind=True, name="api.send_weekly_subscription_emails_task")
def send_weekly_subscription_emails_task(self):
    return send_weekly_subscription_emails()


@shared_task(bind=True, name="api.send_monthly_subscription_emails_task")
def send_monthly_subscription_emails_task(self):
    return send_monthly_subscription_emails()


@shared_task(bind=True, name="api.update_market_snapshot_task")
def update_market_snapshot_task(self):
    return upsert_market_snapshot()
