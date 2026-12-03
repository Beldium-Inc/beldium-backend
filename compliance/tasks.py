"""Background jobs for compliance applications."""
from celery import shared_task


@shared_task(name="compliance.clean_expired_uploads")
def clean_expired_uploads():
    """Hourly: drop direct uploads that were started but never finished."""
    from compliance.direct_uploads import clean_expired_uploads as clean

    return clean()
