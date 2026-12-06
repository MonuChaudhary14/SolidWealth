from django.apps import AppConfig


class ApiConfig(AppConfig):
    name = "api"

    def ready(self):
        from .metrics import register_user_metrics

        register_user_metrics()
