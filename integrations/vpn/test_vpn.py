"""Synthetic kernel/systemd data and isolated sockets; no routing changes."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
import unittest

loader = importlib.machinery.SourceFileLoader('vpn', str(Path(__file__).with_name('dfr-vpn')))
spec = importlib.util.spec_from_loader(loader.name, loader)
vpn = importlib.util.module_from_spec(spec)
loader.exec_module(vpn)


class Probe:
    def __init__(self):
        self.job = 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nResult=success\n'
        self.links = [{'flags': ['UP']}]
        self.routes = [{'dst': 'default', 'table': '51820'}]
        self.rules = [{'src': 'all', 'table': 'main'},
                      {'src': 'all', 'table': '51820', 'fwmark': '0xca6c', 'not': None}]
        self.lookup = [{'dst': vpn.ROUTE_PROBE_ADDRESS, 'dev': 'wg0', 'table': '51820', 'flags': []}]
        self.calls = []
    def __call__(self, args):
        self.calls.append(args)
        if args[0] == 'systemctl':
            value = self.job
        elif 'link' in args:
            value = json.dumps(self.links)
        elif 'get' in args:
            value = json.dumps(self.lookup)
        elif 'route' in args:
            value = json.dumps(self.routes)
        else:
            value = json.dumps(self.rules)
        return subprocess.CompletedProcess(args, 0, value, '')


class ProbeTests(unittest.TestCase):
    def test_full_requires_active_default_route_and_matching_policy(self):
        probe = Probe()
        self.assertEqual(vpn.observe(probe), 'full')
        probe.rules.pop()
        self.assertEqual(vpn.observe(probe), 'unknown')
        probe.rules.append({'table': '51820', 'src': 'all', 'fwmark': '123'})
        self.assertEqual(vpn.observe(probe), 'unknown')
        self.assertTrue(all(call[0] in ('ip', 'systemctl') for call in probe.calls))
        self.assertFalse(any('start' in call or 'restart' in call for call in probe.calls))

    def test_cluster_requires_all_cluster_routes(self):
        probe = Probe()
        probe.routes = [{'dst': dst} for dst in vpn.CLUSTER_ROUTES]
        self.assertEqual(vpn.observe(probe), 'cluster')
        self.assertFalse(any('get' in call for call in probe.calls))
        probe.routes.pop()
        self.assertEqual(vpn.observe(probe), 'unknown')

    def test_switching_and_failed_job_override_stale_working_route(self):
        probe = Probe()
        probe.job = 'LoadState=loaded\nActiveState=activating\nResult=success\n'
        self.assertEqual(vpn.observe(probe), 'switching')
        self.assertEqual(len(probe.calls), 1)
        probe.job = 'LoadState=loaded\nActiveState=failed\nResult=exit-code\n'
        self.assertEqual(vpn.observe(probe), 'error')

    def test_down_missing_and_malformed_inputs_never_claim_working_mode(self):
        probe = Probe()
        probe.links = [{'flags': []}]
        self.assertEqual(vpn.observe(probe), 'off')
        probe.links = {'unexpected': True}
        self.assertEqual(vpn.observe(probe), 'unavailable')
        def missing(args):
            if args[0] == 'systemctl':
                return Probe()(args)
            return subprocess.CompletedProcess(args, 1, '', 'Device "wg0" does not exist.')
        self.assertEqual(vpn.observe(missing), 'off')
        def timeout(_):
            raise subprocess.TimeoutExpired('synthetic', 1)
        self.assertEqual(vpn.observe(timeout), 'unavailable')

    def test_route_flags_and_restricted_rules_do_not_count_as_default_tunnel(self):
        probe = Probe()
        probe.routes[0]['flags'] = ['linkdown']
        self.assertEqual(vpn.observe(probe), 'unknown')
        probe.routes[0].pop('flags')
        probe.rules[-1]['src'] = '10.0.0.0/8'
        self.assertEqual(vpn.observe(probe), 'unknown')

    def test_shadowed_or_suppressed_default_cannot_claim_full_mode(self):
        for rules in (
                [{'priority': 100, 'src': 'all', 'table': 'main'},
                 {'priority': 200, 'src': 'all', 'table': '51820'}],
                [{'priority': 100, 'src': 'all', 'table': '51820', 'suppress_prefixlen': 0}]):
            with self.subTest(rules=rules):
                probe = Probe()
                probe.rules = rules
                probe.lookup = [{'dst': vpn.ROUTE_PROBE_ADDRESS, 'dev': 'wlan0', 'flags': []}]
                self.assertEqual(vpn.observe(probe), 'unknown')
                self.assertEqual(probe.calls[-1], ['ip', '-j', '-4', 'route', 'get', '203.0.113.1'])

    def test_malformed_or_failed_kernel_lookup_is_unavailable(self):
        for lookup in ({'dev': 'wg0'}, [], [None], [{}, {}], [{}],
                       [{'dev': 42}], [{'dev': 'wg0', 'flags': None}],
                       [{'dev': 'wg0', 'flags': [42]}]):
            with self.subTest(lookup=lookup):
                probe = Probe()
                probe.lookup = lookup
                self.assertEqual(vpn.observe(probe), 'unavailable')
        probe = Probe()
        def failed(args):
            if 'get' in args:
                return subprocess.CompletedProcess(args, 1, '', 'synthetic lookup failure')
            return probe(args)
        self.assertEqual(vpn.observe(failed), 'unavailable')
        def malformed(args):
            if 'get' in args:
                return subprocess.CompletedProcess(args, 0, '{invalid', '')
            return probe(args)
        self.assertEqual(vpn.observe(malformed), 'unavailable')

    def test_down_or_rejecting_selected_route_never_claims_full(self):
        for changes in ({'flags': ['linkdown']}, {'type': 'unreachable'}, {'type': 'blackhole'}):
            with self.subTest(changes=changes):
                probe = Probe()
                probe.lookup[0].update(changes)
                self.assertEqual(vpn.observe(probe), 'unknown')


class ReceiverTests(unittest.TestCase):
    def until(self, predicate):
        deadline = time.monotonic() + 1
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(predicate())

    def exchange(self, payload, allowed=None):
        class FakeStatus:
            calls = 0
            def get(self, refresh=False):
                self.calls += 1
                return 'checking' if refresh else 'full'
        status = FakeStatus()
        server, client = socket.socketpair()
        worker = threading.Thread(target=vpn.handle,
                                  args=(server, status, {os.getuid()} if allowed is None else allowed))
        worker.start()
        with client:
            client.settimeout(2)
            try:
                client.sendall(payload)
                client.shutdown(socket.SHUT_WR)
                result = client.recv(64)
            except (BrokenPipeError, ConnectionResetError):
                result = b''
        worker.join(2)
        self.assertFalse(worker.is_alive())
        return result, status.calls

    def test_only_read_query_is_allowed(self):
        self.assertEqual(self.exchange(b'get'), (b'full', 1))
        self.assertEqual(self.exchange(b'refresh'), (b'checking', 1))
        for payload in (b'toggle', b'get;sh', b'get extra', b'refresh extra', b'refresh;sh', b''):
            self.assertEqual(self.exchange(payload), (b'unavailable', 0))

    def test_untrusted_uid_cannot_read_or_request_any_action(self):
        self.assertEqual(self.exchange(b'get', {os.getuid() + 1}), (b'', 0))
        self.assertEqual(self.exchange(b'refresh', {os.getuid() + 1}), (b'', 0))

    def test_cached_read_is_responsive_while_probe_is_blocked(self):
        entered, release = threading.Event(), threading.Event()
        def probe():
            entered.set()
            release.wait(2)
            return 'cluster'
        status = vpn.Status(probe)
        try:
            self.assertFalse(entered.wait(0.03))  # Idle helper performs no probes.
            self.assertEqual(status.get(), 'checking')
            self.assertTrue(entered.wait(1))
            begin = time.monotonic()
            self.assertEqual(status.get(), 'checking')
            self.assertLess(time.monotonic() - begin, 0.1)
            release.set()
            deadline = time.monotonic() + 1
            while status.get() != 'cluster' and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(status.get(), 'cluster')
        finally:
            release.set()
            status.stop()
            status.worker.join(2)
        self.assertFalse(status.worker.is_alive())

    def test_old_cached_mode_expires_while_a_new_probe_is_blocked(self):
        clock, calls = [100.0], []
        blocked, release = threading.Event(), threading.Event()
        def observer():
            calls.append(clock[0])
            if len(calls) > 1:
                blocked.set()
                release.wait(2)
            return 'full'
        status = vpn.Status(observer, clock=lambda: clock[0])
        try:
            status.get()
            self.until(lambda: status.checked is not None)
            self.assertEqual(status.get(), 'full')
            clock[0] += vpn.POLL_SECONDS
            status.get()
            self.assertTrue(blocked.wait(1))
            # Continuous demand keeps this in one epoch while an observation
            # is blocked; the old successful cache still expires after six s.
            for _ in range(3):
                clock[0] += 2
                result = status.get()
            self.assertEqual(result, 'unavailable')
            self.assertEqual(status.get(), 'unavailable')
            self.assertEqual(status.get(), 'unavailable')
        finally:
            release.set()
            status.stop()
            status.worker.join(2)
        self.assertFalse(status.worker.is_alive())

    def test_reopening_after_idle_cannot_return_a_recent_cached_mode(self):
        clock, calls = [100.0], []
        entered, release = threading.Event(), threading.Event()
        def observer():
            calls.append(clock[0])
            if len(calls) > 1:
                entered.set()
                release.wait(2)
                return 'cluster'
            return 'full'
        status = vpn.Status(observer, clock=lambda: clock[0])
        try:
            self.assertEqual(status.get(), 'checking')
            self.until(lambda: status.checked is not None)
            self.assertEqual(status.get(), 'full')
            clock[0] += vpn.IDLE_SECONDS + 0.1  # Cache is younger than six s.
            self.assertEqual(status.get(), 'checking')
            self.assertIsNone(status.checked)
            self.assertTrue(entered.wait(1))
            self.assertEqual(status.get(), 'checking')
            release.set()
            self.until(lambda: status.checked is not None)
            self.assertEqual(status.get(), 'cluster')
        finally:
            release.set()
            status.stop()
            status.worker.join(2)

    def test_quick_refresh_invalidates_cache_without_exceeding_one_probe_per_second(self):
        clock, calls = [100.0], []
        def observer():
            calls.append(clock[0])
            return 'full' if len(calls) == 1 else 'cluster'
        status = vpn.Status(observer, clock=lambda: clock[0])
        try:
            status.get()
            self.until(lambda: status.checked is not None)
            clock[0] += 0.1
            for _ in range(30):
                self.assertEqual(status.get(refresh=True), 'checking')
            self.assertIsNone(status.checked)
            self.assertEqual(len(calls), 1)
            clock[0] = 101.0
            status.get()
            self.until(lambda: status.checked is not None)
            self.assertEqual(status.get(), 'cluster')
            self.assertEqual(calls, [100.0, 101.0])
        finally:
            status.stop()
            status.worker.join(2)

    def test_previous_demand_probe_cannot_publish_into_resumed_epoch(self):
        clock, calls = [100.0], []
        first, second = threading.Event(), threading.Event()
        release_first, release_second = threading.Event(), threading.Event()
        def observer():
            calls.append(clock[0])
            if len(calls) == 1:
                first.set()
                release_first.wait(2)
                return 'full'
            second.set()
            release_second.wait(2)
            return 'cluster'
        status = vpn.Status(observer, clock=lambda: clock[0])
        try:
            self.assertEqual(status.get(), 'checking')
            self.assertTrue(first.wait(1))
            clock[0] += vpn.IDLE_SECONDS + 0.1
            self.assertEqual(status.get(), 'checking')
            release_first.set()
            self.assertTrue(second.wait(1))
            self.assertIsNone(status.checked)  # Stale result did not timestamp this epoch.
            self.assertEqual(status.get(), 'checking')
            release_second.set()
            self.until(lambda: status.checked is not None)
            self.assertEqual(status.get(), 'cluster')
        finally:
            release_first.set()
            release_second.set()
            status.stop()
            status.worker.join(2)

    def test_refresh_discards_a_probe_even_during_a_quick_reopen(self):
        clock, calls = [100.0], []
        first, second = threading.Event(), threading.Event()
        release_first, release_second = threading.Event(), threading.Event()
        def observer():
            calls.append(clock[0])
            if len(calls) == 1:
                first.set()
                release_first.wait(2)
                return 'full'
            second.set()
            release_second.wait(2)
            return 'cluster'
        status = vpn.Status(observer, clock=lambda: clock[0])
        try:
            status.get()
            self.assertTrue(first.wait(1))
            clock[0] += 0.1
            self.assertEqual(status.get(refresh=True), 'checking')
            release_first.set()
            # The obsolete probe neither publishes nor removes the throttle.
            time.sleep(0.02)
            self.assertIsNone(status.checked)
            self.assertEqual(len(calls), 1)
            clock[0] = 101.0
            self.assertEqual(status.get(), 'checking')
            self.assertTrue(second.wait(1))
            self.assertIsNone(status.checked)
            release_second.set()
            self.until(lambda: status.checked is not None)
            self.assertEqual(status.get(), 'cluster')
            self.assertEqual(calls, [100.0, 101.0])
        finally:
            release_first.set()
            release_second.set()
            status.stop()
            status.worker.join(2)

    def test_inactive_cache_sleeps_and_fresh_polls_resume_bounded_probes(self):
        clock, calls = [100.0], []
        def observer():
            calls.append(clock[0])
            return 'cluster'
        status = vpn.Status(observer, clock=lambda: clock[0])
        try:
            status.get()
            self.until(lambda: status.checked is not None)
            for _ in range(30):
                status.get()
            self.assertEqual(len(calls), 1)  # Cached reads cannot force extra probes.
            clock[0] += vpn.IDLE_SECONDS + 1
            with status.condition:
                status.condition.notify_all()
            time.sleep(0.03)
            self.assertEqual(len(calls), 1)
            clock[0] += vpn.IDLE_SECONDS + 1
            with status.condition:
                status.condition.notify_all()
            time.sleep(0.03)
            self.assertEqual(len(calls), 1)
            status.get()
            self.until(lambda: len(calls) == 2)
        finally:
            status.stop()
            status.worker.join(2)
        self.assertFalse(status.worker.is_alive())


if __name__ == '__main__':
    unittest.main()
