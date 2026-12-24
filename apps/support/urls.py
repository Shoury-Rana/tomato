from django.urls import path

from apps.support.views import SupportAskView

urlpatterns = [
    path("support/ask", SupportAskView.as_view(), name="support_ask"),
]
