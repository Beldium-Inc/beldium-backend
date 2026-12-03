from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings


def fake_clamd(reply_for_infected=b"stream: Eicar-Test-Signature FOUND\0"):
    """A socket whose answer depends on whether the EICAR bytes were sent."""
    def connect(*args, **kwargs):
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        sent = []
        conn.sendall.side_effect = sent.append
        conn.recv.side_effect = lambda n: (
            reply_for_infected if b"EICAR" in b"".join(sent) else b"stream: OK\0"
        )
        return conn
    return connect


class CheckScannerTests(SimpleTestCase):
    def run_command(self):
        out = StringIO()
        call_command("check_scanner", stdout=out)
        return out.getvalue()

    @override_settings(CLAMAV_HOST="")
    def test_refuses_when_no_scanner_is_set(self):
        with self.assertRaisesRegex(CommandError, "CLAMAV_HOST is not set"):
            self.run_command()

    @override_settings(CLAMAV_HOST="clamav.test")
    def test_passes_when_clean_is_clean_and_eicar_is_caught(self):
        with mock.patch("common.scanning.socket.create_connection", side_effect=fake_clamd()):
            self.assertIn("Scanner works", self.run_command())

    @override_settings(CLAMAV_HOST="clamav.test")
    def test_fails_when_scanner_is_down(self):
        with mock.patch("common.scanning.socket.create_connection", side_effect=OSError("refused")):
            with self.assertRaisesRegex(CommandError, "did not answer"):
                self.run_command()

    @override_settings(CLAMAV_HOST="clamav.test")
    def test_fails_when_scanner_misses_the_test_virus(self):
        with mock.patch("common.scanning.socket.create_connection", side_effect=fake_clamd(b"stream: OK\0")):
            with self.assertRaisesRegex(CommandError, "not as expected"):
                self.run_command()
