"""Fleet mode end to end with a fake MQTT client and a fake apt: connection, status, updates."""

import json
import os
import ssl
import tempfile
import time
import types
import unittest
from unittest import mock

import support
from test_config import FLEET

gd = support.go_deploy()
SERIAL = "D1AE-B001-B001-A001"
BASE = "gocontroll/" + SERIAL


def dpkg_status(version, status="install ok installed"):
    if version is None:
        return "Package: base-files\nStatus: install ok installed\nVersion: 13\n"
    return ("Package: base-files\nStatus: install ok installed\nVersion: 13\n\n"
            "Package: gocontroll-application\nStatus: %s\nVersion: %s\n" % (status, version))


class FakeApt:
    """Stands in for gd.Apt; a successful install writes the version into the dpkg status file."""

    def __init__(self, status_file, update=None, download=True, install=True, depends=False, others=None):
        self.status_file = status_file
        self.depends_result = depends
        self.others_result = others
        self.download_output = "E: Failed to fetch https://x  Could not resolve 'x'"
        self.on_download = None
        self.update_result = update
        self.download_result = download
        self.install_results = list(install) if isinstance(install, list) else [install]
        self.calls = []

    def update(self):
        self.calls.append(("update",))
        return self.update_result

    def depends(self, version):
        return self.depends_result

    def update_others(self):
        self.calls.append(("update_others",))
        return self.others_result

    def download(self, version, allow_downgrades, reinstall):
        self.calls.append(("download", version, allow_downgrades, reinstall))
        if self.on_download:
            self.on_download()
        return (True, "") if self.download_result else (False, self.download_output)

    def install(self, version, allow_downgrades=False, no_download=False, reinstall=False):
        self.calls.append(("install", version, allow_downgrades, no_download, reinstall))
        ok = self.install_results.pop(0) if len(self.install_results) > 1 else self.install_results[0]
        if ok == "half":
            with open(self.status_file, "w", newline="\n") as f:
                f.write(dpkg_status(version, "install ok half-configured"))
            return False, "dpkg: error processing package gocontroll-application (--configure)"
        if ok:
            with open(self.status_file, "w", newline="\n") as f:
                f.write(dpkg_status(gd.deb_version(version)))
            return True, "Setting up gocontroll-application (%s) ..." % version
        return False, "E: Version '%s' for 'gocontroll-application' was not found" % version


def command(version="1.2.3", install="now", req="m-0123456789abcdef"):
    return {"version": version, "install": install, "req": req}


class FleetTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.status_file = os.path.join(d, "status")
        self.ota = os.path.join(d, "state", "ota.json")
        self.pending = os.path.join(d, "state", "pending.json")
        self.set_installed("1.0.0")
        patches = [
            mock.patch.object(gd, "OTA_FILE", self.ota),
            mock.patch.object(gd, "PENDING_FILE", self.pending),
            mock.patch.object(gd, "DPKG_STATUS_FILE", self.status_file),
            mock.patch.object(gd, "APP_SHARE_DIR", os.path.join(d, "share")),
            mock.patch.object(gd, "MODULES_FILE", os.path.join(d, "modules.json")),
            mock.patch.object(gd, "OS_RELEASE_FILE", os.path.join(d, "os-release")),
            mock.patch.object(gd, "DEVICETREE_DIR", os.path.join(d, "dt")),
            mock.patch.object(gd, "read_ipv4", return_value="192.168.1.13"),
            mock.patch.object(gd.subprocess, "run", return_value=mock.Mock(returncode=3, stderr=b"")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        parser = gd.new_config_parser()
        parser.read_string(FLEET)
        self.cfg = gd.parse_config(parser)
        self.apt = FakeApt(self.status_file)
        self.agent = gd.FleetAgent(self.cfg, apt=self.apt)
        self.client = self.agent.client
        self.agent._connected.set()

    def tearDown(self):
        self.tmp.cleanup()

    def set_installed(self, version, status="install ok installed"):
        with open(self.status_file, "w", newline="\n") as f:
            f.write(dpkg_status(version, status))

    def statuses(self):
        return [json.loads(p) for t, p, q, r in self.client.published if t == BASE + "/status/update"]

    def ota_states(self):
        return [(s["ota"]["state"], s["ota"]["reason"]) for s in self.statuses() if s["ota"]]

    def saved_ota(self):
        with open(self.ota) as f:
            return json.load(f)

    def drain(self):
        """What the main loop does with the queued status requests."""
        while not self.agent._status_requests.empty():
            req, ota = self.agent._status_requests.get_nowait()
            self.agent.publish_status(req=req, ota=ota)


class ConnectionTests(FleetTestCase):
    def test_client(self):
        self.assertEqual(self.client.client_id, SERIAL)
        self.assertEqual(self.client.credentials, (SERIAL, "0123456789abcdef0123456789abcdef"))
        self.assertEqual(self.client.will, (BASE + "/status/online", '{"online":false}', 1, True))
        ctx = self.client.tls_context
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_paho_2_keeps_the_1x_callbacks(self):
        with mock.patch.object(gd.mqtt, "CallbackAPIVersion", types.SimpleNamespace(VERSION1="v1"),
                               create=True):
            client = gd.new_mqtt_client(SERIAL)
        self.assertEqual(client.kwargs, {"callback_api_version": "v1"})
        self.assertEqual((client.client_id, client.clean_session, client.protocol), (SERIAL, True, 4))

    def test_connect(self):
        self.agent._connected.clear()
        self.agent._on_connect(self.client, None, {}, 0)
        self.assertEqual(self.client.published[0], (BASE + "/status/online", '{"online":true}', 1, True))
        self.assertEqual(self.client.subscribed, [[(BASE + "/cmd/update", 1), (BASE + "/cmd/ping", 1),
                                                   (BASE + "/cmd/cancel", 1), (BASE + "/cmd/tunnel", 1)]])
        self.assertTrue(self.agent._connected.is_set())
        self.drain()
        topic, payload, qos, retain = self.client.published[-1]
        self.assertEqual((topic, qos, retain), (BASE + "/status/update", 1, False))
        status = json.loads(payload)
        self.assertEqual((status["platform"], status["app_id"], status["version"], status["agent"], status["ip"]),
                         ("linux", "GS-QNE46V94", "1.0.0", "1.8.0", "192.168.1.13"))
        self.assertIsNone(status["ota"])
        self.assertNotIn("req", status)

    def test_refused_connection_publishes_nothing(self):
        self.agent._connected.clear()
        self.agent._on_connect(self.client, None, {}, 5)
        self.assertEqual(self.client.published, [])
        self.assertFalse(self.agent._connected.is_set())

    def test_disconnect_stops_status(self):
        self.agent._on_disconnect(self.client, None, 1)
        self.assertFalse(self.agent.publish_status())
        self.assertEqual(self.client.published, [])

    def test_ping_answers_with_its_req(self):
        self.agent._on_message(self.client, None, support.FakeMessage(BASE + "/cmd/ping", '{"req":"p-00ff"}'))
        self.drain()
        self.assertEqual(self.statuses()[-1]["req"], "p-00ff")
        self.agent._on_message(self.client, None, support.FakeMessage(BASE + "/cmd/ping", "{}"))
        self.drain()
        self.assertNotIn("req", self.statuses()[-1])

    def test_shutdown_says_offline(self):
        self.agent._shutdown()
        self.assertEqual(self.client.published[-1], (BASE + "/status/online", '{"online":false}', 1, True))

    def test_status_is_never_retained(self):
        self.agent.publish_status()
        self.agent.do_update(command())
        self.assertTrue(self.client.published)
        for topic, _payload, _qos, retain in self.client.published:
            if topic == BASE + "/status/update":
                self.assertFalse(retain)


class UpdateTests(FleetTestCase):
    def test_now(self):
        self.agent.do_update(command())
        self.assertEqual(self.ota_states(), [("downloading", None), ("flashing", None), ("done", None)])
        self.assertEqual(self.apt.calls, [("update",), ("download", "1.2.3", False, False),
                                          ("install", "1.2.3", False, False, False)])
        self.assertEqual(self.saved_ota(), {"target": "application", "state": "done", "version": "1.2.3",
                                            "req": "m-0123456789abcdef", "install": "now", "reason": None})
        self.assertEqual(self.statuses()[-1]["version"], "1.2.3")

    def test_now_may_go_back(self):
        self.set_installed("2.0.0")
        self.agent.do_update(command())
        self.assertIn(("download", "1.2.3", True, False), self.apt.calls)
        self.assertIn(("install", "1.2.3", True, False, False), self.apt.calls)
        self.assertEqual(self.saved_ota()["state"], "done")

    def test_same_version_is_reinstalled(self):
        self.set_installed("1.2.3")
        self.agent.do_update(command())
        self.assertIn(("install", "1.2.3", False, False, True), self.apt.calls)

    def test_first_install(self):
        self.set_installed(None)
        self.agent.do_update(command())
        self.assertEqual(self.saved_ota()["state"], "done")

    def test_boot_downloads_and_waits(self):
        self.agent.do_update(command(install="boot"))
        self.assertEqual(self.ota_states(), [("downloading", None), ("pending", None)])
        self.assertEqual(self.apt.calls, [("update",), ("download", "1.2.3", False, False)])
        with open(self.pending) as f:
            self.assertEqual(json.load(f), {"version": "1.2.3", "req": "m-0123456789abcdef"})

    def test_boot_refuses_a_downgrade(self):
        self.set_installed("2.0.0")
        self.agent.do_update(command(install="boot"))
        self.assertEqual(self.ota_states(), [("rejected", "downgrade")])
        self.assertEqual(self.apt.calls, [])

    def test_signature_failure(self):
        self.apt.update_result = "signature"
        self.agent.do_update(command())
        self.assertEqual(self.ota_states(), [("downloading", None), ("failed", "signature")])
        self.assertEqual(self.apt.calls, [("update",)])

    def test_download_failure(self):
        self.apt.download_result = False
        self.agent.do_update(command())
        self.assertEqual(self.ota_states()[-1], ("failed", "download"))
        self.assertNotIn("install", [c[0] for c in self.apt.calls])

    def test_install_failure_rolls_back(self):
        self.apt.install_results = ["half", True]
        self.agent.do_update(command())
        self.assertEqual(self.ota_states()[:3], [("downloading", None), ("flashing", None), ("failed", "install")])
        self.assertEqual(self.apt.calls[-1], ("install", "1.0.0", True, True, False))
        self.assertEqual(self.statuses()[-1]["version"], "1.0.0")
        self.assertEqual(self.saved_ota()["reason"], "install")
        # What installing said goes with it to the fleet (1.6.0), and stays after the rollback.
        self.assertEqual(self.saved_ota()["detail"], "dpkg: error processing package gocontroll-application (--configure)")
        self.assertEqual(self.statuses()[-1]["ota"]["detail"], "dpkg: error processing package gocontroll-application (--configure)")

    def test_install_failure_with_the_old_version_still_there(self):
        self.apt.install_results = [False]
        self.agent.do_update(command())
        self.assertEqual([c for c in self.apt.calls if c[0] == "install"], [("install", "1.2.3", False, False, False)])
        self.assertEqual(self.saved_ota()["state"], "failed")

    def test_install_failure_without_an_earlier_version(self):
        self.set_installed(None)
        self.apt.install_results = ["half"]
        self.agent.do_update(command())
        self.assertEqual(len([c for c in self.apt.calls if c[0] == "install"]), 1)

    def test_a_new_command_replaces_the_pending_one(self):
        os.makedirs(os.path.dirname(self.pending))
        with open(self.pending, "w") as f:
            json.dump({"version": "1.1.0", "req": "a-1"}, f)
        self.agent.do_update(command())
        self.assertFalse(os.path.exists(self.pending))


class CommandTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(gd, "start_thread", support.sync_start_thread)
        p.start()
        self.addCleanup(p.stop)

    def send(self, payload, retain=False):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.agent._on_message(self.client, None, support.FakeMessage(BASE + "/cmd/update", raw, retain))
        self.drain()

    def test_full_command(self):
        self.send({"apt": {"package": "gocontroll-application"}, "version": "1.2.3", "install": "now",
                   "req": "m-0123456789abcdef"})
        self.assertEqual(self.saved_ota()["state"], "done")
        self.assertFalse(self.agent._busy.locked())

    def test_invalid_is_rejected_and_kept(self):
        self.send({"download_url": "https://updates.gocontroll.tech/x", "version": "1.2.3", "sha256": "0" * 64})
        self.assertEqual(self.ota_states(), [("rejected", "invalid")])
        self.assertEqual(self.saved_ota()["reason"], "invalid")
        self.assertEqual(self.apt.calls, [])

    def test_package(self):
        self.send({"apt": {"package": "openssh-server"}, "version": "1.2.3", "install": "now", "req": "m-1"})
        self.assertEqual(self.ota_states(), [("rejected", "package")])
        self.assertEqual(self.statuses()[-1]["ota"]["req"], "m-1")

    def test_busy_is_answered_but_not_kept(self):
        self.agent._busy.acquire()
        self.send({"apt": {"package": "gocontroll-application"}, "version": "1.2.3", "install": "now",
                   "req": "m-2"})
        self.assertEqual(self.ota_states(), [("rejected", "busy")])
        self.assertFalse(os.path.exists(self.ota))
        self.assertEqual(self.apt.calls, [])

    def test_retained_command_is_ignored(self):
        self.send({"apt": {"package": "gocontroll-application"}, "version": "1.2.3", "install": "now",
                   "req": "m-3"}, retain=True)
        self.assertEqual(self.client.published, [])
        self.assertEqual(self.apt.calls, [])

    def test_too_large(self):
        self.send(b"{" + b" " * (gd.MAX_MESSAGE_BYTES + 1) + b"}")
        self.assertEqual(self.client.published, [])


class PendingTests(FleetTestCase):
    def write_pending(self, version="1.2.3", req="m-0123456789abcdef"):
        os.makedirs(os.path.dirname(self.pending), exist_ok=True)
        with open(self.pending, "w") as f:
            json.dump({"version": version, "req": req}, f)

    def test_installs_from_the_cache_at_start(self):
        self.write_pending()
        self.agent.install_pending(wait=0, grace=0)
        self.assertEqual(self.apt.calls, [("install", "1.2.3", False, True, False)])
        self.assertEqual(self.ota_states(), [("flashing", None), ("done", None)])
        self.assertEqual(self.saved_ota()["install"], "boot")
        self.assertFalse(os.path.exists(self.pending))

    def test_without_a_broker_after_the_wait(self):
        self.agent._connected.clear()
        self.write_pending()
        self.agent.install_pending(wait=0, grace=0)
        self.assertEqual(self.apt.calls, [("install", "1.2.3", False, True, False)])
        self.assertEqual(self.saved_ota()["state"], "done")

    def test_downgrade_at_start_is_refused(self):
        self.set_installed("3.0.0")
        self.write_pending()
        self.agent.install_pending(wait=0, grace=0)
        self.assertEqual(self.apt.calls, [])
        self.assertEqual(self.saved_ota()["reason"], "downgrade")
        self.assertFalse(os.path.exists(self.pending))

    def test_invalid_pending_file_is_removed(self):
        self.write_pending(version="1.2")
        self.agent.install_pending(wait=0, grace=0)
        self.assertEqual(self.apt.calls, [])
        self.assertFalse(os.path.exists(self.pending))

    def test_lock_is_taken_before_connecting_and_released(self):
        self.write_pending()
        self.agent._stop.set()  # the worker sees the stop and leaves the file for the next start
        self.agent._before_connect()  # takes the lock, then starts the worker thread
        for _ in range(500):
            if not self.agent._busy.locked():
                break
            time.sleep(0.01)
        self.assertFalse(self.agent._busy.locked())
        self.assertTrue(os.path.exists(self.pending))
        self.assertEqual(self.apt.calls, [])

    def test_no_pending_no_lock(self):
        self.agent._before_connect()
        self.assertFalse(self.agent._busy.locked())


if __name__ == "__main__":
    unittest.main()
