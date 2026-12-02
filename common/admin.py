from django.contrib import admin

from common.lifecycle import deliver
from common.models import LifecycleEmail, LifecycleEmailStatus


@admin.register(LifecycleEmail)
class LifecycleEmailAdmin(admin.ModelAdmin):
    """The delivery log for application milestone emails (LC-02)."""

    list_display = ["created_at", "sector", "reference", "event", "recipient", "status", "attempts", "sent_at"]
    list_filter = ["status", "event", "sector"]
    search_fields = ["reference", "recipient", "application_id"]
    readonly_fields = [field.name for field in LifecycleEmail._meta.fields]
    actions = ["resend_failed"]

    def has_add_permission(self, request):
        return False

    @admin.action(description="Resend the selected failed emails")
    def resend_failed(self, request, queryset):
        rows = list(queryset.exclude(status=LifecycleEmailStatus.SENT))
        sent = sum(deliver(row.pk).status == LifecycleEmailStatus.SENT for row in rows)
        self.message_user(request, f"Sent {sent} of {len(rows)} selected emails.")
