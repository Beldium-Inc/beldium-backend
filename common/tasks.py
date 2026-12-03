from celery import shared_task


@shared_task(name="common.retry_lifecycle_emails")
def retry_lifecycle_emails():
    """Resend application milestone emails that failed (LC-02)."""
    from common.lifecycle import retry_failed

    return retry_failed()
