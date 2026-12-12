from django.core.management.base import BaseCommand, CommandError

from api import push


class Command(BaseCommand):
    help = (
        "Send a push notification to every app install on a topic, e.g. "
        'send_push --title "Markets shut today" --body "Holiday trading." '
        "or, to open a story when tapped: --type news --slug <story-slug>."
    )

    def add_arguments(self, parser):
        parser.add_argument("--title", required=True)
        parser.add_argument("--body", default="")
        parser.add_argument(
            "--topic",
            default=push.ALL_TOPIC,
            choices=[push.ALL_TOPIC, push.NEWS_TOPIC],
            help="Who gets it (default: all).",
        )
        parser.add_argument(
            "--type",
            choices=["news", "blog", "nav"],
            help="What tapping opens: a story, an article or the NAV list.",
        )
        parser.add_argument("--slug", help="The story or article for --type news/blog.")

    def handle(self, *args, **options):
        kind, slug = options["type"], options["slug"]
        if kind in ("news", "blog") and not slug:
            raise CommandError(f"--type {kind} needs --slug.")
        data = {"type": kind, "slug": slug} if kind else {}
        data = {k: v for k, v in data.items() if v}
        try:
            name = push.send_to_topic(
                options["topic"], options["title"], options["body"], data
            )
        except push.PushError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f"Sent: {name}"))
