"""Compatibility checks for camera details read from uploaded photos."""
from io import BytesIO

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import ExifTags, Image

from logistics.metadata import inspect


def jpeg_upload(*, exif=None):
    content = BytesIO()
    options = {"exif": exif} if exif is not None else {}
    Image.new("RGB", (12, 10), color=(30, 80, 120)).save(
        content, format="JPEG", **options
    )
    return SimpleUploadedFile(
        "camera-photo.jpg", content.getvalue(), content_type="image/jpeg"
    )


class PhotoMetadataTests(SimpleTestCase):
    def test_inspect_reads_camera_date_software_and_gps(self):
        exif = Image.Exif()
        exif[ExifTags.Base.Make] = "Nikon"
        exif[ExifTags.Base.Model] = "D750"
        exif[ExifTags.Base.Software] = "Camera firmware"
        exif.get_ifd(ExifTags.IFD.Exif)[ExifTags.Base.DateTimeOriginal] = "2026:11:15 14:30:00"
        gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
        gps[ExifTags.GPS.GPSLatitudeRef] = "N"
        gps[ExifTags.GPS.GPSLatitude] = (6, 30, 0)
        gps[ExifTags.GPS.GPSLongitudeRef] = "E"
        gps[ExifTags.GPS.GPSLongitude] = (3, 24, 0)

        found = inspect(jpeg_upload(exif=exif))

        self.assertTrue(found["signature_matches"])
        self.assertTrue(found["has_exif"])
        self.assertTrue(found["has_location"])
        self.assertEqual(found["camera"], "Nikon D750")
        self.assertEqual(found["created"], "2026-11-15T14:30:00+00:00")
        self.assertEqual(found["software"], "Camera firmware")
        self.assertNotIn("unreadable", found)

    def test_inspect_photo_without_camera_details(self):
        found = inspect(jpeg_upload())

        self.assertTrue(found["signature_matches"])
        self.assertFalse(found["has_exif"])
        self.assertFalse(found["has_location"])
        self.assertNotIn("camera", found)
        self.assertNotIn("created", found)
        self.assertNotIn("unreadable", found)
