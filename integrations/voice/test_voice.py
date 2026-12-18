"""Behavioral regression tests: no microphone, network, or input events."""

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


def load(name):
    path = Path(__file__).parent / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


voice = load("voice-dictate")
client = load("voice-dictate-user")

ADAPTER = '''#!/usr/bin/python3
import json, os, pathlib, sys, time
name = pathlib.Path(sys.argv[0]).name
root = pathlib.Path(os.environ["FIXTURE_ROOT"])
args = sys.argv[1:]
with (root / (name + ".log")).open("a") as log:
    log.write(json.dumps(args) + "\\n")
if name == "pactl":
    if args[0] == "get-default-source":
        print(os.environ.get("FAKE_DEFAULT", "effect_output.builtin-mic"))
    else:
        print("62\\talsa_input.headset\\tPipeWire\\ts32le 1ch 48000Hz\\tIDLE")
        print("68\\teffect_output.builtin-mic\\tPipeWire\\tfloat32le 1ch 48000Hz\\tSUSPENDED")
elif name == "stdbuf":
    # The helper unbuffers pw-cat through coreutils stdbuf; the prologue
    # above already logged this call, so just exec the command it wraps
    # (here the fake pw-cat adapter, found through the same PATH).
    wrapped = list(args)
    while wrapped and wrapped[0].startswith("-"):
        wrapped.pop(0)
    os.execvp(wrapped[0], wrapped)
elif name == "pw-cat":
    if os.environ.get("FAKE_CAPTURE") != "empty":
        os.write(1, b"\\x00\\x10" * 3200)
    time.sleep(600)
elif name == "curl":
    auth = pathlib.Path(args[args.index("--header") + 1][1:])
    (root / "auth-mode").write_text(oct(auth.stat().st_mode & 0o777))
    mode = os.environ.get("FAKE_HTTP", "ok")
    if mode == "slow":
        (root / "upload-started").touch()
        time.sleep(30)
    if mode in ("network", "timeout"):
        print("synthetic network failure", file=sys.stderr)
        sys.exit(28 if mode == "timeout" else 7)
    response = pathlib.Path(args[args.index("--output") + 1])
    body = {"text": "Synthetic fixture transcript."}
    if mode == "error":
        body = {"error": {"message": "Credential rejected"}}
    elif mode == "odd-error":
        body = {"error": "unexpected error schema"}
    elif mode == "empty":
        body = {"text": " "}
    response.write_text("not JSON" if mode == "invalid" else json.dumps(body))
    print(os.environ.get("FAKE_STATUS") or ("401" if mode in ("error", "odd-error") else "200"), end="")
elif name == "wtype":
    if stderr := os.environ.get("FAKE_INSERT_STDERR", ""):
        print(stderr, file=sys.stderr)
    sys.exit(int(os.environ.get("FAKE_INSERT_EXIT", "0")))
elif name == "wl-copy":
    (root / "clipboard").write_text(sys.stdin.read())
    sys.exit(int(os.environ.get("FAKE_COPY_EXIT", "0")))
elif name == "hyprctl":
    active = root / "active-window.json"
    print(active.read_text() if active.exists() else "{}")
'''


class DictationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        binary = self.root / "bin"
        binary.mkdir()
        for name in ("pactl", "pw-cat", "curl", "wtype", "notify-send", "stdbuf", "wl-copy", "hyprctl"):
            path = binary / name
            path.write_text(ADAPTER)
            path.chmod(0o755)
        self.environment = patch.dict(os.environ, {
            "PATH": str(binary), "FIXTURE_ROOT": str(self.root),
            "VOICE_DICTATE_SOURCE": "", "FAKE_CAPTURE": "data", "FAKE_HTTP": "ok",
            "FAKE_STATUS": "",
            "FAKE_DEFAULT": "effect_output.builtin-mic", "FAKE_INSERT_EXIT": "0",
            "FAKE_INSERT_STDERR": "",
            "FAKE_COPY_EXIT": "0",
            "HYPRLAND_INSTANCE_SIGNATURE": "",
        })
        self.environment.start()
        credential = self.root / "credential.toml"
        credential.write_text('[groq]\napi_key = "dummy-test-key"\n')
        credential.chmod(0o600)
        self.engine = voice.Dictation(self.root / "state", credential)

    def tearDown(self):
        self.engine.discard()
        self.environment.stop()
        self.temporary.cleanup()

    def calls(self, name):
        log = self.root / (name + ".log")
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("Timed out waiting for synthetic voice operation")
            time.sleep(0.01)

    def wire(self, action):
        receiver = voice.Receiver(self.engine.dispatch, engine=self.engine)
        remote, local = socket.socketpair()
        worker = threading.Thread(target=receiver.handle, args=(remote,))
        worker.start()
        with local:
            local.settimeout(2)
            local.sendall(action.encode("ascii"))
            local.shutdown(socket.SHUT_WR)
            chunks = bytearray()
            while data := local.recv(65536):
                chunks.extend(data)
        worker.join(2)
        self.assertFalse(worker.is_alive())
        return chunks.decode()

    def test_no_implicit_credential_is_read_or_recording_started(self):
        # Only this disposable home exists in the test. Never inspect a real key.
        with patch.object(voice.Path, "home", return_value=self.root):
            engine = voice.Dictation(self.root / "unconfigured")
        self.addCleanup(engine.discard)
        with self.assertRaises(voice.VoiceError):
            engine.start()
        self.assertEqual(self.calls("pactl"), [])
        self.assertEqual(self.calls("pw-cat"), [])
        self.assertEqual(self.calls("curl"), [])

    def test_missing_credential_blocks_start_before_capture(self):
        self.engine.credential_path.unlink()
        with self.assertRaises(voice.VoiceError):
            self.engine.start()
        self.assertEqual(self.calls("pw-cat"), [])
        self.assertEqual(self.calls("curl"), [])

    def test_invalid_credentials_never_record_upload_type_or_disclose_contents(self):
        path = self.engine.credential_path
        for contents in ('[groq]\napi_key = ""', '[groq]\napi_key = " "',
                         '[groq]\napi_key = 42', '[groq]\napi_key = "dummy\\nkey"',
                         '[groq]\napi_key = "dummy\\rkey"',
                         '[stt]\napi_key = "dummy-test-key"', 'not TOML'):
            with self.subTest(contents=contents):
                path.write_text(contents)
                with self.assertRaises(voice.VoiceError) as error:
                    self.engine.start()
                self.assertNotIn(contents, str(error.exception))
                with self.assertRaises(voice.VoiceError):
                    self.engine.transcribe(self.root / "synthetic.wav")
        self.assertEqual(self.calls("pactl"), [])
        self.assertEqual(self.calls("pw-cat"), [])
        self.assertEqual(self.calls("curl"), [])
        self.assertEqual(self.calls("wtype"), [])

    def test_insecure_or_symlinked_credential_is_rejected(self):
        path = self.engine.credential_path
        path.chmod(0o644)
        with self.assertRaises(voice.VoiceError):
            self.engine.start()
        path.chmod(0o600)
        link = self.root / "key-link"
        link.symlink_to(path)
        self.engine.credential_path = link
        with self.assertRaises(voice.VoiceError):
            self.engine.transcribe(self.root / "synthetic.wav")
        self.assertEqual(self.calls("pw-cat"), [])
        self.assertEqual(self.calls("curl"), [])

    def test_start_stop_records_default_by_name_then_inserts(self):
        self.engine.dispatch("start")
        self.engine.dispatch("start")
        self.assertEqual(len(self.calls("pw-cat")), 1)
        args = self.calls("pw-cat")[0]
        self.assertEqual(args[args.index("--target") + 1], "effect_output.builtin-mic")
        # The recorder runs unbuffered so the passive level feed tails the
        # capture as it is written instead of a quarter second behind.
        self.assertEqual(self.calls("stdbuf"), [["-o0", "pw-cat"] + args])
        # The capture file is also published to the passive level feed.
        self.assertIsNotNone(self.engine.levels.path)
        self.engine.dispatch("stop")
        self.assertIsNone(self.engine.levels.path)
        self.assertEqual(self.calls("wtype"), [["--", "Synthetic fixture transcript."]])
        self.assertEqual((self.root / "auth-mode").read_text(), "0o600")
        self.assertEqual(list(self.engine.state_dir.iterdir()), [])

    def test_cancel_never_requests_or_types_and_reaps_capture(self):
        self.engine.dispatch("start")
        recorder = self.engine.recorder
        self.engine.dispatch("cancel")
        self.assertIsNotNone(recorder.poll())
        self.assertIsNone(self.engine.levels.path)
        self.engine.dispatch("stop")
        self.assertEqual(self.calls("curl"), [])
        self.assertEqual(self.calls("wtype"), [])
        self.assertEqual(list(self.engine.state_dir.iterdir()), [])

    def test_dead_recorder_is_failure(self):
        self.engine.start()
        self.engine.recorder.kill()
        self.engine.recorder.wait()
        with self.assertRaisesRegex(voice.VoiceError, "exited before Stop"):
            self.engine.stop()
        self.assertEqual(self.calls("curl"), [])

    def test_passive_status_detects_dropout_and_retry_preserves_partial_audio(self):
        self.engine.dispatch("start")
        pending = Path(self.engine.recording.name)
        raw = pending / "audio.raw"
        captured = raw.read_bytes()
        output = self.engine.output
        self.engine.recorder.kill()
        self.engine.recorder.wait()
        self.assertEqual(self.wire("state-v2"), "error 1 0 microphone")
        self.assertEqual(raw.read_bytes(), captured)
        self.assertIsNone(self.engine.recorder)
        self.assertIsNone(self.engine.levels.path)
        self.assertFalse(output.closed)  # The status socket never flushes durable audio.
        self.assertIs(self.engine.output, output)
        self.assertEqual(self.calls("curl"), [])
        self.assertEqual(self.calls("wtype"), [])
        self.assertIsNone(self.engine.ready_until)
        # Repeated passive reads neither retry nor delete saved work.
        self.assertEqual(self.wire("state-v2"), "error 1 0 microphone")
        self.assertEqual(raw.read_bytes(), captured)
        reply = json.loads(self.wire("retry"))
        self.assertTrue(reply["ok"])
        self.until(lambda: not self.engine.operation.locked())
        self.assertEqual(len(self.calls("curl")), 1)
        self.assertEqual(self.calls("wtype"), [["--", "Synthetic fixture transcript."]])
        self.assertEqual(self.engine.snapshot()["state"], "ready")
        self.assertFalse(pending.exists())
        self.assertTrue(output.closed)

    def test_passive_dropout_keeps_audio_until_explicit_cancel(self):
        self.engine.dispatch("start")
        raw = Path(self.engine.recording.name) / "audio.raw"
        self.engine.recorder.kill()
        self.engine.recorder.wait()
        self.assertEqual(self.wire("state-v2"), "error 1 0 microphone")
        self.assertTrue(raw.exists())
        self.assertTrue(json.loads(self.wire("cancel"))["ok"])
        self.assertEqual(self.wire("state-v2"), "idle 0 0 none")
        self.assertFalse(raw.exists())
        self.assertEqual(self.calls("curl"), [])
        self.assertEqual(self.calls("wtype"), [])

    def test_status_does_not_wait_for_a_busy_capture_lock(self):
        self.engine.dispatch("start")
        self.engine.recorder.kill()
        self.engine.recorder.wait()
        entered, release = threading.Event(), threading.Event()
        def hold_capture():
            with self.engine.capture_lock:
                entered.set()
                release.wait(3)
        holder = threading.Thread(target=hold_capture)
        holder.start()
        try:
            self.assertTrue(entered.wait(2))
            # The isolated socket has a two-second timeout: a blocking lock
            # acquisition would fail instead of returning the current state.
            self.assertEqual(self.wire("state-v2"), "recording 1 0 none")
        finally:
            release.set()
            holder.join(2)
        self.assertFalse(holder.is_alive())
        self.assertEqual(self.wire("state-v2"), "error 1 0 microphone")

    def test_status_stays_responsive_while_start_is_resolving_the_microphone(self):
        entered, release = threading.Event(), threading.Event()
        original = voice.audio_source
        def slow_source():
            entered.set()
            release.wait(3)
            return original()
        with patch.object(voice, "audio_source", side_effect=slow_source):
            try:
                self.engine.request("start")
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.wire("state-v2"), "starting 0 0 none")
            finally:
                release.set()
                self.until(lambda: not self.engine.operation.locked())
        self.assertEqual(self.engine.snapshot()["state"], "recording")
        self.assertEqual(self.engine.snapshot()["reason"], "none")

    def test_dropout_poll_never_flushes_or_discards_partial_audio(self):
        self.engine.dispatch("start")
        raw = Path(self.engine.recording.name) / "audio.raw"
        captured = raw.read_bytes()
        output = self.engine.output
        self.engine.recorder.kill()
        self.engine.recorder.wait()
        with patch.object(voice.os, "fsync", side_effect=AssertionError("status must not sync audio")) as sync:
            self.assertEqual(self.wire("state-v2"), "error 1 0 microphone")
            sync.assert_not_called()
        self.assertEqual(raw.read_bytes(), captured)
        self.assertFalse(output.closed)
        self.assertIs(self.engine.output, output)
        self.assertIsNone(self.engine.recorder)
        self.assertEqual(self.wire("state-v2"), "error 1 0 microphone")
        self.assertEqual(self.calls("curl"), [])
        self.assertEqual(self.calls("wtype"), [])

    def test_intentional_stop_never_publishes_a_dropout_during_cleanup(self):
        self.engine.dispatch("start")
        entered, release = threading.Event(), threading.Event()
        original = self.engine._finish_capture
        def slow_finish():
            original()
            entered.set()
            release.wait(3)
        with patch.object(self.engine, "_finish_capture", side_effect=slow_finish):
            try:
                self.engine.request("stop")
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.wire("state-v2"), "transcribing 1 0 none")
                self.assertEqual(self.engine.snapshot()["reason"], "none")
            finally:
                release.set()
                self.until(lambda: not self.engine.operation.locked())
        self.assertEqual(len(self.calls("curl")), 1)
        self.assertEqual(self.engine.snapshot()["state"], "ready")

    def test_slow_retry_cleanup_keeps_status_and_cancel_responsive(self):
        self.engine.dispatch("start")
        raw = Path(self.engine.recording.name) / "audio.raw"
        captured = raw.read_bytes()
        output = self.engine.output
        output_fd = output.fileno()
        self.engine.recorder.kill()
        self.engine.recorder.wait()
        self.assertEqual(self.wire("state-v2"), "error 1 0 microphone")
        entered, release = threading.Event(), threading.Event()
        original = voice.os.fsync
        def slow_sync(fd):
            if fd == output_fd and not entered.is_set():
                entered.set()
                release.wait(3)
            return original(fd)
        with patch.object(voice.os, "fsync", side_effect=slow_sync):
            try:
                self.assertTrue(json.loads(self.wire("retry"))["ok"])
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.wire("state-v2"), "transcribing 1 0 none")
                self.assertTrue(json.loads(self.wire("cancel"))["ok"])
                self.assertEqual(self.wire("state-v2"), "cancelling 1 0 none")
                self.assertEqual(raw.read_bytes(), captured)
                with self.assertRaisesRegex(voice.VoiceError, "busy"):
                    self.engine.request("start")
            finally:
                release.set()
                self.until(lambda: not self.engine.operation.locked())
        self.assertEqual(self.engine.snapshot()["state"], "idle")
        self.assertFalse(raw.exists())
        self.assertTrue(output.closed)
        self.assertEqual(self.calls("curl"), [])
        self.assertEqual(self.calls("wtype"), [])
        # Cleanup completes before a fresh recording is allowed; nothing left
        # in the background can later detach its output or remove its audio.
        self.engine.request("start")
        self.until(lambda: not self.engine.operation.locked())
        self.assertEqual(self.engine.snapshot()["state"], "recording")
        self.assertIsNot(self.engine.output, output)

    def test_cancel_after_dropout_serializes_slow_flush_before_next_capture(self):
        self.engine.dispatch("start")
        raw = Path(self.engine.recording.name) / "audio.raw"
        self.engine.recorder.kill()
        self.engine.recorder.wait()
        self.assertEqual(self.wire("state-v2"), "error 1 0 microphone")
        entered, release = threading.Event(), threading.Event()
        original = self.engine._finish_capture
        def slow_finish():
            entered.set()
            release.wait(3)
            original()
        replies = []
        with patch.object(self.engine, "_finish_capture", side_effect=slow_finish):
            cancelling = threading.Thread(target=lambda: replies.append(self.engine.request("cancel")))
            cancelling.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.wire("state-v2"), "cancelling 1 0 none")
                with self.assertRaisesRegex(voice.VoiceError, "busy"):
                    self.engine.request("start")
            finally:
                release.set()
                cancelling.join(2)
        self.assertFalse(cancelling.is_alive())
        self.assertTrue(replies)
        self.assertEqual(self.engine.snapshot()["state"], "idle")
        self.assertFalse(raw.exists())
        self.assertEqual(self.calls("curl"), [])
        self.assertEqual(self.calls("wtype"), [])

    def test_no_audio_is_failure_and_cleaned(self):
        os.environ["FAKE_CAPTURE"] = "empty"
        with self.assertRaisesRegex(voice.VoiceError, "no capture data"):
            self.engine.start()
        self.assertIsNone(self.engine.recorder)
        self.assertEqual(list(self.engine.state_dir.iterdir()), [])

    def test_unavailable_or_monitor_default_does_not_capture(self):
        for source in ("missing", "speakers.monitor"):
            with self.subTest(source=source):
                os.environ["FAKE_DEFAULT"] = source
                with self.assertRaises(voice.VoiceError):
                    self.engine.start()
        self.assertEqual(self.calls("pw-cat"), [])

    def test_transcription_failures_are_errors_with_no_insertion(self):
        for mode, message in (("error", "HTTP 401.*Credential rejected"),
                              ("odd-error", "HTTP 401.*Request rejected"),
                              ("invalid", "invalid JSON"),
                              ("empty", "no text"), ("network", "transport failed.*synthetic network")):
            with self.subTest(mode=mode):
                os.environ["FAKE_HTTP"] = mode
                self.engine.start()
                with self.assertRaisesRegex(voice.VoiceError, message):
                    self.engine.stop()
                self.assertEqual(self.calls("wtype"), [])
                self.assertEqual(list(self.engine.state_dir.iterdir()), [])
                self.assertTrue(self.engine.snapshot()["audio"])
                self.assertEqual(self.engine.recorder, None)
                self.engine.discard()

    def test_error_wire_distinguishes_transport_provider_and_response_failures(self):
        for mode, status, reason in (("network", "", "upload_failed"), ("timeout", "", "timeout"),
                                     ("error", "", "provider_auth"), ("ok", "403", "provider_auth"),
                                     ("ok", "429", "rate_limited"), ("invalid", "503", "provider_unavailable"),
                                     ("ok", "400", "provider_rejected"), ("invalid", "", "invalid_response"),
                                     ("empty", "", "invalid_response")):
            with self.subTest(mode=mode, status=status):
                os.environ.update(FAKE_HTTP=mode, FAKE_STATUS=status)
                self.engine.dispatch("start")
                with self.assertRaises(voice.VoiceError) as raised:
                    self.engine.dispatch("stop")
                self.assertEqual(raised.exception.reason, reason)
                self.assertEqual(self.engine.snapshot()["reason"], reason)
                self.assertEqual(self.wire("state-v2"), "error 1 0 " + reason)
                self.assertEqual(self.wire("state"), "error 1 0")  # Existing daemon protocol unchanged.
                self.assertEqual(self.calls("wtype"), [])
                self.engine.discard()

    def test_local_credentials_and_microphone_failures_have_distinct_reasons(self):
        credential = self.engine.credential_path
        contents = credential.read_text()
        credential.unlink()
        with self.assertRaises(voice.VoiceError):
            self.engine.dispatch("start")
        self.assertEqual(self.wire("state-v2"), "error 0 0 credentials")
        credential.write_text(contents)
        credential.chmod(0o600)
        os.environ["FAKE_DEFAULT"] = "missing-microphone"
        with self.assertRaises(voice.VoiceError):
            self.engine.dispatch("start")
        self.assertEqual(self.wire("state-v2"), "error 0 0 microphone")
        self.assertEqual(self.calls("pw-cat"), [])

    def test_reason_wire_never_exposes_raw_error_or_unrecognized_reason(self):
        self.engine.set_state("error", "provider error echoes dummy-test-key", "dummy-test-key")
        self.assertEqual(self.wire("state-v2"), "error 0 0 other")
        self.assertEqual(self.engine.snapshot()["reason"], "other")
        self.engine.set_state("ready")
        self.assertEqual(self.wire("state-v2"), "ready 0 0 none")

    def test_copy_failure_preserves_text_and_reports_a_clipboard_reason(self):
        os.environ["FAKE_INSERT_EXIT"] = "1"
        self.engine.dispatch("start")
        with self.assertRaises(voice.VoiceError):
            self.engine.dispatch("stop")
        os.environ["FAKE_COPY_EXIT"] = "1"
        with self.assertRaisesRegex(voice.VoiceError, "Clipboard"):
            self.engine.dispatch("copy")
        self.assertEqual(self.wire("state-v2"), "error 1 1 clipboard_failed")
        self.assertEqual(len(self.calls("curl")), 1)

    def test_failed_insertion_never_reports_typed(self):
        os.environ["FAKE_INSERT_EXIT"] = "1"
        self.engine.start()
        with self.assertRaisesRegex(voice.VoiceError, "insertion failed"):
            self.engine.dispatch("stop")
        messages = [args[-1] for args in self.calls("notify-send")]
        self.assertFalse(any(message.startswith("Typed") for message in messages))
        self.assertEqual(self.wire("state-v2"), "error 1 1 typing_failed")

    def test_insertion_stderr_on_zero_exit_preserves_text_and_fails(self):
        os.environ["FAKE_INSERT_STDERR"] = "wl_display#1: error 2: no memory"
        self.engine.start()
        with self.assertRaisesRegex(voice.VoiceError, "no memory"):
            self.engine.dispatch("stop")
        messages = [args[-1] for args in self.calls("notify-send")]
        self.assertFalse(any(message.startswith("Typed") for message in messages))
        self.assertTrue(self.engine.snapshot()["text"])
        self.assertEqual(self.wire("state-v2"), "error 1 1 typing_failed")
        os.environ["FAKE_INSERT_STDERR"] = ""
        self.engine.dispatch("insert")
        self.assertEqual(self.engine.snapshot()["state"], "ready")
        self.assertFalse(self.engine.snapshot()["text"])

    def test_api_failure_survives_restart_and_explicit_retry_uses_saved_audio(self):
        os.environ["FAKE_HTTP"] = "error"
        self.engine.dispatch("start")
        with self.assertRaises(voice.VoiceError):
            self.engine.dispatch("stop")
        state = self.engine.snapshot()
        self.assertEqual(state["state"], "error")
        self.assertTrue(state["audio"])
        pending = Path(state["recovery_dir"])
        self.assertEqual(pending.stat().st_mode & 0o777, 0o700)
        self.assertEqual((pending / "audio.raw").stat().st_mode & 0o777, 0o600)
        self.assertEqual((pending / "audio.wav").stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(voice.VoiceError, "Resolve"):
            self.engine.start()
        recovered = voice.Dictation(self.engine.state_dir, self.engine.credential_path)
        self.addCleanup(recovered.discard)
        self.assertEqual(recovered.snapshot()["state"], "error")
        self.assertTrue(recovered.snapshot()["audio"])
        self.assertEqual(recovered.snapshot()["reason"], "saved_work")
        self.assertEqual(len(self.calls("curl")), 1)  # constructing never uploads
        os.environ["FAKE_HTTP"] = "ok"
        recovered.dispatch("retry")
        self.assertEqual(recovered.snapshot()["state"], "ready")
        self.assertFalse(pending.exists())
        self.assertEqual(len(self.calls("pw-cat")), 1)

    def test_insertion_failure_retains_text_copy_and_insert_do_not_reupload(self):
        os.environ["FAKE_INSERT_EXIT"] = "1"
        self.engine.dispatch("start")
        with self.assertRaises(voice.VoiceError):
            self.engine.dispatch("stop")
        self.assertTrue(self.engine.snapshot()["text"])
        saved = Path(self.engine.recording.name) / "transcript.txt"
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.engine.dispatch("copy")
        self.assertEqual((self.root / "clipboard").read_text(), "Synthetic fixture transcript.")
        self.assertTrue(self.engine.snapshot()["text"])
        os.environ["FAKE_INSERT_EXIT"] = "0"
        self.engine.dispatch("insert")
        self.assertEqual(self.engine.snapshot()["state"], "ready")
        self.assertFalse(self.engine.snapshot()["text"])
        self.assertEqual(len(self.calls("curl")), 1)

    def test_success_confirmation_expires_to_idle_without_polling_extending_it(self):
        self.engine.dispatch("start")
        self.engine.dispatch("stop")
        deadline = self.engine.ready_until
        self.assertIsNotNone(deadline)
        with patch.object(voice.time, "monotonic", return_value=deadline - 0.01):
            self.assertEqual(self.wire("state"), "ready 0 0")
            self.assertEqual(self.engine.snapshot()["state"], "ready")
            self.assertEqual(self.engine.ready_until, deadline)
        with patch.object(voice.time, "monotonic", return_value=deadline):
            self.assertEqual(self.wire("state"), "idle 0 0")
        self.assertIsNone(self.engine.ready_until)
        self.assertEqual(len(self.calls("wtype")), 1)

    def test_new_recording_cancels_previous_success_deadline(self):
        self.engine.set_state("ready")
        deadline = self.engine.ready_until
        self.engine.dispatch("start")
        self.assertIsNone(self.engine.ready_until)
        with patch.object(voice.time, "monotonic", return_value=deadline + 100):
            self.assertEqual(self.engine.snapshot()["state"], "recording")

    def test_copied_transcript_and_errors_keep_recovery_controls(self):
        os.environ["FAKE_INSERT_EXIT"] = "1"
        self.engine.dispatch("start")
        with self.assertRaises(voice.VoiceError):
            self.engine.dispatch("stop")
        self.assertIsNone(self.engine.ready_until)
        self.engine.dispatch("copy")
        self.assertIsNone(self.engine.ready_until)
        with patch.object(voice.time, "monotonic", return_value=time.monotonic() + 100):
            self.assertEqual(self.wire("state"), "ready 1 1")
            self.engine.set_state("error", "saved work")
            self.assertEqual(self.wire("state"), "error 1 1")

    def test_status_and_cancel_remain_responsive_during_upload(self):
        os.environ["FAKE_HTTP"] = "slow"
        self.engine.dispatch("start")
        result = json.loads(self.wire("stop"))
        self.assertTrue(result["ok"])
        self.until(lambda: (self.root / "upload-started").exists())
        self.assertEqual(self.wire("state"), "transcribing 1 0")
        self.assertEqual(json.loads(self.wire("status"))["state"], "transcribing")
        process = self.engine.process
        result = json.loads(self.wire("cancel"))
        self.assertTrue(result["ok"])
        self.until(lambda: not self.engine.operation.locked())
        self.assertEqual(self.engine.snapshot()["state"], "idle")
        self.assertIsNotNone(process.poll())
        self.assertFalse(self.engine.snapshot()["audio"])
        self.assertEqual(self.calls("wtype"), [])

    def test_confirmed_start_failure_and_busy_capture_recovery_are_truthful(self):
        self.engine.credential_path.unlink()
        self.engine.request("start")
        self.until(lambda: not self.engine.operation.locked())
        self.assertEqual(self.engine.snapshot()["state"], "error")
        self.assertFalse(self.engine.snapshot()["audio"])
        self.assertEqual(self.calls("pw-cat"), [])
        self.assertEqual(self.wire("state-v2"), "error 0 0 credentials")

    def test_recovery_does_not_make_private_storage_world_readable(self):
        bad = self.root / "public-recovery"
        bad.mkdir(mode=0o755)
        with self.assertRaisesRegex(voice.VoiceError, "0700"):
            voice.Dictation(self.root / "other-state", self.engine.credential_path, bad)

    def test_capture_can_be_recovered_after_a_normal_service_stop(self):
        self.engine.dispatch("start")
        self.engine.recorder.kill()
        self.engine.recorder.wait()
        self.engine.shutting_down = True
        self.engine.cancel_event.set()
        self.assertEqual(self.engine.snapshot()["state"], "recording")
        self.engine.finish_capture()
        recovered = voice.Dictation(self.engine.state_dir, self.engine.credential_path)
        self.addCleanup(recovered.discard)
        self.assertTrue(recovered.snapshot()["audio"])
        self.assertEqual(recovered.snapshot()["state"], "error")
        self.assertEqual(self.calls("curl"), [])

    def test_busy_capture_cannot_be_relabelled_by_a_recovery_action(self):
        self.engine.dispatch("start")
        for action in ("retry", "insert", "copy"):
            with self.assertRaisesRegex(voice.VoiceError, "Stop or Cancel"):
                self.engine.request(action)
        self.assertEqual(self.engine.snapshot()["state"], "recording")

    def test_unicode_saved_text_can_be_copied_without_another_upload(self):
        os.environ["FAKE_INSERT_EXIT"] = "1"
        self.engine.dispatch("start")
        with self.assertRaises(voice.VoiceError):
            self.engine.dispatch("stop")
        transcript = "Canción — Björk — 日本語 " * 1000
        (Path(self.engine.recording.name) / "transcript.txt").write_text(transcript)
        shown = json.loads(self.wire("show"))
        self.assertEqual(shown["transcript"], transcript)
        self.engine.dispatch("copy")
        self.assertEqual((self.root / "clipboard").read_text(), transcript)
        self.assertEqual(len(self.calls("curl")), 1)

    def test_interrupted_wav_conversion_never_commits_a_partial_final_file(self):
        pending = self.engine.recovery_dir / "pending"
        pending.mkdir(mode=0o700)
        self.engine.recording = voice.SavedRecording(pending)
        data = b"\x00\x10" * 64000
        (pending / "audio.raw").write_bytes(data)
        with patch.object(self.engine, "check_cancelled", side_effect=[None, voice.Cancelled("shutdown")]):
            with self.assertRaises(voice.Cancelled):
                self.engine.saved_wav()
        self.assertFalse((pending / "audio.wav").exists())
        self.assertEqual((pending / "audio.raw").read_bytes(), data)
        recovered = voice.Dictation(self.engine.state_dir, self.engine.credential_path)
        self.addCleanup(recovered.discard)
        self.assertEqual(recovered.saved_wav().stat().st_size, len(data) + 44)

    def test_interrupted_transcript_write_never_becomes_a_recoverable_partial_text(self):
        self.engine.dispatch("start")
        self.engine.finish_capture()
        self.engine.saved_wav()
        with patch.object(self.engine, "transcribe", return_value="Complete transcript"), patch.object(voice.os, "fsync", side_effect=OSError("synthetic crash")):
            with self.assertRaises(OSError):
                self.engine.dispatch("retry")
        pending = Path(self.engine.recording.name)
        self.assertFalse((pending / "transcript.txt").exists())
        self.assertEqual(self.wire("state-v2"), "error 1 0 storage")
        recovered = voice.Dictation(self.engine.state_dir, self.engine.credential_path)
        self.addCleanup(recovered.discard)
        self.assertFalse(recovered.snapshot()["text"])
        inserted = []
        with patch.object(recovered, "transcribe", return_value="Complete transcript"), patch.object(recovered, "insert", side_effect=inserted.append):
            recovered.retry()
        self.assertEqual(inserted, ["Complete transcript"])

    def test_changed_focus_retains_text_and_explicit_insert_targets_current_window(self):
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = "synthetic-session"
        active = self.root / "active-window.json"
        active.write_text(json.dumps({"address": "0x100", "pid": 100, "title": "Private title never stored"}))
        self.engine.dispatch("start")
        origin_path = Path(self.engine.recording.name) / "focus.json"
        self.assertEqual(origin_path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("Private title", origin_path.read_text())
        active.write_text(json.dumps({"address": "0x200", "pid": 100}))
        with self.assertRaisesRegex(voice.VoiceError, "Focused window changed"):
            self.engine.dispatch("stop")
        self.assertEqual(self.calls("wtype"), [])
        self.assertEqual(self.engine.snapshot()["state"], "error")
        self.assertTrue(self.engine.snapshot()["text"])
        self.assertEqual(self.wire("state-v2"), "error 1 1 window_changed")
        # Retry does not re-upload saved text or silently retarget insertion.
        with self.assertRaisesRegex(voice.VoiceError, "Focused window changed"):
            self.engine.dispatch("retry")
        self.assertEqual(len(self.calls("curl")), 1)
        self.assertEqual(self.calls("wtype"), [])
        self.engine.dispatch("insert")
        self.assertEqual(self.calls("wtype"), [["--", "Synthetic fixture transcript."]])
        self.assertFalse(self.engine.snapshot()["text"])

    def test_same_stable_window_id_allows_automatic_insertion_despite_title_change(self):
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = "synthetic-session"
        active = self.root / "active-window.json"
        active.write_text(json.dumps({"stableId": 7, "address": "0x100", "pid": 100, "title": "Before"}))
        self.engine.dispatch("start")
        active.write_text(json.dumps({"stableId": 7, "address": "0x100", "pid": 100, "title": "After"}))
        self.engine.dispatch("stop")
        self.assertEqual(len(self.calls("wtype")), 1)
        self.assertEqual(self.engine.snapshot()["state"], "ready")

    def test_unobservable_original_hyprland_focus_requires_explicit_recovery(self):
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = "synthetic-session"
        # The fake activewindow is empty; a missing origin cannot prove a target.
        self.engine.dispatch("start")
        with self.assertRaisesRegex(voice.VoiceError, "cannot be confirmed"):
            self.engine.dispatch("stop")
        self.assertEqual(self.calls("wtype"), [])
        self.assertTrue(self.engine.snapshot()["text"])
        self.assertEqual(self.wire("state-v2"), "error 1 1 focus_unavailable")


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.address = "\0dfr-voice-test-" + str(os.getpid()) + "-" + str(time.monotonic_ns())
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.address)
        self.server.listen(2)
        self.addCleanup(self.server.close)
        self.actions = []
        self.receiver = voice.Receiver(self.actions.append, self.address)
        self.notifications = patch.object(voice, "notify")
        self.notifications.start()
        self.addCleanup(self.notifications.stop)

    def accept_one(self):
        connection, _ = self.server.accept()
        self.receiver.handle(connection)

    def exchange(self, action):
        worker = threading.Thread(target=self.accept_one)
        worker.start()
        try:
            client.request(action, os.getuid(), self.address)
        finally:
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())

    def test_real_socket_routes_only_three_actions(self):
        for action in ("start", "stop", "cancel"):
            self.exchange(action)
        self.assertEqual(self.actions, ["start", "stop", "cancel"])

    @unittest.skipIf(os.getuid() == 0, "Run as an unprivileged desktop user")
    def test_non_root_child_without_session_environment_reaches_receiver(self):
        worker = threading.Thread(target=self.accept_one)
        worker.start()
        code = """import importlib.machinery, importlib.util, os, sys
assert os.getuid() != 0
assert 'XDG_RUNTIME_DIR' not in os.environ and 'WAYLAND_DISPLAY' not in os.environ
loader = importlib.machinery.SourceFileLoader('client', sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
client = importlib.util.module_from_spec(spec)
loader.exec_module(client)
client.request('start', os.getuid(), '\\0' + sys.argv[2])
"""
        try:
            result = subprocess.run(
                ["/usr/bin/python3", "-B", "-c", code,
                 str(Path(__file__).parent / "voice-dictate-user"), self.address[1:]],
                env={"PATH": "/usr/bin"}, capture_output=True, text=True, timeout=5)
        finally:
            worker.join(timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.actions, ["start"])
        self.assertFalse(worker.is_alive())

    def test_peer_uid_is_enforced(self):
        self.receiver.allowed_uids = {os.getuid() + 1}
        # The receiver rejects on SO_PEERCRED before reading the request, so the
        # kernel may tear the socket down (EPIPE/ECONNRESET) before the client
        # reads the JSON error; either observable proves the rejection.
        with self.assertRaisesRegex(
                (ValueError, OSError), "not permitted|reset|Broken pipe"):
            self.exchange("start")
        self.assertEqual(self.actions, [])

    def test_shell_payload_is_rejected_on_wire(self):
        worker = threading.Thread(target=self.accept_one)
        worker.start()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.connect(self.address)
            connection.sendall(b"start; touch /tmp/unsafe")
            connection.shutdown(socket.SHUT_WR)
            result = json.loads(connection.recv(4096))
        worker.join(timeout=3)
        self.assertFalse(result["ok"])
        self.assertEqual(self.actions, [])

    def test_busy_returns_error_without_delayed_action(self):
        self.receiver.lock.acquire()
        try:
            with self.assertRaisesRegex(ValueError, "busy"):
                self.exchange("start")
        finally:
            self.receiver.lock.release()
        self.assertEqual(self.actions, [])

    def test_handler_failure_reaches_client(self):
        def failing(_):
            raise voice.VoiceError("Transcription failed (HTTP 401)")
        self.receiver.handler = failing
        with self.assertRaisesRegex(ValueError, "HTTP 401"):
            self.exchange("stop")

    def test_client_cli_rejects_arbitrary_commands_before_connect(self):
        result = subprocess.run(["/usr/bin/python3", str(Path(__file__).parent / "voice-dictate-user"),
                                 "start;echo unsafe"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid choice", result.stderr)


class LevelFeedTests(unittest.TestCase):
    """The passive capture-level reader: synthetic PCM, no microphone."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.feed = voice.LevelFeed()

    def tearDown(self):
        self.feed.stop()
        self.temporary.cleanup()

    def capture(self, chunk):
        with (self.root / "audio.raw").open("ab") as raw:
            raw.write(chunk)
        return self.root / "audio.raw"

    def test_no_active_recording_reports_idle(self):
        self.assertIsNone(self.feed.level_now())
        self.feed.start(self.capture(b"\x00\x10" * 10))
        self.feed.stop()
        self.assertIsNone(self.feed.level_now())
        self.feed.start(self.root / "never-created.raw")
        self.assertIsNone(self.feed.level_now())

    def test_levels_follow_capture_peaks_of_new_samples_only(self):
        self.feed.start(self.capture(b""))
        full = struct.pack("<h", 32767) * 4 + struct.pack("<h", -32767) * 4
        self.capture(full)
        self.assertEqual(self.feed.level_now(), 100)
        # The loud chunk is consumed; appended silence reads as silence.
        self.capture(b"\x00\x00" * 8)
        self.assertEqual(self.feed.level_now(), 0)
        quarter = struct.pack("<h", 8192) + struct.pack("<h", -8192)
        self.capture(quarter)
        self.assertEqual(self.feed.level_now(), 40)
        # A lone trailing byte waits for its pair instead of shifting samples.
        self.capture(b"\x10")
        self.assertEqual(self.feed.level_now(), 40)
        self.capture(b"\x00")
        self.assertEqual(self.feed.level_now(), 0)

    def test_stalled_capture_reports_silence_not_a_frozen_bar(self):
        self.feed.start(self.capture(b""))
        self.capture(struct.pack("<h", 20000) * 4)
        self.assertEqual(self.feed.level_now(), 97)
        self.feed.grown = time.monotonic() - 3.0
        self.assertEqual(self.feed.level_now(), 0)


class LevelServerTests(unittest.TestCase):
    """The level endpoint beside the action receiver: real AF_UNIX only."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.address = "\0dfr-voice-level-test-" + str(os.getpid()) + "-" + str(time.monotonic_ns())
        self.feed = voice.LevelFeed()
        self.server = threading.Thread(
            target=voice.serve_levels,
            args=(self.feed, self.address, {os.getuid(), 65534}),
            daemon=True,
        )
        self.server.start()

    def tearDown(self):
        self.feed.stop()
        self.temporary.cleanup()

    def request_level(self, payload=b"get"):
        for _ in range(100):
            try:
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                connection.settimeout(5)
                connection.connect(self.address)
                break
            except OSError:
                connection.close()
                time.sleep(0.02)
        else:
            raise AssertionError("level receiver never came up")
        with connection:
            _, uid, _ = struct.unpack(
                "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            self.assertEqual(uid, os.getuid())
            connection.sendall(payload)
            connection.shutdown(socket.SHUT_WR)
            return connection.recv(64).decode("ascii")

    def test_serves_idle_levels_and_rejects_other_requests(self):
        self.assertEqual(self.request_level(), "idle")
        path = self.root / "audio.raw"
        path.write_bytes(struct.pack("<h", 32767) * 8)
        self.feed.start(path)
        self.assertEqual(self.request_level(), "ok 100")
        self.assertEqual(self.request_level(b"set 5"), "error")
        self.feed.stop()
        self.assertEqual(self.request_level(), "idle")

    def test_peer_uid_is_enforced(self):
        address = self.address + "-strict"
        feed = voice.LevelFeed()
        threading.Thread(
            target=voice.serve_levels, args=(feed, address, {os.getuid() + 1}), daemon=True
        ).start()
        for _ in range(100):
            try:
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                connection.settimeout(5)
                connection.connect(address)
                break
            except OSError:
                connection.close()
                time.sleep(0.02)
        else:
            raise AssertionError("level receiver never came up")
        with connection:
            connection.sendall(b"get")
            connection.shutdown(socket.SHUT_WR)
            self.assertEqual(connection.recv(64).decode("ascii"), "error")


if __name__ == "__main__":
    unittest.main()
