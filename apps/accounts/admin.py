from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from apps.accounts.models import Customer, Restaurant, Rider, User

admin.site.register(User, UserAdmin)
admin.site.register(Customer)
admin.site.register(Restaurant)
admin.site.register(Rider)
