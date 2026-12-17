"""Shared provider pacing works across independent client processes."""

import multiprocessing
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.app.clients import musicbrainz as mb
from backend.app.clients import musicbrainz_rate as rate


def _start_request(directory, starts):
    with patch.object(rate, "get_settings", return_value=SimpleNamespace(data_dir=directory)):
        with rate.request_slot("musicbrainz", "test"):
            time.sleep(0.15)
            starts.put(time.time())


class MusicBrainzPacingTests(unittest.TestCase):
    def test_processes_share_slots(self):
        context = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as directory:
            starts = context.Queue()
            workers = [context.Process(target=_start_request, args=(directory, starts)) for _ in range(2)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(10)
                self.assertEqual(worker.exitcode, 0)
            times = sorted(starts.get(timeout=1) for _ in workers)
            self.assertGreaterEqual(times[1] - times[0], 1.0)

    def test_slow_request_keeps_exclusive_access_after_initial_slot_expires(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(rate, "get_settings", return_value=SimpleNamespace(data_dir=directory)), \
                patch.object(rate, "MIN_REQUEST_INTERVAL", 0), patch.object(rate, "MAX_WAIT_SECONDS", 0.1):
            with rate.request_slot("musicbrainz", "first"):
                with self.assertRaises(TimeoutError):
                    with rate.request_slot("musicbrainz", "second"):
                        self.fail("A second request entered while the first was still in flight")

    def test_503_recovery_respects_deadlines_and_the_shared_wait_limit(self):
        cases = [(None, 3), ("0", 3), ("1", 3), ("4", 4), ("5", 5), ("6", 6),
                 ("Thu, 01 Jan 1970 00:16:44 GMT", 4), ("invalid", 60)]
        for header, delay in cases:
            with self.subTest(header=header), tempfile.TemporaryDirectory() as directory, \
                    patch.object(rate, "get_settings", return_value=SimpleNamespace(data_dir=directory)), \
                    patch.object(rate.time, "time", return_value=1000), patch.object(mb.requests, "get") as get:
                get.return_value.status_code = 503
                get.return_value.headers = {} if header is None else {"Retry-After": header}
                with self.assertRaises(mb.ProviderOutage) as raised:
                    mb._perform_listening_request("recording")
                self.assertIs(type(raised.exception), mb.TemporaryThrottle if delay <= 5 else mb.ProviderOutage)
                self.assertEqual(float((Path(directory) / ".musicbrainz-rate").read_text()), 1000 + delay)
                get.assert_called_once()

    def test_retry_after_defers_other_clients(self):
        for status in (429, 503):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory, \
                    patch.object(rate, "get_settings", return_value=SimpleNamespace(data_dir=directory)), \
                    patch.object(mb.requests, "get") as get:
                get.return_value.status_code = status
                get.return_value.headers = {"Retry-After": "30"}
                before = time.time()
                with self.assertRaises(mb.ProviderOutage) as raised:
                    mb._perform_listening_request("recording")
                self.assertIs(type(raised.exception), mb.ProviderOutage)
                deadline = float((Path(directory) / ".musicbrainz-rate").read_text())
                self.assertGreaterEqual(deadline, before + 30)
                with self.assertRaises(mb.ProviderOutage):
                    mb._perform_listening_request("release")
                self.assertEqual(get.call_count, 1)

    def test_invalid_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(rate, "get_settings", return_value=SimpleNamespace(data_dir=directory)):
            (Path(directory) / ".musicbrainz-rate").write_text("invalid")
            with self.assertRaises(ValueError):
                with rate.request_slot("musicbrainz", "test"):
                    self.fail("Invalid pacing state allowed dispatch")
