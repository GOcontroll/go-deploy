"""The MQTT bridge on the VPS: secrets from the environment or a root-only file, checked input."""

import hashlib
import hmac
import http.client
import json
import os
import stat
import tempfile
import threading
import unittest
from unittest import mock

import support

br = support.bridge()
SECRET = "s" * 40
ENV = {"BRIDGE_HMAC_SECRET": SECRET, "BRIDGE_MQTT_PASSWORD": "mqtt-pw",
       "BRIDGE_SECRETS_FILE": os.path.join(tempfile.gettempdir(), "go-deploy-test-absent")}


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = os.path.join(self.tmp.name, "secrets")

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_secret_in_the_source(self):
        self.assertFalse(hasattr(br, "HMAC_SECRET"))
        self.assertFalse(hasattr(br, "MQTT_PASS"))

    def test_from_the_environment(self):
        s = br.load_settings(ENV)
        self.assertEqual((s.hmac_secret, s.mqtt_password, s.mqtt_user, s.mqtt_port), (SECRET.encode(), "mqtt-pw", "bridge", 28741))
        self.assertNotIn(SECRET, repr(s))
        self.assertNotIn("mqtt-pw", repr(s))

    def test_refuses_without_secrets(self):
        for missing in ("BRIDGE_HMAC_SECRET", "BRIDGE_MQTT_PASSWORD"):
            env = {k: v for k, v in ENV.items() if k != missing}
            with self.assertRaisesRegex(br.SettingsError, missing):
                br.load_settings(env)

    def test_refuses_a_short_secret(self):
        with self.assertRaisesRegex(br.SettingsError, "shorter"):
            br.load_settings(dict(ENV, BRIDGE_HMAC_SECRET="short"))

    def write_file(self, text):
        with open(self.file, "w", encoding="utf-8") as f:
            f.write(text)
        return {"BRIDGE_SECRETS_FILE": self.file}

    def test_from_a_root_only_file(self):
        env = self.write_file("# bridge\nBRIDGE_HMAC_SECRET=%s\nBRIDGE_MQTT_PASSWORD='quoted pw'\n" % SECRET)
        with mock.patch.object(br.os, "stat", return_value=support.fake_stat(stat.S_IFREG | 0o600, uid=0)):
            s = br.load_settings(env)
        self.assertEqual((s.hmac_secret, s.mqtt_password), (SECRET.encode(), "quoted pw"))

    def test_file_must_be_root_only(self):
        env = self.write_file("BRIDGE_HMAC_SECRET=%s\nBRIDGE_MQTT_PASSWORD=x\n" % SECRET)
        for mode, uid in ((0o644, 0), (0o640, 0), (0o600, 1000)):
            with mock.patch.object(br.os, "stat", return_value=support.fake_stat(stat.S_IFREG | mode, uid)):
                with self.assertRaises(br.SettingsError):
                    br.load_settings(env)

    def test_bad_line_does_not_quote_it(self):
        env = self.write_file("BRIDGE_HMAC_SECRET %s\n" % SECRET)
        with mock.patch.object(br.os, "stat", return_value=support.fake_stat(stat.S_IFREG | 0o600, uid=0)):
            with self.assertRaises(br.SettingsError) as ctx:
                br.load_settings(env)
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_webhook_must_be_https(self):
        with self.assertRaises(br.SettingsError):
            br.load_settings(dict(ENV, BRIDGE_WORKER_WEBHOOK="http://example.com/x"))


class PublishTests(unittest.TestCase):
    def test_valid(self):
        body = json.dumps({"topic": "gocontroll/D1AE-B001-B001-A001/cmd/update", "payload": "{}", "qos": 1})
        self.assertEqual(br.parse_publish(body.encode()),
                         {"topic": "gocontroll/D1AE-B001-B001-A001/cmd/update", "payload": "{}", "qos": 1})

    def test_refused(self):
        for data in ({"topic": "gocontroll/x/status/update", "payload": "{}"},
                     {"topic": "gocontroll/+/cmd/update", "payload": "{}"},
                     {"topic": "gocontroll/#", "payload": "{}"},
                     {"topic": "$SYS/broker", "payload": "{}"},
                     {"topic": "other/x/cmd/update", "payload": "{}"},
                     {"topic": "gocontroll/x/cmd/update", "payload": {"a": 1}},
                     {"topic": "gocontroll/x/cmd/update", "payload": "{}", "qos": 3},
                     {"topic": "gocontroll/x/cmd/update", "payload": "{}", "qos": True},
                     ["gocontroll/x/cmd/update"]):
            self.assertIsNone(br.parse_publish(json.dumps(data).encode()), data)
        self.assertIsNone(br.parse_publish(b"\xff"))


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.settings = br.load_settings(ENV)
        self.client = support.FakeClient("go-bridge-sub")
        self.bridge = br.Bridge(self.settings, client=self.client)
        self.server = br.ReuseServer(("127.0.0.1", 0), br.make_handler(self.settings, self.bridge))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, body, sig=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        if sig is None:
            sig = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        conn.request("POST", "/publish", body=body, headers={"X-Bridge-Sig": sig,
                                                             "Content-Type": "application/json"})
        status = conn.getresponse().status
        conn.close()
        return status

    def test_publishes_through_paho(self):
        body = json.dumps({"topic": "gocontroll/S1/cmd/tunnel", "payload": '{"duration": 0}', "qos": 1}).encode()
        self.assertEqual(self.post(body), 200)
        self.assertEqual(self.client.published, [("gocontroll/S1/cmd/tunnel", '{"duration": 0}', 1, False)])

    def test_wrong_signature(self):
        body = json.dumps({"topic": "gocontroll/S1/cmd/tunnel", "payload": "{}"}).encode()
        self.assertEqual(self.post(body, sig="0" * 64), 403)
        self.assertEqual(self.post(body, sig="é"), 403)
        self.assertEqual(self.client.published, [])

    def test_signed_but_not_a_command(self):
        body = json.dumps({"topic": "gocontroll/S1/status/update", "payload": "{}"}).encode()
        self.assertEqual(self.post(body), 400)
        self.assertEqual(self.client.published, [])

    def test_too_large_is_refused_before_reading_the_body(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        conn.putrequest("POST", "/publish")
        conn.putheader("Content-Length", str(br.MAX_BODY + 1))
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_broker_not_connected(self):
        self.client.connected = False
        body = json.dumps({"topic": "gocontroll/S1/cmd/update", "payload": "{}"}).encode()
        self.assertEqual(self.post(body), 503)
        self.assertEqual(self.client.published, [])


if __name__ == "__main__":
    unittest.main()
