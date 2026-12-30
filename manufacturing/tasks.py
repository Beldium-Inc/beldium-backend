from datetime import timedelta

from celery import shared_task
from django.utils import timezone


@shared_task(name="manufacturing.retry_integration_events")
def retry_integration_events():
    """Retry failed signed compliance events with bounded backoff."""
    from manufacturing.models import ManufacturingIntegrationEvent
    from manufacturing.services import deliver_manufacturing_event

    now = timezone.now()
    retry_delays = {1: timedelta(minutes=1), 2: timedelta(minutes=5), 3: timedelta(minutes=15), 4: timedelta(hours=1)}
    eligible = []
    for event in ManufacturingIntegrationEvent.objects.filter(
        event_type__in=["eligibility", "facility"], signature__gt="",
        delivery_status__in=["pending", "failed"], delivery_attempts__lt=5,
    ).order_by("created_at"):
        delay = retry_delays.get(event.delivery_attempts, timedelta(0))
        if event.last_delivery_attempt_at is None or event.last_delivery_attempt_at <= now - delay:
            eligible.append(event.event_id)
    attempted = delivered = failed = 0
    for event_id in eligible:
        before = ManufacturingIntegrationEvent.objects.filter(event_id=event_id).values_list("delivery_attempts", flat=True).first()
        delivered_now = deliver_manufacturing_event(event_id)
        event = ManufacturingIntegrationEvent.objects.filter(event_id=event_id).first()
        if event is None or event.delivery_attempts == before:
            continue
        attempted += 1
        if delivered_now:
            delivered += 1
        elif event.delivery_status == "failed":
            failed += 1
    return {"attempted": attempted, "delivered": delivered, "failed": failed}
