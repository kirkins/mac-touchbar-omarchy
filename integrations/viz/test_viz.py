"""Behavioral regression tests: no PipeWire, audio device, or input events."""

import importlib.machinery
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch


def load(name):
    path = Path(__file__).parent / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


viz = load("dfr-viz")

ADAPTER = '''#!/usr/bin/python3
import json, os, pathlib, sys, time
name = pathlib.Path(sys.argv[0]).name
root = pathlib.Path(os.environ["FIXTURE_ROOT"])
args = sys.argv[1:]
with (root / (name + ".log")).open("a") as log:
    log.write(json.dumps(args) + "\\n")
if name == "omarchy-audio-output-sink":
    print(os.environ.get("FAKE_SINK", "audio_effect.test-sink"))
elif name == "pactl":
    print(os.environ.get("FAKE_SINK", "audio_effect.test-sink"))
elif name == "stdbuf":
    wrapped = list(args)
    while wrapped and wrapped[0].startswith("-"):
        wrapped.pop(0)
    os.execvp(wrapped[0], wrapped)
elif name == "pw-cat":
    # The capture writes two chunks of a fixed pattern and then idles
    # while the test talks to the feed.
    headphones = "headphones" in args[args.index("--target") + 1]
    os.write(1, b"\\x00\\x10" * 1600)
    time.sleep(0.05)
    os.write(1, (b"\\x00\\x20" if headphones else b"\\x00\\x40") * 1600)
    time.sleep(600)
'''


class MonitorFeedTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        binary = self.root / "bin"
        binary.mkdir()
        for name in ("omarchy-audio-output-sink", "pactl", "stdbuf", "pw-cat"):
            path = binary / name
            path.write_text(ADAPTER)
            path.chmod(0o755)
        self.environment = patch.dict(os.environ, {
            "PATH": str(binary), "FIXTURE_ROOT": str(self.root),
            "FAKE_SINK": "audio_effect.test-sink", "DFR_VIZ_SINK": "",
        })
        self.environment.start()
        self.feed = viz.MonitorFeed()

    def tearDown(self):
        self.feed.stop()
        self.environment.stop()
        self.temporary.cleanup()

    def calls(self, name):
        log = self.root / (name + ".log")
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def until(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(predicate())

    def route_check(self):
        self.feed.next_sink_check = 0
        self.feed.maintain()

    def test_start_captures_the_sink_monitor_and_resolves_levels(self):
        # Without a capture, a level read is idle.
        self.assertIsNone(self.feed.level_now())
        self.feed.start()
        try:
            self.assertIsNotNone(self.feed.process)
            args = self.calls("pw-cat")[0]
            # The stream targets the default sink's monitor, never the sink
            # itself, unbuffered so the live feed stays fresh.
            self.assertEqual(args[args.index("--target") + 1],
                             "audio_effect.test-sink.monitor")
            self.assertEqual(self.calls("stdbuf"), [["-o0", "pw-cat"] + args])
            # The two written chunks fold into the newest peak: 0x4000 at
            # gain 96 is 48.
            deadline = time.monotonic() + 3
            while self.feed.level_now() != 48 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(self.feed.level_now(), 48)
        finally:
            self.feed.stop()
        # Stopped: no process, and reads are idle again.
        self.assertIsNone(self.feed.process)
        self.assertIsNone(self.feed.level_now())

    def test_stop_is_idempotent_and_a_second_start_is_fresh(self):
        self.feed.start()
        first = self.feed.process
        self.feed.stop()
        self.feed.stop()
        self.assertIsNotNone(first.poll())
        self.assertEqual(len(self.calls("pw-cat")), 1)
        self.feed.start()
        self.assertIsNotNone(self.feed.process)
        self.assertEqual(len(self.calls("pw-cat")), 2)

    def test_a_failing_capture_reports_an_error_and_no_stream(self):
        binary = self.root / "bin"
        (binary / "pw-cat").write_text("#!/bin/sh\nexit 3\n")
        (binary / "pw-cat").chmod(0o755)
        with self.assertRaises(viz.MonitorError):
            self.feed.start()
        self.assertIsNone(self.feed.process)
        self.assertIsNone(self.feed.level_now())

    def test_the_watchdog_stops_the_capture_when_nothing_polls(self):
        with patch.dict(os.environ, {"DFR_VIZ_IDLE_TIMEOUT": "1"}):
            threading.Thread(target=self.feed.watchdog, daemon=True).start()
            self.feed.start()
            self.assertIsNotNone(self.feed.process)
            deadline = time.monotonic() + 5
            while self.feed.process is not None and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertIsNone(self.feed.process)
        # A level read keeps the feed alive: while polled, no watchdog stop.
        self.feed.start()
        for _ in range(4):
            time.sleep(0.4)
            self.assertIsNotNone(self.feed.process)
            self.feed.level_now()
        self.assertIsNotNone(self.feed.process)

    def test_default_output_changes_reconnect_without_reopening_the_view(self):
        self.feed.start()
        first = self.feed.process
        self.until(lambda: self.feed.level_now() == 48)
        os.environ["FAKE_SINK"] = "audio_effect.headphones"
        self.route_check()
        self.assertIsNot(self.feed.process, first)
        self.assertIsNotNone(first.poll())
        self.assertEqual(self.feed.sink, "audio_effect.headphones")
        self.until(lambda: self.feed.level_now() == 24)
        self.assertEqual(len(self.calls("pw-cat")), 2)
        args = self.calls("pw-cat")[-1]
        self.assertEqual(args[args.index("--target") + 1], "audio_effect.headphones.monitor")

    def test_unchanged_routes_do_not_restart_and_checks_are_rate_limited(self):
        clock = [100.0]
        self.feed.clock = lambda: clock[0]
        with patch.object(viz, "resolve_sink", wraps=viz.resolve_sink) as resolve:
            self.feed.start()
            first = self.feed.process
            for _ in range(40):
                self.feed.maintain()
            self.assertEqual(resolve.call_count, 1)
            clock[0] += 1
            self.feed.note_request()
            for _ in range(40):
                self.feed.maintain()
            self.assertEqual(resolve.call_count, 2)
        self.assertIs(self.feed.process, first)
        self.assertEqual(len(self.calls("pw-cat")), 1)

    def test_explicit_sink_pin_ignores_default_output_changes(self):
        os.environ["DFR_VIZ_SINK"] = "audio_effect.pinned"
        self.feed.start()
        first = self.feed.process
        os.environ["FAKE_SINK"] = "audio_effect.headphones"
        self.route_check()
        self.assertIs(self.feed.process, first)
        self.assertEqual(self.feed.sink, "audio_effect.pinned")
        self.assertEqual(self.calls("omarchy-audio-output-sink"), [])
        self.assertEqual(self.calls("pactl"), [])

    def test_missing_route_clears_old_samples_then_recovers_while_consumed(self):
        self.feed.start()
        first = self.feed.process
        with patch.object(viz, "resolve_sink", side_effect=viz.MonitorError("Synthetic missing route")):
            self.route_check()
        self.assertTrue(self.feed.enabled)
        self.assertIsNone(self.feed.process)
        self.assertIsNotNone(first.poll())
        self.assertIsNone(self.feed.level_now())
        os.environ["FAKE_SINK"] = "audio_effect.headphones"
        self.route_check()
        self.until(lambda: self.feed.level_now() == 24)
        self.assertEqual(len(self.calls("pw-cat")), 2)

    def test_dead_monitor_is_reaped_and_restarted_on_the_same_output(self):
        self.feed.start()
        first = self.feed.process
        first.kill()
        first.wait(timeout=2)
        self.route_check()
        self.assertIsNot(self.feed.process, first)
        self.until(lambda: len(self.calls("pw-cat")) == 2)

    def test_off_during_route_lookup_prevents_a_replacement_capture(self):
        self.feed.start()
        first = self.feed.process
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def resolve():
            entered.set()
            self.assertTrue(release.wait(timeout=3))
            return "audio_effect.headphones"
        with patch.object(viz, "resolve_sink", side_effect=resolve):
            worker = threading.Thread(target=self.route_check, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(timeout=2))
            stopping = threading.Thread(target=self.feed.stop, daemon=True)
            stopping.start()
            self.until(lambda: not self.feed.enabled)
            release.set()
            worker.join(timeout=2)
            stopping.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(stopping.is_alive())
        self.assertIsNone(self.feed.process)
        self.assertIsNotNone(first.poll())
        self.assertEqual(len(self.calls("pw-cat")), 1)

    def test_off_during_initial_lookup_never_spawns_capture(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def resolve():
            entered.set()
            self.assertTrue(release.wait(timeout=3))
            return "audio_effect.test-sink"
        with patch.object(viz, "resolve_sink", side_effect=resolve):
            worker = threading.Thread(target=self.feed.start, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(timeout=2))
            stopping = threading.Thread(target=self.feed.stop, daemon=True)
            stopping.start()
            self.until(lambda: not self.feed.enabled)
            release.set()
            worker.join(timeout=2)
            stopping.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertFalse(stopping.is_alive())
        self.assertIsNone(self.feed.process)
        self.assertEqual(self.calls("pw-cat"), [])

    def test_consumer_loss_during_lookup_cannot_restart_capture(self):
        clock = [100.0]
        self.feed.clock = lambda: clock[0]
        self.feed.start()
        first = self.feed.process
        def resolve():
            clock[0] = 107.0  # Consumer vanished while resolving the new route.
            return "audio_effect.headphones"
        with patch.object(viz, "resolve_sink", side_effect=resolve):
            self.route_check()
        self.assertFalse(self.feed.enabled)
        self.assertIsNone(self.feed.process)
        self.assertIsNotNone(first.poll())
        self.assertEqual(len(self.calls("pw-cat")), 1)
        self.feed.level_now()  # A stray read does not enable an idle feed.
        with patch.object(viz, "resolve_sink", side_effect=AssertionError("disabled lookup")):
            self.route_check()

    def test_concurrent_on_requests_share_one_capture(self):
        workers = [threading.Thread(target=self.feed.start, daemon=True) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
        self.until(lambda: len(self.calls("pw-cat")) == 1)
        self.assertTrue(self.feed.running())

    def test_old_reader_cannot_publish_samples_into_the_new_monitor(self):
        old = SimpleNamespace(stdout=io.BytesIO(b"\xff\x7f" * 2048))
        self.feed.enabled = True
        self.feed.process = SimpleNamespace(poll=lambda: 0, stdout=None, stderr=None)
        self.feed.level = 12
        self.feed.grown = 123.0
        self.feed.drain(old)
        self.assertEqual(self.feed.level, 12)
        self.assertEqual(self.feed.grown, 123.0)

    def test_disabled_feed_never_resolves_or_captures(self):
        with patch.object(viz, "resolve_sink", side_effect=AssertionError("disabled lookup")):
            self.feed.maintain()
            self.feed.level_now()
            self.feed.maintain()
        self.assertIsNone(self.feed.process)

    def test_resolver_commands_have_a_short_bounded_timeout(self):
        with patch.object(viz.subprocess, "check_output", return_value="sink") as command:
            self.assertEqual(viz.resolve_sink(), "sink")
        self.assertLessEqual(command.call_args.kwargs["timeout"], 0.25)


class ReceiverTests(unittest.TestCase):
    counter = itertools.count()

    def setUp(self):
        self.feed = viz.MonitorFeed()
        self.address = "\0dfr-viz-test-%d-%d" % (os.getpid(), next(ReceiverTests.counter))
        self.allowed = {os.getuid(), 65534}
        threading.Thread(
            target=viz.serve, args=(self.feed, self.address, self.allowed),
            daemon=True).start()
        deadline = time.monotonic() + 3
        while not self._socketpath_ready() and time.monotonic() < deadline:
            time.sleep(0.02)

    def _socketpath_ready(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect(self.address)
                return True
            except OSError:
                return False

    def tearDown(self):
        self.feed.stop()

    def request(self, payload):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.connect(self.address)
            client.sendall(payload.encode("ascii"))
            client.shutdown(socket.SHUT_WR)
            return client.recv(32).decode("ascii")

    def test_the_protocol_is_finite_and_the_capture_follows_it(self):
        # Unknown or malformed requests never touch the feed.
        for bad in ("start", "ON", "get extra", ""):
            self.assertEqual(self.request(bad), "error")
        # The lifecycle: on and off are acknowledged, off is idempotent,
        # and get reports idle without a capture - then follows the feed.
        self.assertEqual(self.request("off"), "ok")
        self.assertEqual(self.request("get"), "idle")
        with patch.object(viz.MonitorFeed, "start", lambda self: None), \
             patch.object(viz.MonitorFeed, "level_now", lambda self: 42):
            self.assertEqual(self.request("on"), "ok")
            self.assertEqual(self.request("get"), "ok 42")
            self.assertEqual(self.request("off"), "ok")
        # Unpatched, the same feed reads idle again.
        self.assertEqual(self.request("get"), "idle")

    def test_a_caller_with_the_wrong_uid_is_refused(self):
        # The receiver checks SO_PEERCRED, which the kernel sets to this
        # process's own UID; an allowlist that excludes it must refuse the
        # request rather than touch the feed.
        refused = viz.MonitorFeed()
        address = self.address + "-refused"
        threading.Thread(
            target=viz.serve, args=(refused, address, set()), daemon=True).start()
        deadline = time.monotonic() + 3
        while True:
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as other:
                    other.settimeout(2)
                    other.connect(address)
                    other.sendall(b"get")
                    reply = other.recv(32).decode("ascii")
                break
            except OSError:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
        self.assertEqual(reply, "error")


if __name__ == "__main__":
    unittest.main()
