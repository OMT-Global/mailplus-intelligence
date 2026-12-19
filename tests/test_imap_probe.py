"""Bounded diagnostic with no network or persistent index."""

import contextlib
import imaplib
import io
import json
import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mailplus_intelligence.cli import main


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "MAILPLUS_HOST": "private.example.test",
            "MAILPLUS_USER": "private-user",
            "MAILPLUS_TOKEN": "private-synthetic",
            "MAILPLUS_MAILBOX": "private-folder",
        }, clear=True))
        self.factory = self.enterContext(patch("imaplib.IMAP4_SSL"))
        self.client = self.factory.return_value
        self.client.login.return_value = ("OK", [])
        self.client.select.return_value = ("OK", [b"9000"])
        self.client.fetch.return_value = ("OK", [(b"1 (FLAGS ()", b"Subject: private-subject")])

    def probe(self, expected=0, *, text=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unused.db"
            args = ["doctor", "--probe-imap", "--db", str(path)]
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                self.assertEqual(main(args if text else args + ["--json"]), expected)
            self.assertFalse(path.exists())
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn("private", stdout.getvalue())
        if text:
            return stdout.getvalue()
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["schema"], "imap-probe-v1")
        self.assertEqual(result["ok"], expected == 0)
        return result["stages"]

    def test_one_read_only_sample_with_verified_tls(self):
        self.assertEqual(list(self.probe().values()), ["ok"] * 5)
        options = self.factory.call_args.kwargs
        self.assertEqual(options["ssl_context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(options["ssl_context"].check_hostname)
        self.assertEqual(options["timeout"], 10)
        self.client.select.assert_called_once_with("private-folder", readonly=True)
        self.client.fetch.assert_called_once_with(
            "1", "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID SUBJECT FROM TO CC DATE REFERENCES IN-REPLY-TO)] FLAGS)"
        )
        self.client.uid.assert_not_called()
        self.client.logout.assert_called_once()

    def test_empty_mailbox(self):
        self.client.select.return_value = ("OK", [b"0"])
        self.assertIn("metadata: no_sample", self.probe(text=True))
        self.client.fetch.assert_not_called()
        self.client.logout.assert_called_once()

    def test_configuration_and_tls_failures(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.probe(1)["configuration"], "failed")
        self.factory.assert_not_called()
        for error in (ssl.SSLCertVerificationError, TimeoutError):
            self.factory.side_effect = error("private-endpoint")
            self.assertEqual(list(self.probe(1).values()), ["ok", "failed", "untested", "untested", "untested"])

    def test_denials_stop_and_disconnect(self):
        self.client.logout.side_effect = OSError("private-server")
        for method, stage in (("login", "authentication"), ("select", "selection"), ("fetch", "metadata")):
            with self.subTest(stage=stage), patch.object(self.client, method, return_value=("NO", [b"private"])):
                outcomes = self.probe(1)
                self.assertEqual(outcomes[stage], "failed")
                values = list(outcomes.values())
                self.assertTrue(all(x == "untested" for x in values[values.index("failed") + 1:]))
        self.assertEqual(self.client.shutdown.call_count, 3)
        self.client.login.side_effect = imaplib.IMAP4.error("private-rejection")
        self.assertIn("authentication: failed", self.probe(1, text=True))

    def test_offline_by_default_even_with_configuration(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["doctor", "--json"]), 0)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["doctor", "--probe", "--json"]), 2)
        self.factory.assert_not_called()
