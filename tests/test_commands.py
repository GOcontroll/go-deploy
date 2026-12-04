"""Validation of the fleet's cmd/update and cmd/ping, and version comparison."""

import json
import unittest

import support

gd = support.go_deploy()
PKG = "gocontroll-application"


def command(**changes):
    payload = {"apt": {"package": PKG}, "version": "1.2.3", "install": "now",
               "req": "m-0123456789abcdef"}
    for key, value in changes.items():
        if value is KeyError:
            payload.pop(key)
        else:
            payload[key] = value
    return json.dumps(payload).encode("utf-8")


class UpdateCommandTests(unittest.TestCase):
    def reject(self, raw, reason="invalid"):
        with self.assertRaises(gd.Rejection) as ctx:
            gd.parse_update_command(raw, PKG)
        self.assertEqual(ctx.exception.reason, reason, raw)
        return ctx.exception

    def test_valid_now_and_boot(self):
        self.assertEqual(gd.parse_update_command(command(), PKG),
                         {"version": "1.2.3", "install": "now", "req": "m-0123456789abcdef"})
        self.assertEqual(gd.parse_update_command(command(install="boot"), PKG)["install"], "boot")
        self.assertEqual(gd.parse_update_command(command(version="999.0.10"), PKG)["version"], "999.0.10")

    def test_an_extra_field_is_invalid_and_keeps_what_is_valid(self):
        rej = self.reject(command(extra=1))
        self.assertEqual((rej.version, rej.req, rej.install), ("1.2.3", "m-0123456789abcdef", "now"))

    def test_download_url_is_refused_in_fleet_mode(self):
        self.reject(command(download_url="https://updates.gocontroll.tech/x.tar.gz"))
        self.reject(command(download_url="https://x", sha256="0" * 64))

    def test_missing_fields(self):
        for key in ("apt", "version", "install", "req"):
            self.reject(command(**{key: KeyError}))

    def test_version_must_be_three_numbers(self):
        for bad in ("1.2", "1.2.3.4", "1234.0.0", "1.2.3\n", "v1.2.3", "1.2.3-1", "",
                    "١.٢.٣", "1.2.３", 123, None, ["1.2.3"]):
            rej = self.reject(command(version=bad))
            self.assertIsNone(rej.version)

    def test_install_is_now_or_boot(self):
        for bad in ("later", "", "NOW", None, 1, ["now"]):
            self.reject(command(install=bad))

    def test_req_pattern(self):
        self.assertEqual(gd.parse_update_command(command(req="a" * 40), PKG)["req"], "a" * 40)
        for bad in ("a" * 41, "", "a b", "x/y", "a\n", "a.b", 5):
            self.reject(command(req=bad))

    def test_other_package_is_refused_as_package(self):
        rej = self.reject(command(apt={"package": "openssh-server"}), "package")
        self.assertEqual(rej.version, "1.2.3")

    def test_apt_shape(self):
        for bad in (["gocontroll-application"], {"package": PKG, "extra": 1}, {"package": 1}, {}, None):
            self.reject(command(apt=bad))

    def test_not_a_json_object(self):
        for raw in (b"", b"not json", b"[1,2]", b"\xff\xfe", b"null", b'"1.2.3"'):
            self.reject(raw)

    def test_ping(self):
        self.assertEqual(gd.parse_ping(b'{"req":"p-0123456789abcdef"}'), "p-0123456789abcdef")
        for raw in (b'{"req":"a b"}', b"{}", b"x", b"[]", b'{"req":1}'):
            self.assertIsNone(gd.parse_ping(raw))


class CompareVersionTests(unittest.TestCase):
    def test_numeric(self):
        self.assertEqual(gd.compare_versions("1.10.0", "1.9.9"), 1)
        self.assertEqual(gd.compare_versions("1.2.3", "1.2.3"), 0)
        self.assertEqual(gd.compare_versions("0.9.0", "1.0.0"), -1)
        self.assertEqual(gd.compare_versions("1.02.0", "1.2.0"), 0)

    def test_other_versions_go_to_dpkg_with_an_argument_list(self):
        calls = []

        def runner(argv, timeout, env=None):
            calls.append(argv)
            return (0, "") if argv[3] == "lt" else (1, "")

        self.assertEqual(gd.compare_versions("1.2.3", "1.2.3-1", runner), -1)
        self.assertEqual(calls[0], ["dpkg", "--compare-versions", "1.2.3", "lt", "1.2.3-1"])

    def test_dpkg_failure_raises(self):
        with self.assertRaises(ValueError):
            gd.compare_versions("1.2.3", "1.2.3-1", lambda argv, timeout, env=None: (2, "bad"))
        with self.assertRaises(ValueError):
            gd.compare_versions("1.2.3", "--help", lambda argv, timeout, env=None: (0, ""))


if __name__ == "__main__":
    unittest.main()
