"""The fleet status (§2.2) from files: dpkg, modules.json, os-release, device tree, ip, ota."""

import json
import os
import tempfile
import unittest

import support

gd = support.go_deploy()
PKG = "gocontroll-application"

DPKG_STATUS = """Package: base-files
Status: install ok installed
Version: 13.6

Package: gocontroll-application
Status: install ok installed
Priority: optional
Version: 1.2.3
Description: Application GS-QNE46V94
 The second line of the description.
Version-Like: 9.9.9

Package: zlib1g
Status: install ok installed
Version: 1:1.3
"""


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, content, binary=False):
        path = os.path.join(self.dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb" if binary else "w", **({} if binary else {"encoding": "utf-8", "newline": "\n"})) as f:
            f.write(content)
        return path


class DpkgTests(TempDirTest):
    def test_installed_version(self):
        path = self.write("status", DPKG_STATUS)
        self.assertEqual(gd.dpkg_installed_version(PKG, path), "1.2.3")
        self.assertEqual(gd.dpkg_package_state("zlib1g", path), ("install ok installed", "1:1.3"))

    def test_not_installed(self):
        for status in ("deinstall ok config-files", "install ok half-configured", "install ok unpacked"):
            path = self.write("status", DPKG_STATUS.replace(
                "Status: install ok installed\nPriority", "Status: %s\nPriority" % status))
            self.assertIsNone(gd.dpkg_installed_version(PKG, path), status)
            self.assertEqual(gd.dpkg_package_state(PKG, path), (status, "1.2.3"))

    def test_held_counts_as_installed(self):
        path = self.write("status", DPKG_STATUS.replace(
            "Status: install ok installed\nPriority", "Status: hold ok installed\nPriority"))
        self.assertEqual(gd.dpkg_installed_version(PKG, path), "1.2.3")

    def test_absent(self):
        self.assertIsNone(gd.dpkg_installed_version(PKG, os.path.join(self.dir, "none")))
        path = self.write("status", "Package: other\nStatus: install ok installed\nVersion: 1\n")
        self.assertEqual(gd.dpkg_package_state(PKG, path), (None, None))

    def test_last_paragraph_without_blank_line(self):
        path = self.write("status", "Package: gocontroll-application\nStatus: install ok installed\nVersion: 0.0.1")
        self.assertEqual(gd.dpkg_installed_version(PKG, path), "0.0.1")


class ModulesTests(TempDirTest):
    def test_slots(self):
        path = self.write("modules.json", json.dumps({
            "schema_version": "1", "controller": "moduline-l4",
            "slots": [
                {"slot": 2, "firmware": "", "manufacturer": 0, "enabled": True},
                {"slot": 1, "firmware": "20-20-2-6-2-2-0", "article_number": 20200206,
                 "firmware_version": "2.2.0", "module_type": "input-6ch"},
                {"slot": 3, "article_number": "20100105", "firmware_version": None},
                {"slot": "4"}, "junk", {"slot": True},
            ]}))
        self.assertEqual(gd.read_modules(path), [
            {"slot": 1, "article": "20200206", "sw": "2.2.0"},
            {"slot": 2, "article": None, "sw": None},
            {"slot": 3, "article": "20100105", "sw": None},
        ])

    def test_missing_or_broken(self):
        self.assertEqual(gd.read_modules(os.path.join(self.dir, "none.json")), [])
        self.assertEqual(gd.read_modules(self.write("a.json", "{not json")), [])
        self.assertEqual(gd.read_modules(self.write("b.json", '{"slots": {}}')), [])
        self.assertEqual(gd.read_modules(self.write("c.json", "[]")), [])


class SystemTests(TempDirTest):
    def test_os_codename(self):
        self.assertEqual(gd.os_codename(self.write("os-release", 'PRETTY_NAME="Debian"\nVERSION_CODENAME=trixie\n')), "trixie")
        self.assertEqual(gd.os_codename(self.write("os2", 'VERSION_CODENAME="bookworm"\n')), "bookworm")
        self.assertIsNone(gd.os_codename(self.write("os3", "ID=debian\n")))
        self.assertIsNone(gd.os_codename(os.path.join(self.dir, "none")))

    def test_devicetree_strings(self):
        self.assertEqual(gd.read_text_value(self.write("platform", b"Moduline L4\x00", True)), "Moduline L4")
        self.assertEqual(gd.read_text_value(self.write("hardware", b"Moduline Mini V1.11\x00\x00", True)),
                         "Moduline Mini V1.11")
        self.assertIsNone(gd.read_text_value(self.write("empty", b"\x00", True)))
        self.assertIsNone(gd.read_text_value(os.path.join(self.dir, "none")))


IP_JSON = [
    {"ifindex": 1, "ifname": "lo", "operstate": "UNKNOWN",
     "addr_info": [{"family": "inet", "local": "127.0.0.1", "scope": "host"}]},
    {"ifindex": 3, "ifname": "wlan0", "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "10.0.0.5", "prefixlen": 24, "scope": "global"}]},
    {"ifindex": 2, "ifname": "eth0", "operstate": "UP",
     "addr_info": [{"family": "inet", "local": "192.168.1.13", "prefixlen": 24, "scope": "global"}]},
    {"ifindex": 4, "ifname": "docker0", "operstate": "DOWN",
     "addr_info": [{"family": "inet", "local": "172.17.0.1", "prefixlen": 16, "scope": "global"}]},
]


class IpTests(unittest.TestCase):
    def test_ethernet_first(self):
        self.assertEqual(gd.pick_ipv4(IP_JSON), "192.168.1.13")

    def test_then_wifi_then_the_rest(self):
        self.assertEqual(gd.pick_ipv4([i for i in IP_JSON if i["ifname"] != "eth0"]), "10.0.0.5")
        self.assertEqual(gd.pick_ipv4([IP_JSON[3], {"ifname": "wwan0", "operstate": "UNKNOWN",
                                                    "addr_info": [{"family": "inet", "local": "10.64.1.2",
                                                                   "scope": "global"}]}]), "10.64.1.2")

    def test_none(self):
        self.assertIsNone(gd.pick_ipv4([IP_JSON[0]]))
        self.assertIsNone(gd.pick_ipv4([]))
        self.assertIsNone(gd.pick_ipv4({"not": "a list"}))
        self.assertIsNone(gd.pick_ipv4([{"ifname": "eth0", "addr_info": [
            {"family": "inet", "local": 3232235777, "scope": "global"},
            {"family": "inet", "local": "not an ip", "scope": "global"}]}]))

    def test_read_ipv4_runs_ip_with_an_argument_list(self):
        calls = []

        def runner(argv, timeout, env=None):
            calls.append(argv)
            return 0, json.dumps(IP_JSON)

        self.assertEqual(gd.read_ipv4(runner), "192.168.1.13")
        self.assertEqual(calls, [["ip", "-4", "-j", "addr", "show", "scope", "global"]])
        self.assertIsNone(gd.read_ipv4(lambda argv, timeout, env=None: (1, "")))
        self.assertIsNone(gd.read_ipv4(lambda argv, timeout, env=None: (0, "garbage")))


class LocalTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.share = os.path.join(self.dir, "share")
        self.root = os.path.join(self.dir, "root")
        self.write("share/files.list",
                   "GOcontroll_Linux.elf /usr/simulink/GOcontroll_Linux.elf 0755\n"
                   "flows.json /root/.node-red/flows.json 0644\n"
                   "bad line with too many fields\n"
                   "../evil /etc/passwd 0644\n")
        self.write("share/files/GOcontroll_Linux.elf", b"ELF-A", True)
        self.write("share/files/flows.json", b"[]", True)
        self.write("root/usr/simulink/GOcontroll_Linux.elf", b"ELF-A", True)
        self.write("root/root/.node-red/flows.json", b"[]", True)

    def test_same_files(self):
        self.assertFalse(gd.application_is_local(self.share, self.root))

    def test_flashed_another_way(self):
        self.write("root/usr/simulink/GOcontroll_Linux.elf", b"ELF-B-from-Flash", True)
        self.assertTrue(gd.application_is_local(self.share, self.root))

    def test_destination_missing(self):
        os.remove(os.path.join(self.root, "root", ".node-red", "flows.json"))
        self.assertTrue(gd.application_is_local(self.share, self.root))

    def test_no_files_list(self):
        self.assertFalse(gd.application_is_local(os.path.join(self.dir, "none"), self.root))


class OtaAndStatusTests(TempDirTest):
    def test_ota_round_trip(self):
        path = os.path.join(self.dir, "state", "ota.json")
        self.assertIsNone(gd.load_ota(path))
        gd.write_json_atomic(path, gd.ota_record("failed", "1.2.3", "m-1", "now", "signature"))
        self.assertEqual(gd.load_ota(path), {"target": "application", "state": "failed", "version": "1.2.3",
                                             "req": "m-1", "install": "now", "reason": "signature"})
        self.assertEqual([n for n in os.listdir(os.path.dirname(path))], ["ota.json"])  # no temp left

    def test_ota_invalid(self):
        self.assertIsNone(gd.load_ota(self.write("o1.json", '{"state": "exploded"}')))
        self.assertIsNone(gd.load_ota(self.write("o2.json", "[]")))
        self.assertIsNone(gd.load_ota(self.write("o3.json", "{broken")))
        self.assertIsNone(gd.load_ota(self.write("o4.json", '{"state": "failed", "reason": "x"}'))["reason"])
        self.assertNotIn("detail", gd.load_ota(self.write("o5.json", '{"state": "failed", "detail": 5}')))
        self.assertEqual(len(gd.load_ota(self.write("o6.json", json.dumps({"state": "failed", "detail": "x" * 5000})))["detail"]), 1000)

    def test_ota_detail(self):
        path = os.path.join(self.dir, "state", "ota.json")
        gd.write_json_atomic(path, gd.ota_record("failed", "1.2.3", "m-1", "now", "install", "install.sh of 1.2.3 failed (exit 1)"))
        self.assertEqual(gd.load_ota(path)["detail"], "install.sh of 1.2.3 failed (exit 1)")
        self.assertNotIn("detail", gd.ota_record("done", "1.2.3", "m-1", "now"))

    def test_install_detail(self):
        output = "\n".join([
            "Reading package lists...", "Building dependency tree...", "Reading state information...",
            "Get:1 https://deploy.gocontroll.tech/GS-X/apt fleet/main arm64 gocontroll-application arm64 1.2.3 [2 kB]",
            "(Reading database ... 33100 files and directories currently installed.)",
            "Preparing to unpack .../gocontroll-application_1.2.3_arm64.deb ...",
            "Unpacking gocontroll-application (1.2.3) over (1.2.2) ...",
            "Setting up gocontroll-application (1.2.3) ...",
            "step one\x1b[31m",
            "install.sh of 1.2.3 failed (exit 1)",
            "dpkg: error processing package gocontroll-application (--configure):",
            " installed gocontroll-application package post-installation script subprocess returned error exit status 1",
            "E: Sub-process /usr/bin/dpkg returned an error code (1)",
        ])
        self.assertEqual(gd.install_detail(output), "\n".join([
            "Setting up gocontroll-application (1.2.3) ...",
            "step one?[31m",
            "install.sh of 1.2.3 failed (exit 1)",
            "dpkg: error processing package gocontroll-application (--configure):",
            " installed gocontroll-application package post-installation script subprocess returned error exit status 1",
            "E: Sub-process /usr/bin/dpkg returned an error code (1)",
        ]))
        many = "\n".join("line %d %s" % (n, "x" * 80) for n in range(40))
        detail = gd.install_detail(many)
        self.assertLessEqual(len(detail), 1000)
        self.assertTrue(detail.startswith("line ") and detail.endswith("line 39 " + "x" * 80))
        self.assertEqual(len(detail.split("\n")), 11)  # whole lines only: twenty would be more than 1 kB
        self.assertEqual(len(gd.install_detail("y" * 3000)), 1000)
        self.assertIsNone(gd.install_detail("Reading package lists...\n\n"))

    def test_pending(self):
        self.assertEqual(gd.load_pending(self.write("p.json", '{"version": "1.2.3", "req": "a-1"}')),
                         {"version": "1.2.3", "req": "a-1"})
        for bad in ('{"version": "1.2", "req": "a"}', '{"version": "1.2.3", "req": "a b"}', "[]", "x"):
            self.assertIsNone(gd.load_pending(self.write("p.json", bad)), bad)

    def build(self, ota=True, installed=True):
        self.write("dpkg/status", DPKG_STATUS if installed else "Package: x\nStatus: install ok installed\n")
        self.write("dt/platform", b"Moduline L4\x00", True)
        self.write("dt/hardware", b"Moduline IV V3.06\x00", True)
        self.write("os-release", "VERSION_CODENAME=bookworm\n")
        self.write("modules.json", json.dumps({"slots": [{"slot": 1, "article_number": 20200206,
                                                          "firmware_version": "2.2.0"}]}))
        if ota:
            gd.write_json_atomic(os.path.join(self.dir, "ota.json"),
                                 gd.ota_record("done", "1.2.3", "m-0123456789abcdef", "now"))
        return gd.build_status(
            "GS-QNE46V94", PKG, dpkg_status=os.path.join(self.dir, "dpkg", "status"),
            share_dir=os.path.join(self.dir, "share"), modules_file=os.path.join(self.dir, "modules.json"),
            os_release=os.path.join(self.dir, "os-release"), devicetree=os.path.join(self.dir, "dt"),
            ota_file=os.path.join(self.dir, "ota.json"), ip_reader=lambda: "192.168.1.13",
            root=os.path.join(self.dir, "root"))

    def test_status_shape(self):
        status = self.build()
        self.assertEqual(list(status), ["platform", "app_id", "version", "local", "agent", "controller",
                                        "hardware", "os", "ip", "modules", "ota", "pending"])
        self.assertEqual(status, {
            "platform": "linux", "app_id": "GS-QNE46V94", "version": "1.2.3", "local": False,
            "agent": "1.8.0", "controller": "Moduline L4", "hardware": "Moduline IV V3.06",
            "os": "bookworm", "ip": "192.168.1.13",
            "modules": [{"slot": 1, "article": "20200206", "sw": "2.2.0"}],
            "ota": {"target": "application", "state": "done", "version": "1.2.3",
                    "req": "m-0123456789abcdef", "install": "now", "reason": None},
            "pending": None})
        json.dumps(status)

    def test_a_release_candidate_is_named_as_the_suite_names_it(self):
        path = os.path.join(self.dir, "status-rc")
        with open(path, "w", newline="\n") as f:
            f.write("Package: gocontroll-application\nStatus: install ok installed\nVersion: 1.3.0~rc1\n")
        self.assertEqual(gd.dpkg_installed_version(PKG, path), "1.3.0-rc1")

    def test_pending_names_what_waits(self):
        pending = os.path.join(self.dir, "pending.json")
        gd.write_json_atomic(pending, {"version": "1.3.0-rc2", "req": "a-1"})
        status = gd.build_status(
            "GS-QNE46V94", PKG, dpkg_status=os.path.join(self.dir, "nothing"),
            share_dir=os.path.join(self.dir, "share"), modules_file=os.path.join(self.dir, "modules.json"),
            os_release=os.path.join(self.dir, "os-release"), devicetree=os.path.join(self.dir, "dt"),
            ota_file=os.path.join(self.dir, "ota.json"), pending_file=pending, ip_reader=lambda: None)
        self.assertEqual(status["pending"], "1.3.0-rc2")
        gd.write_json_atomic(pending, {"version": "nonsense", "req": "a-1"})
        self.assertIsNone(gd.build_status(
            "GS-QNE46V94", PKG, dpkg_status=os.path.join(self.dir, "nothing"),
            share_dir=os.path.join(self.dir, "share"), modules_file=os.path.join(self.dir, "modules.json"),
            os_release=os.path.join(self.dir, "os-release"), devicetree=os.path.join(self.dir, "dt"),
            ota_file=os.path.join(self.dir, "ota.json"), pending_file=pending, ip_reader=lambda: None)["pending"])

    def test_before_the_first_update(self):
        status = self.build(ota=False, installed=False)
        self.assertIsNone(status["ota"])
        self.assertIsNone(status["version"])
        self.assertFalse(status["local"])


if __name__ == "__main__":
    unittest.main()
