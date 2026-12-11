from django.urls import path

from . import views

urlpatterns = [
    path("health/", views.health_check),
    path("chatbot/", views.ChatbotAPIView.as_view()),
    path("subscribers/", views.EmailSubscriberCreateAPIView.as_view()),
    path("unsubscribe/", views.unsubscribe, name="unsubscribe"),
    path("blogs/", views.BlogPostListAPIView.as_view()),
    path("blogs/<int:pk>/", views.BlogPostDetailAPIView.as_view()),
    path("nav/", views.NavListAPIView.as_view()),
    path("news/", views.NewsArticleListAPIView.as_view(), name="news-list"),
    path(
        "news/categories/",
        views.NewsCategoriesAPIView.as_view(),
        name="news-categories",
    ),
    path(
        "news/<slug:slug>/",
        views.NewsArticleDetailAPIView.as_view(),
        name="news-detail",
    ),
    path("nav/company-summary/", views.CompanyNavSummaryAPIView.as_view()),
    path("market-snapshot/", views.MarketSnapshotAPIView.as_view()),
    path("market-summary/", views.MarketSummaryAPIView.as_view(), name="market-summary"),
    path(
        "market-snapshot/summary/",
        views.MarketSummaryAPIView.as_view(),
        name="market-snapshot-summary",
    ),
    path(
        "mutual-fund-performance/categories/",
        views.MutualFundPerformanceCategoriesAPIView.as_view(),
    ),
    path("mutual-fund-performance/", views.MutualFundPerformanceListAPIView.as_view()),
    path("analytics/overview/", views.AnalyticsOverviewAPIView.as_view(), name="analytics-overview"),
]

