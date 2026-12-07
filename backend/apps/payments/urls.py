from django.urls import path

from apps.payments.views import provider_webhook


urlpatterns = [
    path(
        "webhooks/provider/",
        provider_webhook,
        name="provider-webhook",
    ),
]