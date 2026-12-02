from django.contrib import admin

from ecosystem.models import Commitment, LogisticsMove, MaterialBatch, Rfq, Transaction, TransactionStageEvent

admin.site.register(Rfq)


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    filter_horizontal = ("compliance_partners",)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        if db_field.name == "compliance_partners":
            from organisations.models import Organisation

            kwargs["queryset"] = Organisation.objects.filter(
                organisation_type="compliance_partner", verification_status="verified"
            )
        return super().formfield_for_manytomany(db_field, request, **kwargs)


admin.site.register(TransactionStageEvent)
admin.site.register(MaterialBatch)
admin.site.register(LogisticsMove)
admin.site.register(Commitment)
