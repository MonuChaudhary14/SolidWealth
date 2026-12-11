import json
import os
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import (
    BlogPost,
    BlogRotationState,
    EmailSubscriber,
    MarketSnapshot,
    MutualFundPerformance,
)
from .views import summarize_company_nav_entries

# Blank LLM keys so chatbot tests never call real providers.
NO_LLM_KEYS = {"GROQ_API_KEY": "", "GEMINI_API_KEY": "", "OPENAI_API_KEY": ""}


class CompanyNavSummaryTests(TestCase):
    def test_groups_regular_schemes_by_company(self):
        entries = [
            {
                "company_name": "Axis Mutual Fund",
                "scheme_code": "117446",
                "isin_div_payout_growth": "INF846K01CB0",
                "isin_div_reinvestment": "-",
                "scheme_name": "Axis Banking & PSU Debt Fund - Regular Plan - Growth option",
                "nav": "2743.7826",
                "nav_date": date(2026, 5, 8),
                "raw_line": "regular row 1",
            },
            {
                "company_name": "Axis Mutual Fund",
                "scheme_code": "120439",
                "isin_div_payout_growth": "INF846K01CT2",
                "isin_div_reinvestment": "-",
                "scheme_name": "Axis Banking & PSU Debt Fund - Regular Plan - Monthly IDCW",
                "nav": "1033.9706",
                "nav_date": date(2026, 5, 8),
                "raw_line": "regular row 2",
            },
            {
                "company_name": "Axis Mutual Fund",
                "scheme_code": "120438",
                "isin_div_payout_growth": "INF846K01CR6",
                "isin_div_reinvestment": "-",
                "scheme_name": "Axis Banking & PSU Debt Fund - Direct Plan - Growth Option",
                "nav": "2836.1289",
                "nav_date": date(2026, 5, 8),
                "raw_line": "direct row",
            },
        ]

        summary = summarize_company_nav_entries(entries)

        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["company_name"], "Axis Mutual Fund")
        self.assertEqual(
            [item["scheme_code"] for item in summary[0]["nav"]], ["117446", "120439"]
        )
        self.assertEqual(
            summary[0]["nav"][0]["scheme_name"],
            "Axis Banking & PSU Debt Fund - Regular Plan - Growth option",
        )
        self.assertEqual(summary[0]["nav"][0]["net_asset_value"], "2743.7826")


