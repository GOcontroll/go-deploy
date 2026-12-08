"""Legacy mode: download rules, the version manifest, the tarball flow and the dashboard protocol."""

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import support
from test_tar import GOOD, BAD, make_tar, member

gd = support.go_deploy()
HOSTS = ("updates.gocontroll.tech",)
URL = "https://updates.gocontroll.tech/api/update-download/abc.def"


class DownloadUrlTests(unittest.TestCase):
    def test_allowed(self):
        self.assertIsNone(gd.check_download_url(URL, HOSTS))
        self.assertIsNone(gd.check_download_url("https://UPDATES.gocontroll.tech:443/x?t=1", HOSTS))

    def test_refused(self):
        for url in ("http://updates.gocontroll.tech/x", "ftp://updates.gocontroll.tech/x",
                    "file:///etc/shadow", "https://evil.example.com/x",
                    "https://updates.gocontroll.tech.evil.com/x", "https://user:pw@updates.gocontroll.tech/x",
                    "https://updates.gocontroll.tech:99999/x", "https://updates.gocontroll.tech/a b",
                    "https://updates.gocontroll.tech/x\n", "", None, 5):
            self.assertIsNotNone(gd.check_download_url(url, HOSTS), url)

    def test_redact_drops_the_token(self):
        self.assertEqual(gd.redact_url("https://updates.gocontroll.tech/api/x?token=secret"),
                         "https://updates.gocontroll.tech/api/x")

    def test_redirect_to_another_host_is_refused(self):
        handler = gd._SafeRedirectHandler(HOSTS)
        req = gd.urllib.request.Request(URL)
        with self.assertRaises(gd.urllib.error.HTTPError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://updates.gocontroll.tech/x")
        with self.assertRaises(gd.urllib.error.HTTPError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/x")
        self.assertIsNotNone(handler.redirect_request(req, None, 302, "Found", {}, URL + "2"))

    def test_tls_context_verifies(self):
        ctx = gd.tls_context()
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, gd.ssl.CERT_REQUIRED)
        self.assertGreaterEqual(ctx.minimum_version, gd.ssl.TLSVersion.TLSv1_2)


class ManifestTests(unittest.TestCase):
    def entry(self, **changes):
        spec = {"source": "files/GOcontroll_Linux.elf", "destination": "/usr/simulink/GOcontroll_Linux.elf",
                "mode": "0755"}
        spec.update(changes)
        return gd.validate_manifest([spec])

    def test_valid(self):
        entries, err = self.entry(sha256="AB" * 32, owner="root")
        self.assertEqual(err, "")
        self.assertEqual(entries[0]["sha256"], "ab" * 32)
        self.assertEqual(gd.validate_manifest(None), ([], ""))
        self.assertEqual(self.entry(source="./files/x.elf")[0][0]["source"], "files/x.elf")

    def test_destination_must_be_absolute_and_normalised(self):
        for dst in ("usr/simulink/x", "/usr/simulink/../../etc/passwd", "/usr//simulink/x", "/usr/simulink/",
                    "/", "//etc/x", "/usr/simulink/x\n", 5):
            entries, err = self.entry(destination=dst)
            self.assertIsNone(entries, dst)
            self.assertTrue(err)

    def test_source_must_stay_in_the_tarball(self):
        for src in ("/etc/shadow", "../x", "files/../../x", "..", ".", "a\\b", 7):
            self.assertIsNone(self.entry(source=src)[0], src)

    def test_other_fields(self):
        self.assertIsNone(self.entry(sha256="xyz")[0])
        self.assertIsNone(self.entry(owner="root;id")[0])
        self.assertIsNone(gd.validate_manifest("files")[0])
        self.assertIsNone(gd.validate_manifest(["x"])[0])
        self.assertIsNone(gd.validate_manifest([{"source": "a"}])[0])


class InstallUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "root")
        os.mkdir(self.root)
        self.tar = os.path.join(self.tmp.name, "release.tar.gz")

    def tearDown(self):
        self.tmp.cleanup()

    def payload(self, members, **changes):
        make_tar(self.tar, members)
        with open(self.tar, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        payload = {"download_url": URL, "version": "1.2.3", "app_id": "APP", "sha256": digest,
                   "files": [{"source": "files/GOcontroll_Linux.elf",
                              "destination": "/usr/simulink/GOcontroll_Linux.elf", "mode": "0755"}]}
        payload.update(changes)
        return payload

    def fake_download(self, url, dest, hosts, max_bytes=None):
        self.assertIsNone(gd.check_download_url(url, hosts))
        shutil.copyfile(self.tar, dest)

    def install(self, payload):
        with mock.patch.object(gd, "download_file", side_effect=self.fake_download):
            return gd.install_update(payload, HOSTS, root=self.root)

    def test_refused_before_downloading(self):
        no_download = mock.Mock(side_effect=AssertionError("downloaded"))
        cases = [
            ({"sha256": None}, "sha256"),
            ({"sha256": "abc"}, "SHA-256"),
            ({"download_url": "http://updates.gocontroll.tech/x"}, "https"),
            ({"download_url": "https://evil.example.com/x"}, "download_hosts"),
            ({"files": [{"source": "files/x", "destination": "relative"}]}, "absolute"),
        ]
        for changes, text in cases:
            payload = {"download_url": URL, "version": "1", "sha256": "0" * 64}
            payload.update(changes)
            with mock.patch.object(gd, "download_file", no_download):
                ok, err = gd.install_update(payload, HOSTS)
            self.assertFalse(ok, changes)
            self.assertIn(text, err)
        ok, err = gd.install_update({"version": "1"}, HOSTS)
        self.assertEqual((ok, err), (False, "download_url ontbreekt in MQTT payload"))

    def test_places_the_files(self):
        members = [m for m in GOOD if m[0].name != "files/post-install.sh"]
        ok, err = self.install(self.payload(members))
        self.assertTrue(ok, err)
        with open(os.path.join(self.root, "usr", "simulink", "GOcontroll_Linux.elf"), "rb") as f:
            self.assertEqual(f.read(), b"\x7fELF")
        if os.name == "posix":
            mode = os.stat(os.path.join(self.root, "usr", "simulink", "GOcontroll_Linux.elf")).st_mode
            self.assertEqual(mode & 0o7777, 0o755)
        leftovers = [n for n in os.listdir(os.path.join(self.root, "usr", "simulink")) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    @unittest.skipUnless(os.path.exists("/bin/bash"), "needs /bin/bash")
    def test_runs_post_install(self):
        script = member("files/post-install.sh", data=b"#!/bin/bash\necho installed > marker\n")
        members = [m for m in GOOD if m[0].name != "files/post-install.sh"] + [script]
        ok, err = self.install(self.payload(members, files=[]))
        self.assertTrue(ok, err)

    @unittest.skipUnless(os.path.exists("/bin/bash"), "needs /bin/bash")
    def test_post_install_failure(self):
        script = member("files/post-install.sh", data=b"#!/bin/bash\nexit 3\n")
        ok, err = self.install(self.payload([script], files=[]))
        self.assertEqual((ok, err), (False, "post-install.sh afgebroken met exitcode 3"))

    def test_sha256_mismatch(self):
        ok, err = self.install(self.payload(GOOD, sha256="0" * 64))
        self.assertFalse(ok)
        self.assertIn("SHA256 verificatie mislukt", err)

    def test_unsafe_tarball_places_nothing(self):
        ok, err = self.install(self.payload(GOOD + [BAD["symlink"]]))
        self.assertFalse(ok)
        self.assertIn("Tarball geweigerd", err)
        self.assertEqual(os.listdir(self.root), [])

    def test_file_sha256_in_the_manifest(self):
        payload = self.payload([m for m in GOOD if m[0].name != "files/post-install.sh"])
        payload["files"][0]["sha256"] = "1" * 64
        ok, err = self.install(payload)
        self.assertFalse(ok)
        self.assertIn("SHA256 mismatch op files/GOcontroll_Linux.elf", err)


class ProtocolTests(unittest.TestCase):
    """The dashboard's status/update stays byte for byte what go-deploy 1.4 sent."""

    def test_status_json(self):
        self.assertEqual(gd.legacy_status_json("running", "1.2.3", "APP"),
                         '{"status": "running", "version": "1.2.3", "app_id": "APP", "agent_version": "1.7.0"}')
        self.assertEqual(gd.legacy_status_json("failed", "1.2.3", "APP", "Download mislukt: x"),
                         '{"status": "failed", "version": "1.2.3", "app_id": "APP", '
                         '"agent_version": "1.7.0", "error": "Download mislukt: x"}')

    def test_version_check(self):
        for ok in ("1.2.3", "v12", 3):
            self.assertTrue(gd.legacy_version_ok(ok))
        for bad in ("", "1.2.3\n", "x" * 65, None, True, {"a": 1}):
            self.assertFalse(gd.legacy_version_ok(bad))


class LegacyAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        parser = gd.new_config_parser()
        parser.read_string("[mqtt]\nbroker = 136.144.208.208\nport = 28741\nusername = u\npassword = p\n"
                           "[agent]\nserial_number = D1AE-B001-B001-A001\napp_id = APP\n")
        self.cfg = gd.parse_config(parser)
        self.state = os.path.join(self.tmp.name, "current-app.json")
        patches = [mock.patch.object(gd, "APP_STATE_FILE", self.state),
                   mock.patch.object(gd.subprocess, "run", return_value=mock.Mock(returncode=3, stderr=b"")),
                   mock.patch.object(gd, "start_thread", support.sync_start_thread)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.agent = gd.LegacyAgent(self.cfg)
        self.client = self.agent.client
        self.addCleanup(self.agent._cancel_tunnel_timer)

    def tearDown(self):
        self.tmp.cleanup()

    def test_client(self):
        self.assertEqual(self.client.client_id, "go-deploy-D1AE-B001-B001-A001")
        self.assertIsNone(self.client.will)
        self.assertIsNone(self.client.tls_context)
        self.assertEqual(self.client.credentials, ("u", "p"))

    def test_connect_publishes_running_and_never_online(self):
        with open(self.state, "w") as f:
            json.dump({"version": "1.2.3", "app_id": "APP"}, f)
        self.agent._on_connect(self.client, None, {}, 0)
        self.assertEqual(self.client.subscribed, [[("gocontroll/D1AE-B001-B001-A001/cmd/update", 1),
                                                   ("gocontroll/D1AE-B001-B001-A001/cmd/tunnel", 1)]])
        self.assertIn(("gocontroll/D1AE-B001-B001-A001/status/update",
                       '{"status": "running", "version": "1.2.3", "app_id": "APP", "agent_version": "1.7.0"}',
                       1, True), self.client.published)
        self.assertFalse(any(t.endswith("/status/online") for t, *_ in self.client.published))

    def test_update_without_sha256_is_failed_and_retained(self):
        msg = support.FakeMessage("gocontroll/D1AE-B001-B001-A001/cmd/update",
                                  json.dumps({"download_url": URL, "version": "1.2.3", "files": []}))
        self.agent._on_message(self.client, None, msg)
        topic, payload, qos, retain = self.client.published[-1]
        self.assertEqual((topic, qos, retain), ("gocontroll/D1AE-B001-B001-A001/status/update", 1, True))
        data = json.loads(payload)
        self.assertEqual((data["status"], data["version"], data["app_id"]), ("failed", "1.2.3", "APP"))
        self.assertIn("sha256", data["error"])
        self.assertFalse(self.agent._busy.locked())
        self.assertFalse(os.path.exists(self.state))

    def test_bad_payload_does_not_break_the_agent(self):
        for raw in (b"not json", b"[1]", b"\xff"):
            self.agent._on_message(self.client, None,
                                   support.FakeMessage("gocontroll/D1AE-B001-B001-A001/cmd/update", raw))
        self.assertEqual(self.client.published, [])
        self.assertFalse(self.agent._busy.locked())

    def test_busy(self):
        self.agent._busy.acquire()
        msg = support.FakeMessage("gocontroll/D1AE-B001-B001-A001/cmd/update", json.dumps({"version": "1"}))
        self.agent._on_message(self.client, None, msg)
        self.assertEqual(self.client.published, [])

    def test_tunnel_duration_checks(self):
        topic = "gocontroll/D1AE-B001-B001-A001/cmd/tunnel"
        for raw in (b'{"duration": "abc"}', b'{"duration": -5}', b'{"duration": true}', b"[]"):
            self.agent._on_message(self.client, None, support.FakeMessage(topic, raw))
        self.assertEqual(self.client.published, [])
        with mock.patch.object(gd.subprocess, "run", return_value=mock.Mock(returncode=0, stderr=b"")):
            self.agent._on_message(self.client, None, support.FakeMessage(topic, b'{"duration": null}'))
            self.agent._on_message(self.client, None, support.FakeMessage(topic, b'{"duration": 999999}'))
        self.assertEqual(json.loads(self.client.published[0][1]), {"status": "active", "duration": 3600})
        self.assertEqual(json.loads(self.client.published[1][1]), {"status": "active", "duration": 86400})

    def test_callback_errors_are_caught(self):
        with mock.patch.object(self.agent, "_handle_tunnel", side_effect=RuntimeError("boom")):
            self.client.on_message(self.client, None,
                                   support.FakeMessage("gocontroll/D1AE-B001-B001-A001/cmd/tunnel", b"{}"))


if __name__ == "__main__":
    unittest.main()
