"""Config parsing, the mode, and the permissions of the config file."""

import os
import stat
import tempfile
import unittest
from unittest import mock

import support

gd = support.go_deploy()

FLEET = """
[mqtt]
broker = gs-qne46v94.mqtt.gocontroll.tech
port = 8884
tls = yes
username = D1AE-B001-B001-A001
password = 0123456789abcdef0123456789abcdef

[agent]
serial_number = D1AE-B001-B001-A001
app_id = GS-QNE46V94
topic_prefix = gocontroll

[apt]
package = gocontroll-application
list = /etc/apt/sources.list.d/gocontroll-fleet.list
"""

LEGACY = """
[mqtt]
broker = 136.144.208.208
port = 28741
username = user
password = hunter2-legacy

[agent]
serial_number = D1AE-B001-B001-A001
app_id = APP-1
topic_prefix = gocontroll
"""


def parse(text):
    parser = gd.new_config_parser()
    parser.read_string(text)
    return gd.parse_config(parser)


class ModeTests(unittest.TestCase):
    def test_legacy_without_apt_section(self):
        c = parse(LEGACY)
        self.assertEqual(c.mode, "legacy")
        self.assertEqual((c.broker, c.port, c.tls), ("136.144.208.208", 28741, False))
        self.assertEqual(c.download_hosts, ("updates.gocontroll.tech",))
        self.assertEqual((c.username, c.password), ("user", "hunter2-legacy"))

    def test_fleet_with_apt_section(self):
        c = parse(FLEET)
        self.assertEqual(c.mode, "fleet")
        self.assertTrue(c.tls)
        self.assertEqual(c.port, 8884)
        self.assertEqual(c.apt_package, "gocontroll-application")
        self.assertEqual(c.apt_list, "/etc/apt/sources.list.d/gocontroll-fleet.list")
        self.assertEqual(c.username, "D1AE-B001-B001-A001")

    def test_fleet_defaults_for_apt_keys(self):
        c = parse(FLEET.replace("package = gocontroll-application\n", "").replace(
            "list = /etc/apt/sources.list.d/gocontroll-fleet.list\n", ""))
        self.assertEqual((c.apt_package, c.apt_list), (gd.DEFAULT_APT_PACKAGE, gd.DEFAULT_APT_LIST))

    def test_legacy_defaults_without_mqtt_section(self):
        c = parse("[agent]\nserial_number = S1\napp_id = A\n")
        self.assertEqual((c.broker, c.port, c.prefix), ("localhost", 1883, "gocontroll"))

    def test_fleet_requires_tls(self):
        for text in (FLEET.replace("tls = yes", "tls = no"), FLEET.replace("tls = yes\n", "")):
            with self.assertRaisesRegex(gd.ConfigError, "tls"):
                parse(text)

    def test_fleet_requires_password(self):
        with self.assertRaisesRegex(gd.ConfigError, "password"):
            parse(FLEET.replace("password = 0123456789abcdef0123456789abcdef\n", ""))

    def test_fleet_serial_and_app_id_checked(self):
        for bad in ("D1AE/B001", "-D1AE", "a" * 33, "D1AE B001"):
            with self.assertRaises(gd.ConfigError, msg=bad):
                parse(FLEET.replace("serial_number = D1AE-B001-B001-A001", "serial_number = " + bad))
        with self.assertRaises(gd.ConfigError):
            parse(FLEET.replace("app_id = GS-QNE46V94", "app_id = GS/QNE"))

    def test_fleet_broker_must_be_a_dns_name(self):
        for bad in ("136.144.208.208", "localhost", "Gs.Example.com", "-x.example.com", "::1"):
            with self.assertRaisesRegex(gd.ConfigError, "DNS", msg=bad):
                parse(FLEET.replace("broker = gs-qne46v94.mqtt.gocontroll.tech", "broker = " + bad))

    def test_apt_list_must_be_absolute_and_normalised(self):
        for bad in ("relative.list", "/etc/apt/../x.list", "/etc/apt//x.list", "/etc/a b.list"):
            with self.assertRaises(gd.ConfigError, msg=bad):
                parse(FLEET.replace("/etc/apt/sources.list.d/gocontroll-fleet.list", bad))

    def test_apt_package_checked(self):
        with self.assertRaises(gd.ConfigError):
            parse(FLEET.replace("package = gocontroll-application", "package = Bad;rm"))

    def test_topic_characters_refused_in_both_modes(self):
        for bad in ("+", "#", "a/b", "a+b"):
            with self.assertRaises(gd.ConfigError, msg=bad):
                parse(LEGACY.replace("serial_number = D1AE-B001-B001-A001", "serial_number = " + bad))

    def test_required_fields(self):
        with self.assertRaisesRegex(gd.ConfigError, "serial_number"):
            parse(LEGACY.replace("serial_number = D1AE-B001-B001-A001\n", ""))
        with self.assertRaisesRegex(gd.ConfigError, "app_id"):
            parse(LEGACY.replace("app_id = APP-1\n", ""))

    def test_port_checked(self):
        for bad in ("abc", "0", "70000"):
            with self.assertRaises(gd.ConfigError, msg=bad):
                parse(LEGACY.replace("port = 28741", "port = " + bad))

    def test_download_hosts(self):
        c = parse(LEGACY + "download_hosts = Updates.GOcontroll.tech, dl.example.com\n")
        self.assertEqual(c.download_hosts, ("updates.gocontroll.tech", "dl.example.com"))
        with self.assertRaises(gd.ConfigError):
            parse(LEGACY + "download_hosts = https://evil.example.com\n")

    def test_repr_never_shows_the_password(self):
        self.assertNotIn("0123456789abcdef", repr(parse(FLEET)))
        self.assertNotIn("hunter2", repr(parse(LEGACY)))

    def test_interpolation_error_does_not_quote_the_value(self):
        with self.assertRaises(gd.ConfigError) as ctx:
            parse(LEGACY.replace("hunter2-legacy", "hunter2%zz"))
        self.assertNotIn("hunter2", str(ctx.exception))
        self.assertIn("password", str(ctx.exception))


class FileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "go-deploy.conf")

    def tearDown(self):
        self.tmp.cleanup()

    def _secure(self, mode, uid=0, euid=0, chmod=None):
        with mock.patch.object(gd.os, "stat", return_value=support.fake_stat(stat.S_IFREG | mode, uid)), \
                mock.patch.object(gd.os, "chmod", chmod or mock.Mock()) as m_chmod, \
                mock.patch.object(gd, "_euid", return_value=euid):
            gd.secure_config_file(self.path)
            return m_chmod

    def test_open_mode_is_fixed_to_0600_and_logged(self):
        with self.assertLogs("go-deploy", "WARNING") as logs:
            chmod = self._secure(0o644)
        chmod.assert_called_once_with(self.path, 0o600)
        self.assertIn("0600", logs.output[0])

    def test_0600_is_left_alone(self):
        self._secure(0o600).assert_not_called()

    def test_refuses_when_the_mode_cannot_be_fixed(self):
        with self.assertRaisesRegex(gd.ConfigError, "0600"):
            self._secure(0o640, chmod=mock.Mock(side_effect=PermissionError(1, "Operation not permitted")))

    def test_refuses_a_config_another_user_owns(self):
        with self.assertRaisesRegex(gd.ConfigError, "owned by uid 1000"):
            self._secure(0o600, uid=1000, euid=0)

    def test_load_config_parse_error_does_not_quote_the_line(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("[mqtt]\nbroker = x\npassword hunter2-secret\n[agent]\nserial_number = S\napp_id = A\n")
        with mock.patch.object(gd, "secure_config_file"):
            with self.assertRaises(gd.ConfigError) as ctx:
                gd.load_config(self.path)
        self.assertNotIn("hunter2", str(ctx.exception))
        self.assertIn("3", str(ctx.exception))

    def test_load_config_missing(self):
        with self.assertRaisesRegex(gd.ConfigError, "not found"):
            gd.load_config(os.path.join(self.tmp.name, "absent.conf"))

    def test_load_config_fleet(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(FLEET)
        with mock.patch.object(gd, "secure_config_file") as secure:
            c = gd.load_config(self.path)
        secure.assert_called_once_with(self.path)
        self.assertEqual(c.mode, "fleet")


if __name__ == "__main__":
    unittest.main()