class SubscriberApiTests(TestCase):
    def test_creates_or_updates_subscriber(self):
        response = self.client.post(
            "/api/subscribers/",
            data=json.dumps(
                {
                    "name": "  Jane Doe  ",
                    "email": "Jane.Doe@example.com",
                    "mobile_number": "+91 9876543210",
                    "source": "Meta Ads",
                    "interests": ["Meta Ads"],
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201)
        subscriber = EmailSubscriber.objects.get(email="jane.doe@example.com")
        self.assertEqual(subscriber.name, "Jane Doe")
        self.assertEqual(subscriber.mobile_number, "+91 9876543210")
        self.assertEqual(subscriber.source, "Meta Ads")
        self.assertEqual(subscriber.interests, ["Meta Ads"])

        response = self.client.post(
            "/api/subscribers/",
            data=json.dumps(
                {
                    "name": "Jane Updated",
                    "email": "jane.doe@example.com",
                    "mobile_number": "+90 123456789",
                    "source": "Website",
                    "interests": ["Website", "Mutual Funds"],
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(EmailSubscriber.objects.count(), 1)
        subscriber.refresh_from_db()
        self.assertEqual(subscriber.name, "Jane Updated")
        self.assertEqual(subscriber.mobile_number, "+90 123456789")
        self.assertEqual(subscriber.source, "Website")
        self.assertEqual(subscriber.interests, ["Website", "Mutual Funds"])


class BlogApiTests(TestCase):
    def test_returns_four_featured_blogs(self):
        for index in range(1, 9):
            BlogPost.objects.create(
                heading=f"Blog {index}",
                small_content=f"Short content {index}",
                full_content=f"Full content {index}",
                blog_type="SIP",
            )

        response = self.client.get("/api/blogs/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 4)

    def test_rotates_featured_blogs_after_seven_days(self):
        for index in range(1, 9):
            BlogPost.objects.create(
                heading=f"Blog {index}",
                small_content=f"Short content {index}",
                full_content=f"Full content {index}",
                blog_type="MUTUAL FUNDS",
            )

        first_response = self.client.get("/api/blogs/")
        first_ids = [item["id"] for item in first_response.json()]

        state = BlogRotationState.objects.get(singleton_key="featured")
        state.cycle_started_at = timezone.now() - timedelta(days=8)
        state.save(update_fields=["cycle_started_at", "updated_at"])

        second_response = self.client.get("/api/blogs/")
        second_ids = [item["id"] for item in second_response.json()]

        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(len(first_ids), 4)
        self.assertEqual(len(second_ids), 4)
        self.assertEqual(set(first_ids).intersection(second_ids), set())


class DailyEmailCommandTests(TestCase):
    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="noreply@test.local",
    )
    @patch("api.services.requests.get")
    def test_sends_email_to_active_subscribers(self, mock_get):
        amfi_text = (
            "Axis Mutual Fund\n"
            "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date\n"
            "117446;INF846K01CB0;-;Axis Banking & PSU Debt Fund - Regular Plan - Growth option;2743.7826;08-May-2026\n"
            "SBI Mutual Fund\n"
            "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date\n"
            "102885;INF200K01239;-;SBI Bluechip Fund - Regular Plan - Growth;101.1234;08-May-2026\n"
        )
        mock_get.return_value.status_code = 200
        mock_get.return_value.text = amfi_text
        mock_get.return_value.raise_for_status.return_value = None

        EmailSubscriber.objects.create(name="John", email="john@example.com")

        call_command("send_daily_subscription_emails")

        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(
            mail.outbox[0].subject.startswith("Solid Wealth Daily Report – ")
        )
        self.assertIn("John", mail.outbox[0].body)
        self.assertIn("report dated", mail.outbox[0].body)
        self.assertIn("NAV Snapshot", mail.outbox[0].body)
        self.assertIn("Axis Mutual Fund", mail.outbox[0].body)
        self.assertIn("SBI Mutual Fund", mail.outbox[0].body)
        self.assertIn(
            "Visit SolidWealth: https://solidwealthindia.com/", mail.outbox[0].body
        )
        self.assertTrue(mail.outbox[0].alternatives)
        html_content = mail.outbox[0].alternatives[0][0]
        self.assertIn("Solid Wealth Daily Report", html_content)
        self.assertIn("NAV Snapshot", html_content)
        self.assertIn("Top 10 different companies", html_content)
        self.assertIn("href='https://solidwealthindia.com/'", html_content)
        self.assertIn("width='600'", html_content)
        self.assertIn("subject to market risks", html_content)
        self.assertIn(">Visit SolidWealth &rarr;<", html_content)
        self.assertNotIn("linear-gradient", html_content)
        self.assertNotIn("Date</th>", html_content)
        self.assertIn("Company | Scheme | NAV", mail.outbox[0].body)

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="noreply@test.local",
    )
    @patch("api.services._fetch_amfi_nav_snapshot", return_value=[])
    def test_daily_email_shows_market_tiles_with_day_change(self, _mock_nav):
        MarketSnapshot.objects.create(
            snapshot_date=timezone.localdate(),
            nifty_50_value=Decimal("25250.00"),
            sensex_value=Decimal("82000.00"),
            previous_close={
                "nifty_50_value": "25000.000000",
                "sensex_value": "82820.000000",
            },
        )
        EmailSubscriber.objects.create(name="John", email="john@example.com")

        call_command("send_daily_subscription_emails")

        self.assertEqual(len(mail.outbox), 1)
        html_content = mail.outbox[0].alternatives[0][0]
        self.assertIn("Market Snapshot", html_content)
        self.assertIn("25,250.00", html_content)
        self.assertIn("1.00%", html_content)  # Nifty up 1%
        self.assertIn("&#9660; -0.99%", html_content)  # Sensex down
        self.assertIn("Nifty 50: 25,250.00 (+1.00%)", mail.outbox[0].body)


class ChatbotApiTests(TestCase):
    def test_sip_chatbot_returns_projected_values(self):
        response = self.client.post(
            "/api/chatbot/",
            data=json.dumps(
                {
                    "message": "If my SIP monthly investment is 5000, expected return is 12% and time period is 10 years, what is total value?",
                }
            ),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["intent"], "sip")
        self.assertIn("total_value", payload["metrics"])
        self.assertEqual(payload["provider_used"], "rule-engine")
        self.assertEqual(
            payload["disclaimer"], "The data is AI generated, check it before using it"
        )
        self.assertEqual(payload["follow_up_question"], "")
        self.assertIn("### Key points", payload["answer"])
        self.assertIn("| Metric | Value |", payload["answer"])

    @patch.dict(os.environ, NO_LLM_KEYS)
    def test_emi_missing_inputs_asks_for_values(self):
        response = self.client.post(
            "/api/chatbot/",
            data=json.dumps({"message": "Calculate EMI for me"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["intent"], "emi")
        self.assertEqual(payload["provider_used"], "none")
        self.assertIn("Please share exact values", payload["answer"])

    @patch.dict(os.environ, NO_LLM_KEYS)
    def test_xirr_missing_inputs_asks_for_values(self):
        response = self.client.post(
            "/api/chatbot/",
            data=json.dumps({"message": "Can you calculate XIRR for my portfolio?"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["intent"], "xirr")
        self.assertEqual(payload["provider_used"], "none")
        self.assertIn("Please share exact values", payload["answer"])

    def test_chatbot_preserves_session_id(self):
        response1 = self.client.post(
            "/api/chatbot/",
            data=json.dumps({"message": "What is SIP?"}),
            content_type="application/json",
        )
        self.assertEqual(response1.status_code, 200)
        session_id = response1.json()["session_id"]

        response2 = self.client.post(
            "/api/chatbot/",
            data=json.dumps(
                {
                    "message": "Now calculate for 3000 monthly at 10% for 5 years",
                    "session_id": session_id,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response2.status_code, 200)
        self.assertEqual(response2.json()["session_id"], session_id)


class MarketSnapshotTests(TestCase):
    @patch("api.services.fetch_market_snapshot_values")
    def test_update_market_snapshot_command_saves_values(self, mock_fetch_values):
        mock_fetch_values.return_value = {
            "gold_price": 3000.12,
            "silver_price": 35.45,
            "crude_oil_price": 72.89,
            "bitcoin_price": 65000.55,
            "nifty_50_value": 22500.75,
            "sensex_value": 74000.25,
            "usd_inr_rate": 83.12,
        }

        call_command("update_market_snapshot")

        snapshot = MarketSnapshot.objects.get(snapshot_date=timezone.localdate())
        self.assertEqual(snapshot.gold_price, Decimal("3000.12"))
        self.assertEqual(snapshot.silver_price, Decimal("35.45"))
        self.assertEqual(snapshot.usd_inr_rate, Decimal("83.12"))

    @patch("api.services.fetch_market_snapshot_values")
    def test_update_market_snapshot_keeps_history_and_prunes_old_snapshots(
        self, mock_fetch_values
    ):
        from .services import MARKET_SNAPSHOT_RETENTION_DAYS

        today = timezone.localdate()
        MarketSnapshot.objects.create(
            snapshot_date=today - timedelta(days=MARKET_SNAPSHOT_RETENTION_DAYS + 1),
            nifty_50_value=20000.00,
        )
        MarketSnapshot.objects.create(
            snapshot_date=today - timedelta(days=30),
            nifty_50_value=21000.00,
        )
        MarketSnapshot.objects.create(
            snapshot_date=timezone.localdate() - timedelta(days=1),
            gold_price=2800.00,
            silver_price=30.00,
            crude_oil_price=70.00,
            bitcoin_price=60000.00,
            nifty_50_value=22000.00,
            sensex_value=73000.00,
            usd_inr_rate=82.00,
        )
        mock_fetch_values.return_value = {
            "gold_price": 3000.12,
            "silver_price": 35.45,
            "crude_oil_price": 72.89,
            "bitcoin_price": 65000.55,
            "nifty_50_value": 22500.75,
            "sensex_value": 74000.25,
            "usd_inr_rate": 83.12,
        }

        call_command("update_market_snapshot")

        kept = set(MarketSnapshot.objects.values_list("snapshot_date", flat=True))
        self.assertEqual(
            kept,
            {today, today - timedelta(days=1), today - timedelta(days=30)},
        )

    @patch("api.services.fetch_market_snapshot_values")
    def test_update_market_snapshot_stores_previous_close(self, mock_fetch_values):
        MarketSnapshot.objects.create(
            snapshot_date=timezone.localdate() - timedelta(days=1),
            nifty_50_value=22000.00,
            sensex_value=73000.00,
        )
        mock_fetch_values.return_value = {
            "nifty_50_value": 22500.75,
            "sensex_value": 74000.25,
            "previous_close": {"nifty_50_value": Decimal("22400.50")},
        }

        call_command("update_market_snapshot")

        snapshot = MarketSnapshot.objects.get(snapshot_date=timezone.localdate())
        # From price history when available, else the replaced day's snapshot.
        self.assertEqual(
            Decimal(snapshot.previous_close["nifty_50_value"]), Decimal("22400.50")
        )
        self.assertEqual(
            Decimal(snapshot.previous_close["sensex_value"]), Decimal("73000.00")
        )

    @patch("api.services.fetch_market_snapshot_values")
    def test_market_snapshot_api_returns_latest_snapshot(self, mock_fetch_values):
        mock_fetch_values.return_value = {
            "gold_price": 3100.00,
            "silver_price": 36.00,
            "crude_oil_price": 73.10,
            "bitcoin_price": 66000.00,
            "nifty_50_value": 22600.00,
            "sensex_value": 74100.00,
            "usd_inr_rate": 83.50,
        }

        MarketSnapshot.objects.create(
            snapshot_date=timezone.localdate(),
            gold_price=2999.99,
            silver_price=34.99,
            crude_oil_price=72.00,
            bitcoin_price=64000.00,
            nifty_50_value=22400.00,
            sensex_value=73900.00,
            usd_inr_rate=83.00,
        )

        response = self.client.get("/api/market-snapshot/")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["gold_price"], "2999.990000")
        self.assertEqual(payload["usd_inr_rate"], "83.000000")

    def test_market_snapshot_api_returns_404_when_snapshot_missing(self):
        response = self.client.get("/api/market-snapshot/")

        self.assertEqual(response.status_code, 404)
        payload = response.json()
        self.assertEqual(payload["error"], "snapshot not available")


class MutualFundPerformanceCategoriesApiTests(TestCase):
    def test_returns_distinct_categories(self):
        MutualFundPerformance.objects.create(
            category="Childrens Fund", scheme_name="Fund A"
        )
        MutualFundPerformance.objects.create(
            category="Childrens Fund", scheme_name="Fund B"
        )
        MutualFundPerformance.objects.create(
            category="Large Cap Fund", scheme_name="Fund C"
        )

        response = self.client.get("/api/mutual-fund-performance/categories/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            [
                {"category": "Childrens Fund", "periods": []},
                {"category": "Large Cap Fund", "periods": []},
            ],
        )


class MutualFundPerformanceListApiTests(TestCase):
    def test_performance_api_does_not_include_ber_percent(self):
        MutualFundPerformance.objects.create(
            category="Equity: ELSS",
            scheme_name="Test ELSS Fund",
            ber_percent=1.25,
            ter_percent=1.75,
        )

        response = self.client.get("/api/mutual-fund-performance/")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data), 1)
        self.assertNotIn("ber_percent", data[0])
        self.assertEqual(data[0]["ter_percent"], "1.7500")


class MutualFundPerformancePaginationTests(TestCase):
    def setUp(self):
        for i in range(25):
            MutualFundPerformance.objects.create(
                category="Equity: ELSS" if i % 2 else "Debt: Liquid",
                scheme_name=f"Fund {i:02d}",
                return_1yr=None if i == 0 else i,
                fund_manager="Asha Rao" if i == 7 else "Someone Else",
            )

    def test_without_page_params_returns_plain_list(self):
        data = self.client.get("/api/mutual-fund-performance/").json()
        self.assertIsInstance(data, list)
        self.assertEqual(len(data), 25)

    def test_paginates_when_page_requested(self):
        data = self.client.get("/api/mutual-fund-performance/?page=1").json()
        self.assertEqual(data["count"], 25)
        self.assertEqual(len(data["results"]), 20)
        self.assertIsNotNone(data["next"])
        self.assertIsNone(data["previous"])

        page2 = self.client.get("/api/mutual-fund-performance/?page=2").json()
        self.assertEqual(len(page2["results"]), 5)
        self.assertIsNone(page2["next"])
        names = [f["scheme_name"] for f in data["results"] + page2["results"]]
        self.assertEqual(len(set(names)), 25)

    def test_page_size_is_capped(self):
        data = self.client.get(
            "/api/mutual-fund-performance/?page=1&page_size=5"
        ).json()
        self.assertEqual(len(data["results"]), 5)
        data = self.client.get(
            "/api/mutual-fund-performance/?page_size=1000"
        ).json()
        self.assertEqual(len(data["results"]), 25)

    def test_ordering_descending_puts_missing_values_last(self):
        data = self.client.get(
            "/api/mutual-fund-performance/?ordering=-return_1yr&page_size=100"
        ).json()["results"]
        self.assertEqual(data[0]["scheme_name"], "Fund 24")
        self.assertEqual(data[-1]["scheme_name"], "Fund 00")

    def test_unknown_ordering_falls_back_to_name(self):
        data = self.client.get(
            "/api/mutual-fund-performance/?ordering=-ber_percent"
        ).json()
        self.assertEqual(data[0]["scheme_name"], "Fund 00")

    def test_search_and_category_filters_combine(self):
        data = self.client.get(
            "/api/mutual-fund-performance/?search=asha&page=1"
        ).json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["scheme_name"], "Fund 07")

        data = self.client.get(
            "/api/mutual-fund-performance/?category=Equity: ELSS&search=fund 1"
        ).json()
        self.assertEqual(
            {f["scheme_name"] for f in data},
            {"Fund 11", "Fund 13", "Fund 15", "Fund 17", "Fund 19"},
        )


class MarketSummaryApiTests(TestCase):
    def setUp(self):
        MarketSnapshot.objects.create(
            snapshot_date=date(2026, 9, 26),
            gold_price=138.405746,
            silver_price=2.061024,
            crude_oil_price=92.57,
            bitcoin_price=84172.42,
            nifty_50_value=25810.85,
            sensex_value=84544.31,
            usd_inr_rate=83.95,
        )

    def test_market_summary_returns_all_four_groups_in_inr(self):
        response = self.client.get("/api/market-summary/")
        self.assertEqual(response.status_code, 200)
        data = response.json()

        self.assertEqual(data["currency"], "INR")
        self.assertIn("indices", data)
        self.assertIn("metals", data)
        self.assertIn("macro", data)
        self.assertIn("crypto", data)

        # 1. Indices
        self.assertEqual(data["indices"]["nifty_50"]["symbol"], "^NSEI")
        self.assertAlmostEqual(float(data["indices"]["nifty_50"]["value"]), 25810.85, places=2)
        self.assertEqual(data["indices"]["sensex"]["symbol"], "^BSESN")
        self.assertAlmostEqual(float(data["indices"]["sensex"]["value"]), 84544.31, places=2)

        # 2. Metals in INR
        self.assertEqual(data["metals"]["gold"]["currency"], "INR")
        self.assertAlmostEqual(float(data["metals"]["gold"]["price_per_10g_inr"]), 116191.62, places=1)
        self.assertEqual(data["metals"]["silver"]["currency"], "INR")
        self.assertAlmostEqual(float(data["metals"]["silver"]["price_per_kg_inr"]), 173022.96, places=1)

        # 3. Macro in INR
        self.assertEqual(data["macro"]["crude_oil"]["currency"], "INR")
        self.assertAlmostEqual(float(data["macro"]["crude_oil"]["value_inr"]), 7771.25, places=1)
        self.assertAlmostEqual(float(data["macro"]["usd_inr"]["value_inr"]), 83.95, places=2)

        # 4. Crypto in INR
        self.assertEqual(data["crypto"]["bitcoin"]["currency"], "INR")
        self.assertAlmostEqual(float(data["crypto"]["bitcoin"]["price_in_inr"]), 7066274.66, places=1)

    def test_market_summary_change_pct_is_null_without_previous_close(self):
        data = self.client.get("/api/market-summary/").json()
        self.assertIsNone(data["indices"]["nifty_50"]["change_pct"])
        self.assertIsNone(data["crypto"]["bitcoin"]["change_pct"])

    def test_market_summary_reports_day_change_pct(self):
        snapshot = MarketSnapshot.objects.get()
        snapshot.previous_close = {
            "nifty_50_value": "25000.00",
            "gold_price": "138.405746",
            "usd_inr_rate": "80.00",
        }
        snapshot.save()

        data = self.client.get("/api/market-summary/").json()
        # (25810.85 - 25000) / 25000
        self.assertEqual(data["indices"]["nifty_50"]["change_pct"], 3.24)
        self.assertIsNone(data["indices"]["sensex"]["change_pct"])
        # USD gold flat, rupee moved 80 -> 83.95: INR gold price is up 4.94%.
        self.assertEqual(data["metals"]["gold"]["change_pct"], 4.94)
        self.assertEqual(data["macro"]["usd_inr"]["change_pct"], 4.94)

    def test_market_summary_category_filter(self):
        response = self.client.get("/api/market-summary/?category=metals")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("gold", data["data"])
        self.assertIn("silver", data["data"])
        self.assertNotIn("indices", data)

    def test_market_summary_symbol_filter(self):
        response = self.client.get("/api/market-summary/?symbol=nifty")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["asset"]["name"], "NIFTY 50")
        self.assertEqual(data["asset"]["symbol"], "^NSEI")


class WeeklyAndMonthlyEmailTests(TestCase):
    def setUp(self):
        today = timezone.localdate()
        MarketSnapshot.objects.create(
            snapshot_date=today - timedelta(days=30),
            nifty_50_value=Decimal("24000.00"),
            sensex_value=Decimal("80000.00"),
            gold_price=Decimal("2500.00"),
        )
        MarketSnapshot.objects.create(
            snapshot_date=today - timedelta(days=7),
            nifty_50_value=Decimal("25000.00"),
            sensex_value=Decimal("82000.00"),
            gold_price=Decimal("2600.00"),
        )
        MarketSnapshot.objects.create(
            snapshot_date=today,
            nifty_50_value=Decimal("25500.00"),
            sensex_value=Decimal("83640.00"),
            gold_price=Decimal("2652.00"),
        )
        MutualFundPerformance.objects.create(
            category="Equity: Large Cap",
            scheme_name="Alpha Bluechip Fund",
            return_1w=Decimal("2.45"),
            return_1m=Decimal("6.80"),
            return_3m=Decimal("12.10"),
            return_1yr=Decimal("24.50"),
        )
        BlogPost.objects.create(
            heading="SIP Strategy for Volatile Markets",
            small_content="Stay disciplined with monthly SIPs.",
            full_content="Full article body.",
            blog_type="Mutual Funds",
        )

    def test_daily_opt_in_automatically_enables_weekly_and_monthly(self):
        sub = EmailSubscriber.objects.create(
            name="Daily User",
            email="daily@example.com",
            receive_daily=True,
            receive_weekly=False,
            receive_monthly=False,
        )
        self.assertTrue(sub.receive_daily)
        self.assertTrue(sub.receive_weekly)
        self.assertTrue(sub.receive_monthly)

        response = self.client.post(
            "/api/subscribers/",
            data=json.dumps(
                {
                    "name": "Weekly Only",
                    "email": "weekly@example.com",
                    "receive_daily": False,
                    "receive_weekly": True,
                    "receive_monthly": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        weekly_sub = EmailSubscriber.objects.get(email="weekly@example.com")
        self.assertFalse(weekly_sub.receive_daily)
        self.assertTrue(weekly_sub.receive_weekly)
        self.assertFalse(weekly_sub.receive_monthly)

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="Solid Wealth <noreply@solidwealthindia.com>",
    )
    @patch("api.services._fetch_amfi_nav_snapshot")
    def test_weekly_and_monthly_digests_respect_preferences_and_render_content(
        self, mock_nav
    ):
        mock_nav.return_value = [
            {
                "company_name": "HDFC Mutual Fund",
                "scheme_name": "HDFC Top 100 Fund - Regular - Growth",
                "nav": "1120.50",
            }
        ]
        EmailSubscriber.objects.create(
            name="All Cadences",
            email="all@example.com",
            receive_daily=True,
        )
        EmailSubscriber.objects.create(
            name="Weekly Only",
            email="weekly@example.com",
            receive_daily=False,
            receive_weekly=True,
            receive_monthly=False,
        )
        EmailSubscriber.objects.create(
            name="Monthly Only",
            email="monthly@example.com",
            receive_daily=False,
            receive_weekly=False,
            receive_monthly=True,
        )

        mail.outbox.clear()
        call_command("send_weekly_subscription_emails")
        self.assertEqual(len(mail.outbox), 2)
        weekly_recipients = {m.to[0] for m in mail.outbox}
        self.assertEqual(weekly_recipients, {"all@example.com", "weekly@example.com"})
        self.assertIn("Solid Wealth Weekly Digest", mail.outbox[0].subject)
        self.assertIn("Alpha Bluechip Fund", mail.outbox[0].body)
        self.assertIn("SIP Strategy for Volatile Markets", mail.outbox[0].body)
        self.assertIn("HDFC Mutual Fund", mail.outbox[0].body)
        # Nifty 25,500 now vs 25,000 seven days ago.
        self.assertIn("Nifty 50: 25,500.00 (+2.00% vs 25,000.00)", mail.outbox[0].body)

        mail.outbox.clear()
        call_command("send_monthly_subscription_emails")
        self.assertEqual(len(mail.outbox), 2)
        monthly_recipients = {m.to[0] for m in mail.outbox}
        self.assertEqual(
            monthly_recipients, {"all@example.com", "monthly@example.com"}
        )
        self.assertIn("Solid Wealth Monthly Wrap", mail.outbox[0].subject)
        covered_month = (
            timezone.localdate().replace(day=1) - timedelta(days=1)
        ).strftime("%B %Y")
        self.assertTrue(mail.outbox[0].subject.endswith(covered_month))
        self.assertIn("30-Day Comparison", mail.outbox[0].body)
        # Nifty 25,500 now vs 24,000 thirty days ago.
        self.assertIn("Nifty 50: 25,500.00 (+6.25% vs 24,000.00)", mail.outbox[0].body)
        self.assertIn("Alpha Bluechip Fund", mail.outbox[0].body)


class MarketComparisonHistoryTests(TestCase):
    def test_change_is_blank_until_a_full_period_of_history_exists(self):
        from .services import _get_market_comparison

        today = timezone.localdate()
        MarketSnapshot.objects.create(
            snapshot_date=today - timedelta(days=3),
            nifty_50_value=Decimal("24000.00"),
        )
        MarketSnapshot.objects.create(
            snapshot_date=today, nifty_50_value=Decimal("25000.00")
        )

        row = _get_market_comparison(7, report_date=today)[0]
        self.assertEqual(row["current"], "25,000.00")
        self.assertEqual(row["previous"], "—")
        self.assertEqual(row["change_pct"], "—")
        self.assertIsNone(row["is_positive"])

        MarketSnapshot.objects.create(
            snapshot_date=today - timedelta(days=7),
            nifty_50_value=Decimal("20000.00"),
        )
        row = _get_market_comparison(7, report_date=today)[0]
        self.assertEqual(row["change_pct"], "+25.00%")


class UnsubscribeTests(TestCase):
    def setUp(self):
        from .services import make_unsubscribe_token

        self.subscriber = EmailSubscriber.objects.create(
            name="Jane", email="jane@example.com"
        )
        self.token = make_unsubscribe_token(self.subscriber)

    def test_get_shows_confirmation_without_unsubscribing(self):
        response = self.client.get("/api/unsubscribe/", {"token": self.token})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "jane@example.com")
        self.assertContains(response, "<form method='post'")
        self.subscriber.refresh_from_db()
        self.assertTrue(self.subscriber.is_active)

    def test_post_from_confirmation_form_unsubscribes(self):
        response = self.client.post("/api/unsubscribe/", {"token": self.token})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "unsubscribed")
        self.subscriber.refresh_from_db()
        self.assertFalse(self.subscriber.is_active)

    def test_one_click_post_with_token_in_query_unsubscribes(self):
        response = self.client.post(
            f"/api/unsubscribe/?token={self.token}",
            data="List-Unsubscribe=One-Click",
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(response.status_code, 200)
        self.subscriber.refresh_from_db()
        self.assertFalse(self.subscriber.is_active)

    def test_tampered_or_missing_token_is_rejected(self):
        for params in ({"token": self.token + "x"}, {"token": "abc"}, {}):
            response = self.client.post("/api/unsubscribe/", params)
            self.assertEqual(response.status_code, 400)
        self.subscriber.refresh_from_db()
        self.assertTrue(self.subscriber.is_active)

    def test_resubscribing_reactivates(self):
        self.client.post("/api/unsubscribe/", {"token": self.token})
        response = self.client.post(
            "/api/subscribers/",
            data=json.dumps({"name": "Jane", "email": "jane@example.com"}),
            content_type="application/json",
        )
        self.assertIn(response.status_code, (200, 201))
        self.subscriber.refresh_from_db()
        self.assertTrue(self.subscriber.is_active)

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        DEFAULT_FROM_EMAIL="noreply@test.local",
    )
    @patch("api.services._fetch_amfi_nav_snapshot", return_value=[])
    def test_emails_carry_unsubscribe_link_and_headers(self, _mock_nav):
        call_command("send_daily_subscription_emails")
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        url = f"https://backend.solidwealthindia.com/api/unsubscribe/?token={self.token}"
        self.assertEqual(message.extra_headers["List-Unsubscribe"], f"<{url}>")
        self.assertEqual(
            message.extra_headers["List-Unsubscribe-Post"],
            "List-Unsubscribe=One-Click",
        )
        self.assertIn(f"Unsubscribe: {url}", message.body)
        self.assertIn(f"href='{url}'", message.alternatives[0][0])


class PrometheusUserMetricsTests(TestCase):
    def test_metrics_endpoint_exposes_new_and_active_users(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        User.objects.create_user(username="u1", password="p1", is_active=True)
        User.objects.create_user(username="u2", password="p2", is_active=False)

        response = self.client.get("/metrics")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertIn("solidwealth_new_users_24h 2.0", body)
        self.assertIn("solidwealth_active_users 1.0", body)


