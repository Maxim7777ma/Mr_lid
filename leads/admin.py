from django.contrib import admin

from .models import Lead, ParserRun


@admin.register(Lead)
class LeadAdmin(admin.ModelAdmin):
    list_display = ("name", "city", "business_direction", "category_label", "score", "priority", "status", "website_audit_status", "phone", "website")
    list_filter = ("status", "priority", "has_website", "website_audit_status", "city", "business_direction", "category")
    search_fields = ("name", "phone", "email", "address", "category", "category_label", "business_direction", "brand", "operator", "notes", "website_audit_summary")


@admin.register(ParserRun)
class ParserRunAdmin(admin.ModelAdmin):
    list_display = ("source", "search_profile", "city", "status", "progress", "limit", "radius_km", "used_radius_km", "created", "updated", "duplicates", "started_at", "heartbeat_at", "finished_at")
    list_filter = ("source", "search_profile", "status", "city")
