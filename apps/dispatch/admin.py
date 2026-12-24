from django.contrib import admin

from apps.dispatch.models import DispatchJob, DispatchOffer

admin.site.register(DispatchOffer)
admin.site.register(DispatchJob)
