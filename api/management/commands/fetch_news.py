from django.core.management.base import BaseCommand

from api.news import run_news_cycle


class Command(BaseCommand):
    help = "Fetch finance headlines from RSS and publish LLM-written news briefs."

    def add_arguments(self, parser):
        parser.add_argument(
            "--max-articles",
            type=int,
            default=15,
            dest="max_articles",
            help="Most briefs to write in this run (default 15).",
        )
        parser.add_argument(
            "--select-picks",
            action="store_true",
            dest="select_picks",
            help="Also choose today's top stories for the daily email.",
        )

    def handle(self, *args, **options):
        summary = run_news_cycle(
            max_articles=options["max_articles"],
            select_picks=options["select_picks"],
        )
        self.stdout.write(f"News run: {summary}")
