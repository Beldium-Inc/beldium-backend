"""Application documents sent straight from the browser to S3 (QC-02).

Why: a file posted through the API keeps a gunicorn worker reading the
request body for as long as the applicant's connection takes. On a slow
connection that ran past the 90 second worker timeout, the worker was killed
mid-read, the browser got a 500 with no CORS headers and showed "Cannot reach
the Beldium API", and enough of them at once stalled the API for everyone.

How:
  1. start   The API checks the request (who, which document, size, type)
             and returns a presigned POST form locked to one key, one content
             type and at most MAX_UPLOAD_SIZE bytes, valid for a few minutes.
  2. upload  The browser posts the file to S3 with that form.
  3. finish  The API reads the stored bytes, refuses a file whose bytes are
             not what its name says or that the scanner flags, and only then
             attaches it to the application. Finishing twice returns the same
             document, so a retried finish never makes a second record.

Uploads that never finish expire; clean_expired_uploads removes their rows
and any bytes that reached the bucket.
"""
import logging
import secrets
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.files.storage import default_storage
from django.utils import timezone
from django.utils.text import get_valid_filename

from common.scanning import disguised, inspect_upload

logger = logging.getLogger(__name__)

# How long the browser has to send the file once it has the form.
UPLOAD_WINDOW = timedelta(minutes=15)
# After this a pending upload that never finished is cleaned away.
PENDING_LIFETIME = timedelta(hours=24)

KEY_PREFIX = "compliance/documents"
# ComplianceDocument.file holds at most 100 characters.
MAX_KEY_LENGTH = 100

ALLOWED_EXTENSIONS = {"pdf", "doc", "docx", "jpg", "jpeg", "png"}

# What the stored bytes may be, for each allowed content type. Old Word files
# are OLE containers; the sniffer reports them as such.
SNIFFED_TYPES = {
    "application/pdf": {"application/pdf"},
    "image/png": {"image/png"},
    "image/jpeg": {"image/jpeg"},
    "image/webp": {"image/webp"},
    "application/msword": {"application/x-ole-storage"},
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    },
}


def enabled():
    """True when files are kept in S3 and direct uploads are switched on.

    Local development keeps files on disk, where there is no bucket to post
    to; the frontend then falls back to the multipart endpoint.
    """
    if not getattr(settings, "DIRECT_UPLOADS_ENABLED", True):
        return False
    return hasattr(default_storage, "bucket_name") and hasattr(default_storage, "connection")


def safe_name(original_name):
    """A storage-safe file name that keeps the extension."""
    name = get_valid_filename(Path(original_name or "").name) or "document"
    stem, dot, extension = name.rpartition(".")
    if not dot:
        stem, extension = name, ""
    return stem, extension.lower()


def build_key(original_name):
    stem, extension = safe_name(original_name)
    now = timezone.now()
    folder = f"{KEY_PREFIX}/{now:%Y}/{now:%m}/{secrets.token_hex(8)}/"
    suffix = f".{extension}" if extension else ""
    room = MAX_KEY_LENGTH - len(folder) - len(suffix)
    return f"{folder}{stem[:max(room, 1)]}{suffix}"


def presigned_post(key, content_type, max_size):
    """The form the browser posts the file with. Every condition is enforced
    by S3 itself, so the browser cannot change the key, the type or the size
    limit."""
    client = default_storage.connection.meta.client
    return client.generate_presigned_post(
        Bucket=default_storage.bucket_name,
        Key=key,
        Fields={"Content-Type": content_type},
        Conditions=[
            {"Content-Type": content_type},
            ["content-length-range", 1, max_size],
        ],
        ExpiresIn=int(UPLOAD_WINDOW.total_seconds()),
    )


class UploadProblem(Exception):
    """The stored file cannot become the document. ``code`` is for the API."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


def check_stored_file(pending, max_size):
    """Read the stored bytes and refuse anything that should not be kept.

    Raises UploadProblem. A refused file is deleted from the bucket.
    """
    if not default_storage.exists(pending.key):
        raise UploadProblem(
            "The file has not reached storage yet. Upload it again.", "upload_not_received"
        )
    try:
        with default_storage.open(pending.key, "rb") as stored:
            result = inspect_upload(stored)
    except OSError:
        logger.exception("Could not read a direct upload", extra={"pending_upload_id": str(pending.id)})
        raise UploadProblem("The file could not be read. Upload it again.", "upload_unreadable")

    problem = None
    if result["size"] == 0:
        problem = UploadProblem("The file is empty.", "validation_error")
    elif result["size"] > max_size:
        problem = UploadProblem("File too large; the maximum size is 10 MB.", "validation_error")
    elif disguised(pending.original_name, result["sniffed_type"]) or (
        result["sniffed_type"] not in SNIFFED_TYPES.get(pending.content_type, set())
    ):
        problem = UploadProblem(
            "The file's contents do not match its type. Only PDF, Word, JPEG, and PNG files are supported.",
            "validation_error",
        )
    elif result["scan_status"] == "infected":
        problem = UploadProblem("The virus scan flagged this file, so it was not kept.", "upload_infected")
    if problem:
        delete_quietly(pending.key)
        raise problem
    return result


def delete_quietly(key):
    try:
        default_storage.delete(key)
    except Exception:
        logger.exception("Could not delete a refused or expired upload")


def clean_expired_uploads(now=None):
    """Remove pending uploads that never finished, and their bytes."""
    from compliance.models import PendingDocumentUpload

    now = now or timezone.now()
    stale = PendingDocumentUpload.objects.filter(
        completed_at__isnull=True, created_at__lt=now - PENDING_LIFETIME
    )
    removed = 0
    for pending in stale.iterator():
        delete_quietly(pending.key)
        pending.delete()
        removed += 1
    from finance.models import PendingFinanceEvidenceUpload
    stale_finance = PendingFinanceEvidenceUpload.objects.filter(
        completed_at__isnull=True, created_at__lt=now - PENDING_LIFETIME,
    )
    for pending in stale_finance.iterator():
        delete_quietly(pending.key)
        pending.delete()
        removed += 1
    return removed
