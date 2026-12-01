from django.contrib import admin

from .models import ServiceReview


@admin.register(ServiceReview)
class ServiceReviewAdmin(admin.ModelAdmin):
    list_display = ("created_at", "user", "status", "rating", "source")
    list_filter = ("status", "rating", "source")
    search_fields = ("user__username", "user__email", "comment")
    readonly_fields = [field.name for field in ServiceReview._meta.fields]
