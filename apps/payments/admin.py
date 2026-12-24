from django.contrib import admin

from apps.payments.models import PaymentEvent

admin.site.register(PaymentEvent)
