"""The enrolment without HTTP: the body of POST /fleet, the files, the owner proof and its limits."""

import base64
import copy
import json
import os
import stat
import tempfile
import unittest
from unittest import mock

import support

gd = support.go_deploy()

SERIAL = "D1AE-B001-B001-A001"
KEY = bytes([0x99, 0x01, 0x0D, 0x04, 0x5A])
BROKER_PASSWORD = "0123456789abcdef0123456789abcdef"
# Made-up values: the example vector of the README.
PASSWORD = "Abcdefgh23456789XYZk"
NONCE = "000102030405060708090a0b0c0d0e0f"
PROOF = "7b3ec98dc714db0ab3b06402d430c59b5d5eb2c72a9b756dbc22e10c4333a345"
POSIX = os.name == "posix"


def body(**changes):
    out = {
        "v": 1, "app_id": "GS-QNE46V94", "serial": SERIAL,
        "broker": {"host": "gs-qne46v94.mqtt.gocontroll.tech", "port": 8884, "password": BROKER_PASSWORD},
        "apt": {"url": "https://deploy.gocontroll.tech/GS-QNE46V94/apt", "suite": "fleet", "component": "main",
                "key": base64.b64encode(KEY).decode()},
        "config_password": PASSWORD,
    }
    for pointer, value in changes.items():
        *parents, key = pointer.split("__")
        target = out
        for parent in parents:
            target = target[parent]
        if value is KeyError:
            target.pop(key)
        else:
            target[key] = value
    return out


def raw(**changes):
    return json.dumps(body(**changes)).encode("utf-8")


def refusal(data):
    try:
        gd.parse_enrolment(data)
    except gd.Refusal as r:
        return r
    raise AssertionError("the body should be refused")


class Controller(unittest.TestCase):
    """A controller in a temporary directory: every path of the endpoint points into it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.root = self.tmp.name
        self.addCleanup(self.tmp.cleanup)
        self.paths = {
            "CONFIG_PATH": os.path.join(d, "etc", "go-deploy", "go-deploy.conf"),
            "CONFIG_PASSWORD_FILE": os.path.join(d, "etc", "go-deploy", "config-password"),
            "ENROLMENT_OPEN_FILE": os.path.join(d, "run", "go-deploy-enrolment-open"),
            "APT_KEYRING_FILE": os.path.join(d, "etc", "apt", "keyrings", "gocontroll-fleet.gpg"),
            "APT_PREFERENCES_FILE": os.path.join(d, "etc", "apt", "preferences.d", "gocontroll-fleet"),
            "APT_AUTH_LEFTOVER": os.path.join(d, "etc", "apt", "auth.conf.d", "gocontroll-fleet.conf"),
            "DEFAULT_APT_LIST": os.path.join(d, "etc", "apt", "sources.list.d", "gocontroll-fleet.list"),
            "ELF_FILE": os.path.join(d, "simulink", "GOcontroll_Linux.elf"),
            "A2L_FILE": os.path.join(d, "simulink", "GOcontroll_Linux.a2l"),
            "DEVICETREE_DIR": os.path.join(d, "dt"),
            "OS_RELEASE_FILE": os.path.join(d, "os-release"),
        }
        for name, value in self.paths.items():
            p = mock.patch.object(gd, name, value)
            p.start()
            self.addCleanup(p.stop)
        os.makedirs(os.path.join(d, "run"))
        self.serial = SERIAL
        self.commands = []
        self.now = [1000.0]
        self.wall = [1_800_000_000.0]
        self.is_busy = False
        self.enrolled = []
        self.endpoint = gd.Endpoint(runner=self.runner, clock=lambda: self.now[0], wall=lambda: self.wall[0],
                                    busy=lambda: self.is_busy, on_enrolled=lambda: self.enrolled.append(1))

    def runner(self, argv, timeout, env=None):
        self.commands.append(argv)
        if argv[:2] == ["go-sn", "read"]:
            return (0, self.serial + "\n") if self.serial else (1, "")
        if argv[:2] == ["systemctl", "is-active"]:
            return 3, ""
        return 0, ""

    def path(self, name):
        return self.paths[name]

    def read(self, name):
        with open(self.path(name), "rb") as f:
            return f.read()

    def mode(self, name):
        return stat.S_IMODE(os.stat(self.path(name)).st_mode)

    def write(self, name, data=b"x"):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "wb") as f:
            f.write(data)

    def enrol(self, peer="192.168.1.50", **changes):
        return self.endpoint.enrol(peer, gd.parse_enrolment(raw(**changes)))

    def refused(self, peer="192.168.1.50", **changes):
        with self.assertRaises(gd.Refusal) as ctx:
            self.enrol(peer, **changes)
        return ctx.exception

    def proof(self, peer="192.168.1.50", password=PASSWORD):
        nonce = self.endpoint.nonce(peer)["nonce"]
        return gd.config_proof(password, bytes.fromhex(nonce))

    def re_enrol(self, peer="192.168.1.50", password=PASSWORD, **changes):
        changes.setdefault("config_password", KeyError)
        changes.setdefault("proof", self.proof(peer, password))
        return self.enrol(peer, **changes)


class BodyTests(unittest.TestCase):
    def test_a_valid_body(self):
        e = gd.parse_enrolment(raw())
        self.assertEqual((e.app_id, e.serial), ("GS-QNE46V94", SERIAL))
        self.assertEqual((e.broker_host, e.broker_port, e.broker_password),
                         ("gs-qne46v94.mqtt.gocontroll.tech", 8884, BROKER_PASSWORD))
        self.assertEqual((e.apt_url, e.apt_host, e.apt_suite, e.apt_component, e.apt_key),
                         ("https://deploy.gocontroll.tech/GS-QNE46V94/apt", "deploy.gocontroll.tech", "fleet", "main", KEY))
        self.assertEqual((e.config_password, e.proof), (PASSWORD, None))
        e = gd.parse_enrolment(raw(config_password=KeyError, proof=PROOF))
        self.assertEqual((e.config_password, e.proof), (None, PROOF))
        e = gd.parse_enrolment(raw(config_password=KeyError))  # neither: the controller says which it needs
        self.assertEqual((e.config_password, e.proof), (None, None))

    def test_the_extremes_pass(self):
        for changes in (
            {"apt__key": base64.b64encode(bytes([0xC6, 0x52, 0x04])).decode()},
            {"apt__key": base64.b64encode(bytes([0x99]) + bytes(gd.HTTP_MAX_KEY - 1)).decode()},
            {"apt__url": "https://deploy.gocontroll.tech:8443/"},
            {"apt__url": "https://a.b/A-z_0.9~/x/"},
            {"app_id": "a"}, {"app_id": "A" + "b.-_" * 7 + "123"}, {"serial": "0"},
            {"broker__host": "a.b"}, {"broker__host": "a" * 63 + ".x-1.example"},
            {"broker__port": 1}, {"broker__port": 65535},
            {"apt__suite": "bookworm-fleet.1_x"},
        ):
            gd.parse_enrolment(raw(**changes))

    def test_every_field_is_required(self):
        for pointer in ("v", "app_id", "serial", "broker", "broker__host", "broker__port", "broker__password",
                        "apt", "apt__url", "apt__suite", "apt__component", "apt__key"):
            r = refusal(raw(**{pointer: KeyError}))
            name = pointer.replace("__", ".")
            self.assertEqual((r.status, r.code, r.field, r.message), (400, "invalid", name, name + " is missing"))

    def test_not_a_json_object(self):
        whole = raw()
        for data in (b"", b"{", whole + b"x", b"\xff\xfe", b"[]", b"null", b'"x"', b"1",
                     b'{"v":NaN}', b'{"v":1,"v":1}', whole[:-1] + b',"serial":"X"}',
                     b"[" * 100000 + b"]" * 100000):
            r = refusal(data)
            self.assertEqual((r.status, r.code), (400, "json"), data[:30])
            self.assertNotIn("\n", r.message)

    def test_the_version_of_the_body(self):
        for bad in ("1", 1.0, True, None, [1]):
            self.assertEqual(refusal(raw(v=bad)).field, "v")
        r = refusal(raw(v=2))
        self.assertEqual((r.status, r.code, r.field), (400, "version", "v"))

    def test_an_unknown_field_is_refused_never_ignored(self):
        for pointer, field in (("lockdown", "lockdown"), ("broker__username", "broker.username"),
                               ("apt__password", "apt.password"), ("firewall", "firewall")):
            r = refusal(raw(**{pointer: {"ssh": False}}))
            self.assertEqual((r.status, r.code, r.field), (400, "unknown_field", field))
        # A name that could be anything comes back harmless and short.
        r = refusal(json.dumps(dict(body(), **{"x\n\x1b[31m" + "y" * 200: 1})).encode())
        self.assertNotIn("\n", r.message)
        self.assertNotIn("\x1b", r.message)
        self.assertLess(len(r.field), 70)

    def test_wrong_types(self):
        for pointer, value in (("broker", "x"), ("apt", []), ("app_id", 7), ("apt__key", None),
                               ("broker__port", "8884"), ("broker__port", 8884.0), ("broker__port", True),
                               ("broker__port", 0), ("broker__port", 65536), ("broker__port", -1),
                               ("config_password", 1), ("proof", ["x"])):
            r = refusal(raw(**{pointer: value}))
            self.assertEqual((r.status, r.code, r.field), (400, "invalid", pointer.replace("__", ".")), (pointer, value))

    def test_patterns(self):
        cases = {
            "app_id": ["", "-x", "a b", "a/b", "a" * 33, "GS\n", "GS-QNE46V94\n", "ü", "a;b", "a\"b", "a%b"],
            "serial": ["", ".x", "a b", "../x", "a" * 33, "x\r", "a\x00b", "a#b", "a+b"],
            "broker__host": ["", "localhost", "A.b", "a..b", "-a.b", "a-.b", "a.b.", "a b.c", "192.168.1.1", "1.2.3.4",
                             "a" * 64 + ".b", "x.y\n", "a_b.c", "a.b/c", "a.b:8883", ("a" * 60 + ".") * 5 + "nl"],
            "broker__password": ["", "0123456789abcdef0123456789abcde", BROKER_PASSWORD + "0", BROKER_PASSWORD.upper(),
                                 " " + BROKER_PASSWORD, BROKER_PASSWORD + "\n", "g" * 32],
            "apt__url": ["", "http://deploy.gocontroll.tech/x", "https://deploy.gocontroll.tech", "https:///x",
                         "https://user@deploy.gocontroll.tech/x", "https://user:pw@deploy.gocontroll.tech/x",
                         "https://deploy.gocontroll.tech/x?y=1", "https://deploy.gocontroll.tech/x#y",
                         "https://deploy.gocontroll.tech/x y", "https://deploy.gocontroll.tech/x\n",
                         "https://DEPLOY.gocontroll.tech/x", "https://deploy.gocontroll.tech:99999/x",
                         "https://deploy.gocontroll.tech:0/x", "https://deploy.gocontroll.tech/../x",
                         "https://deploy.gocontroll.tech/a/./b", "https://deploy.gocontroll.tech//x",
                         "https://192.168.1.1/x", "https://a/x", "https://deploy.gocontroll.tech/x\"",
                         "https://deploy.gocontroll.tech/x]", "https://deploy.gocontroll.tech/" + "a" * 600],
            "apt__suite": ["", "Fleet", "a b", "a/b", "-x", "a" * 33, "fleet\n", "fleet]"],
            "apt__component": ["", "Main", "a b", "../x", "main\n"],
            "apt__key": ["", "not base64!", "mQ=", " mQE=", "mQE=\n",
                         base64.b64encode(b"-----BEGIN PGP PUBLIC KEY BLOCK-----").decode(),
                         base64.b64encode(bytes([0x98, 1, 2])).decode(),
                         base64.b64encode(bytes([0x99]) + bytes(gd.HTTP_MAX_KEY)).decode()],
            "config_password": ["", PASSWORD[:-1], PASSWORD + "a", PASSWORD[:-1] + "l", PASSWORD[:-1] + "I",
                                PASSWORD[:-1] + "O", PASSWORD[:-1] + "0", PASSWORD[:-1] + "1", PASSWORD[:-1] + "\n",
                                PASSWORD[:-1] + " ", PASSWORD[:-1] + "%"],
        }
        for pointer, values in cases.items():
            for value in values:
                r = refusal(raw(**{pointer: value}))
                self.assertEqual((r.status, r.code, r.field), (400, "invalid", pointer.replace("__", ".")),
                                 (pointer, value))
                self.assertNotIn("\n", r.message)
        for value in ("", PROOF[:-1], PROOF + "0", PROOF.upper(), PROOF[:-1] + "g", PROOF[:-1] + "\n"):
            r = refusal(raw(config_password=KeyError, proof=value))
            self.assertEqual((r.code, r.field), ("invalid", "proof"), value)

    def test_a_password_and_a_proof_do_not_go_together(self):
        self.assertEqual(refusal(raw(proof=PROOF)).field, "proof")

    def test_a_refusal_never_repeats_a_secret(self):
        for changes in ({"broker__password": "SECRETSECRET"}, {"config_password": "SECRETSECRET"},
                        {"config_password": KeyError, "proof": "SECRETSECRET"}, {"apt__key": "SECRETSECRET!"}):
            r = refusal(raw(**changes))
            self.assertNotIn("SECRET", json.dumps(r.body()))

    def test_an_enrolment_is_never_printed_with_its_passwords(self):
        text = repr(gd.parse_enrolment(raw()))
        self.assertNotIn(BROKER_PASSWORD, text)
        self.assertNotIn(PASSWORD, text)


class ProofTests(unittest.TestCase):
    def test_the_vector_of_the_readme(self):
        self.assertEqual(gd.config_proof(PASSWORD, bytes.fromhex(NONCE)), PROOF)

    def test_the_password_pattern_is_the_alphabet_of_the_suite(self):
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"  # newConfigPassword
        for c in alphabet:
            self.assertTrue(gd.RE_CONFIG_PASSWORD.fullmatch(c * 20), c)
        for c in "IOl01 -_\n":
            self.assertFalse(gd.RE_CONFIG_PASSWORD.fullmatch(c * 20), c)


class GuardTests(unittest.TestCase):
    def test_five_wrong_proofs_then_a_wait_that_doubles_and_stops_at_15_minutes(self):
        guard, now = gd.ProofGuard(), 0.0
        waits = []
        for _ in range(4):
            guard.failed("a", now)
            self.assertEqual(guard.waiting("a", now), 0)
        for _ in range(8):
            guard.failed("a", now)
            waits.append(guard.waiting("a", now))
            self.assertEqual(guard.admit("a", now), waits[-1])
            now += waits[-1]
            self.assertEqual(guard.waiting("a", now), 0)
        self.assertEqual(waits, [30, 60, 120, 240, 480, 900, 900, 900])

    def test_the_wait_is_of_one_address(self):
        guard = gd.ProofGuard()
        for _ in range(9):
            guard.failed("attacker", 0.0)
        self.assertGreater(guard.waiting("attacker", 0.0), 0)
        self.assertEqual(guard.waiting("owner", 0.0), 0)
        self.assertEqual(guard.admit("owner", 0.0), 0)

    def test_a_right_proof_forgets_the_wrong_ones(self):
        guard = gd.ProofGuard()
        for _ in range(4):
            guard.failed("a", 0.0)
        guard.succeeded("a")
        for _ in range(4):
            guard.failed("a", 0.0)
        self.assertEqual(guard.waiting("a", 0.0), 0)

    def test_all_addresses_together_are_slowed_to_one_per_second(self):
        guard = gd.ProofGuard()
        admitted = sum(1 for i in range(1000) if guard.admit("10.0.%d.%d" % (i // 250, i % 250), 0.0) == 0)
        self.assertEqual(admitted, gd.PROOF_BURST)
        self.assertEqual(guard.admit("owner", 0.0), 1)  # one second, not for good
        self.assertEqual(guard.admit("owner", 1.0), 0)
        self.assertEqual(guard.admit("owner", 1.0), 1)
        # an hour of trying from ever new addresses: one a second, no more
        admitted = sum(1 for i in range(36000) if guard.admit("x%d" % i, 2.0 + i / 10.0) == 0)
        self.assertLessEqual(admitted, 3600 + gd.PROOF_BURST)

    def test_the_table_of_addresses_is_bounded(self):
        guard = gd.ProofGuard()
        for i in range(gd.PROOF_PEERS * 4):
            guard.failed("peer%d" % i, float(i))
        self.assertLessEqual(len(guard._peers), gd.PROOF_PEERS)


class StateTests(Controller):
    def test_blank_is_no_password_and_no_settings(self):
        self.assertEqual(self.endpoint.enrolment_state(), "open")
        info = self.endpoint.info()
        self.assertEqual(info["fleet"], {"mode": "blank", "app_id": None, "broker": None, "agent": gd.VERSION,
                                         "hasPassword": False, "enrolment": "open"})

    def test_settings_without_a_password_are_closed(self):
        self.write("CONFIG_PATH", b"[mqtt]\nbroker = 10.0.0.1\nport = 28741\npassword = hunter2\n"
                                  b"[agent]\nserial_number = X\napp_id = APP\n")
        self.assertEqual(self.endpoint.enrolment_state(), "closed")
        fleet = self.endpoint.info()["fleet"]
        self.assertEqual((fleet["mode"], fleet["app_id"], fleet["broker"], fleet["hasPassword"], fleet["enrolment"]),
                         ("legacy", "APP", "10.0.0.1:28741", False, "closed"))
        self.assertNotIn("hunter2", json.dumps(self.endpoint.info()))
        r = self.refused()
        self.assertEqual((r.status, r.code), (403, "closed"))
        self.assertFalse(os.path.exists(self.path("CONFIG_PASSWORD_FILE")))

    def test_root_opens_it_for_half_an_hour_and_for_one_enrolment(self):
        self.write("CONFIG_PATH", b"[agent]\nserial_number = X\napp_id = APP\n")
        self.write("ENROLMENT_OPEN_FILE", b"")
        os.utime(self.path("ENROLMENT_OPEN_FILE"), (self.wall[0], self.wall[0]))
        self.assertEqual(self.endpoint.enrolment_state(), "open")
        self.wall[0] += gd.ENROLMENT_OPEN_LIFETIME + 1
        self.assertEqual(self.endpoint.enrolment_state(), "closed")
        self.wall[0] -= gd.ENROLMENT_OPEN_LIFETIME + 100  # the clock went back: not open either
        self.assertEqual(self.endpoint.enrolment_state(), "closed")
        self.wall[0] += 200
        self.enrol()
        self.assertFalse(os.path.exists(self.path("ENROLMENT_OPEN_FILE")))
        self.assertEqual(self.endpoint.enrolment_state(), "proof")

    def test_the_commands_of_root(self):
        with mock.patch("builtins.print"):
            self.assertEqual(gd.main(["open-enrolment"]), 0)
            self.assertTrue(os.path.isfile(self.path("ENROLMENT_OPEN_FILE")))
            if POSIX:
                self.assertEqual(self.mode("ENROLMENT_OPEN_FILE"), 0o600)
            self.assertEqual(gd.main(["open-enrolment"]), 0)  # again: a new half hour
            self.assertEqual(gd.main(["close-enrolment"]), 0)
            self.assertFalse(os.path.exists(self.path("ENROLMENT_OPEN_FILE")))
            self.assertEqual(gd.main(["close-enrolment"]), 0)
            self.assertEqual(gd.main(["--version"]), 0)
            self.assertEqual(gd.main(["something"]), 2)

    def test_a_password_file_that_is_not_one_is_a_password_nobody_knows(self):
        for data in (b"", b"short\n", b"\xff" * 20, (PASSWORD + PASSWORD).encode()):
            self.write("CONFIG_PASSWORD_FILE", data)
            self.assertEqual(gd.read_config_password(self.path("CONFIG_PASSWORD_FILE")), (True, None))
            self.assertEqual(self.endpoint.enrolment_state(), "proof")
            nonce = self.endpoint.nonce("192.168.1.50")["nonce"]
            r = self.refused(config_password=KeyError, proof=gd.config_proof(data.decode("latin-1").strip(), bytes.fromhex(nonce)))
            self.assertEqual((r.status, r.code), (403, "proof"))
        os.remove(self.path("CONFIG_PASSWORD_FILE"))
        os.mkdir(self.path("CONFIG_PASSWORD_FILE"))
        self.assertEqual(gd.read_config_password(self.path("CONFIG_PASSWORD_FILE")), (True, None))

    @unittest.skipUnless(POSIX, "file modes and owners")
    def test_a_password_file_of_another_user_is_not_used_and_an_open_one_is_closed(self):
        self.write("CONFIG_PASSWORD_FILE", PASSWORD.encode() + b"\n")
        os.chmod(self.path("CONFIG_PASSWORD_FILE"), 0o644)
        self.assertEqual(gd.read_config_password(self.path("CONFIG_PASSWORD_FILE")), (True, PASSWORD))
        self.assertEqual(self.mode("CONFIG_PASSWORD_FILE"), 0o600)
        real = os.lstat(self.path("CONFIG_PASSWORD_FILE"))
        fake = os.stat_result(tuple(real[:4]) + (1000,) + tuple(real[5:10]))
        with mock.patch.object(gd, "_euid", return_value=0), mock.patch.object(gd.os, "lstat", return_value=fake):
            self.assertEqual(gd.read_config_password(self.path("CONFIG_PASSWORD_FILE")), (True, None))


class FirstEnrolmentTests(Controller):
    def test_it_writes_the_settings_and_sets_the_password(self):
        self.write("APT_AUTH_LEFTOVER", b"machine x login y password z\n")
        info = self.enrol()
        self.assertEqual(info["fleet"], {"mode": "fleet", "app_id": "GS-QNE46V94",
                                         "broker": "gs-qne46v94.mqtt.gocontroll.tech:8884", "agent": gd.VERSION,
                                         "hasPassword": True, "enrolment": "proof"})
        self.assertEqual(self.read("CONFIG_PASSWORD_FILE"), PASSWORD.encode() + b"\n")
        self.assertEqual(self.read("APT_KEYRING_FILE"), KEY)
        self.assertEqual(self.read("APT_PREFERENCES_FILE").decode(),
                         'Package: *\nPin: origin "deploy.gocontroll.tech"\nPin-Priority: -1\n\n'
                         'Package: gocontroll-application\nPin: origin "deploy.gocontroll.tech"\nPin-Priority: 100\n')
        self.assertEqual(self.read("DEFAULT_APT_LIST").decode(),
                         "deb [arch=arm64 signed-by=%s] https://deploy.gocontroll.tech/GS-QNE46V94/apt fleet main\n"
                         % self.path("APT_KEYRING_FILE"))
        self.assertEqual(self.read("CONFIG_PATH").decode(),
                         "[mqtt]\nbroker = gs-qne46v94.mqtt.gocontroll.tech\nport = 8884\ntls = yes\n"
                         "username = %s\npassword = %s\n\n[agent]\nserial_number = %s\napp_id = GS-QNE46V94\n"
                         "topic_prefix = gocontroll\n\n[apt]\npackage = gocontroll-application\nlist = %s\n"
                         % (SERIAL, BROKER_PASSWORD, SERIAL, self.path("DEFAULT_APT_LIST")))
        # No apt login any more, and the one of an earlier enrolment is gone.
        self.assertFalse(os.path.exists(self.path("APT_AUTH_LEFTOVER")))
        # go-deploy reads what it wrote as fleet mode.
        with mock.patch.object(gd, "_is_abs_normalised", return_value=True):
            cfg = gd.load_config(self.path("CONFIG_PATH"))
        self.assertEqual((cfg.mode, cfg.serial, cfg.app_id, cfg.broker, cfg.port, cfg.tls, cfg.password),
                         ("fleet", SERIAL, "GS-QNE46V94", "gs-qne46v94.mqtt.gocontroll.tech", 8884, True, BROKER_PASSWORD))
        # Nothing is left beside the files (no temporary file).
        for directory, _dirs, files in os.walk(os.path.join(self.root, "etc")):
            for name in files:
                self.assertFalse(name.startswith("."), os.path.join(directory, name))

    @unittest.skipUnless(POSIX, "file modes")
    def test_the_modes_of_the_files(self):
        self.enrol()
        self.assertEqual({name: oct(self.mode(name)) for name in (
            "CONFIG_PASSWORD_FILE", "CONFIG_PATH", "APT_KEYRING_FILE", "APT_PREFERENCES_FILE", "DEFAULT_APT_LIST")},
            {"CONFIG_PASSWORD_FILE": "0o600", "CONFIG_PATH": "0o600", "APT_KEYRING_FILE": "0o644",
             "APT_PREFERENCES_FILE": "0o644", "DEFAULT_APT_LIST": "0o644"})

    @unittest.skipUnless(POSIX, "file modes")
    def test_a_file_has_its_mode_before_it_has_its_contents(self):
        seen = []
        real = os.replace

        def replace(tmp, path):
            seen.append((os.path.basename(path), stat.S_IMODE(os.stat(tmp).st_mode)))
            return real(tmp, path)

        with mock.patch.object(gd.os, "replace", replace):
            self.enrol()
        self.assertIn(("go-deploy.conf", 0o600), seen)

    def test_the_order_of_the_files(self):
        self.assertEqual([path for path, _mode, _data in gd.enrolment_files(gd.parse_enrolment(raw()))],
                         [self.path("APT_PREFERENCES_FILE"), self.path("APT_KEYRING_FILE"),
                          self.path("DEFAULT_APT_LIST"), self.path("CONFIG_PATH")])

    def test_it_needs_the_password_and_takes_no_proof(self):
        r = self.refused(config_password=KeyError)
        self.assertEqual((r.status, r.code, r.field), (400, "invalid", "config_password"))
        r = self.refused(config_password=KeyError, proof=PROOF)
        self.assertEqual((r.status, r.code), (409, "no_password"))
        r = self.assertRaises(gd.Refusal, self.endpoint.nonce, "192.168.1.50")
        self.assertFalse(os.path.exists(self.path("CONFIG_PATH")))
        self.assertFalse(os.path.exists(self.path("CONFIG_PASSWORD_FILE")))

    def test_another_controller_is_refused(self):
        r = self.refused(serial="D1AE-B001-B001-A002")
        self.assertEqual((r.status, r.code), (409, "serial"))
        self.serial = None
        self.assertEqual(self.refused().code, "no_serial")
        self.serial = "not a serial\n; rm -rf"
        self.assertEqual(self.refused().code, "no_serial")
        self.assertFalse(os.path.exists(self.path("CONFIG_PASSWORD_FILE")))

    def test_not_while_an_update_runs(self):
        self.is_busy = True
        r = self.refused()
        self.assertEqual((r.status, r.code), (409, "updating"))
        self.assertFalse(os.path.exists(self.path("CONFIG_PASSWORD_FILE")))

    def test_one_enrolment_at_a_time(self):
        self.endpoint._enrolling.acquire()
        r = self.refused()
        self.assertEqual((r.status, r.code), (409, "enrolling"))
        self.endpoint._enrolling.release()
        self.enrol()

    def test_who_comes_second_needs_the_proof(self):
        self.enrol()
        before = self.read("CONFIG_PATH")
        r = self.refused(peer="192.168.1.66", config_password="Zyxwvuts98765432ABCd", app_id="GS-ATTACKER")
        self.assertEqual((r.status, r.code), (409, "has_password"))
        self.assertEqual(self.read("CONFIG_PASSWORD_FILE"), PASSWORD.encode() + b"\n")
        self.assertEqual(self.read("CONFIG_PATH"), before)

    def test_the_password_is_made_whole_or_not_and_never_over_another(self):
        self.write("CONFIG_PASSWORD_FILE", b"")
        os.remove(self.path("CONFIG_PASSWORD_FILE"))
        gd.write_file_new(self.path("CONFIG_PASSWORD_FILE"), 0o600, b"first\n")
        with self.assertRaises(FileExistsError):
            gd.write_file_new(self.path("CONFIG_PASSWORD_FILE"), 0o600, b"second\n")
        self.assertEqual(self.read("CONFIG_PASSWORD_FILE"), b"first\n")
        self.assertEqual(os.listdir(os.path.dirname(self.path("CONFIG_PASSWORD_FILE"))), ["config-password"])

    def test_a_failure_halfway_leaves_the_controller_as_it_was(self):
        self.write("APT_PREFERENCES_FILE", b"old pin\n")
        real = gd.write_file_atomic

        def failing(path, mode, data):
            if path == self.path("DEFAULT_APT_LIST"):
                raise OSError(28, "No space left on device")
            return real(path, mode, data)

        with mock.patch.object(gd, "write_file_atomic", failing), self.assertLogs("go-deploy", "ERROR"):
            r = self.refused()
        self.assertEqual((r.status, r.code), (500, "write"))
        self.assertIn("Nothing was changed", r.message)
        self.assertEqual(self.read("APT_PREFERENCES_FILE"), b"old pin\n")
        for name in ("APT_KEYRING_FILE", "DEFAULT_APT_LIST", "CONFIG_PATH", "CONFIG_PASSWORD_FILE"):
            self.assertFalse(os.path.exists(self.path(name)), name)
        self.assertEqual(self.endpoint.enrolment_state(), "open")
        self.enrol()  # and it can be done again

    def test_a_value_never_reaches_a_path_or_a_line_of_its_own(self):
        e = gd.parse_enrolment(raw())
        for path, _mode, _data in gd.enrolment_files(e):
            self.assertIn(path, self.paths.values())
        text = b"".join(data for path, _m, data in gd.enrolment_files(e) if path != self.path("APT_KEYRING_FILE")).decode()
        self.assertEqual(text.count("\n"), 7 + 1 + 15)  # the pin, the source, the settings: no line more


class ProofEnrolmentTests(Controller):
    def setUp(self):
        super().setUp()
        self.enrol()

    def test_a_nonce(self):
        answer = self.endpoint.nonce("192.168.1.50")
        self.assertEqual((answer["serial"], answer["expires_in"]), (SERIAL, 120))
        self.assertRegex(answer["nonce"], r"\A[0-9a-f]{32}\Z")
        self.assertNotEqual(answer["nonce"], self.endpoint.nonce("192.168.1.50")["nonce"])

    def test_re_enrolment_with_the_proof(self):
        info = self.re_enrol(app_id="GS-AB12CD34", broker__host="gs-ab12cd34.mqtt.gocontroll.tech")
        self.assertEqual((info["fleet"]["app_id"], info["fleet"]["broker"]),
                         ("GS-AB12CD34", "gs-ab12cd34.mqtt.gocontroll.tech:8884"))
        self.assertEqual(self.read("CONFIG_PASSWORD_FILE"), PASSWORD.encode() + b"\n")  # the password stays

    def test_without_a_proof_or_with_a_new_password(self):
        r = self.refused(config_password=KeyError)
        self.assertEqual((r.status, r.code, r.field), (400, "invalid", "proof"))
        r = self.refused()
        self.assertEqual((r.status, r.code), (409, "has_password"))

    def test_without_a_nonce(self):
        r = self.refused(config_password=KeyError, proof=PROOF)
        self.assertEqual((r.status, r.code), (409, "nonce"))

    def test_a_proof_is_used_once(self):
        proof = self.proof()
        self.enrol(config_password=KeyError, proof=proof)
        r = self.refused(config_password=KeyError, proof=proof)  # replayed
        self.assertEqual((r.status, r.code), (409, "nonce"))
        self.endpoint.nonce("192.168.1.50")  # and it is not the proof of the next nonce
        r = self.refused(config_password=KeyError, proof=proof)
        self.assertEqual((r.status, r.code), (403, "proof"))

    def test_a_wrong_proof_uses_the_nonce_up_too(self):
        nonce = self.endpoint.nonce("192.168.1.50")["nonce"]
        with self.assertLogs("go-deploy", "WARNING") as logs:
            r = self.refused(config_password=KeyError, proof="0" * 64)
        self.assertEqual((r.status, r.code), (403, "proof"))
        self.assertNotIn(nonce, "".join(logs.output))
        right = gd.config_proof(PASSWORD, bytes.fromhex(nonce))
        self.assertNotIn(right, json.dumps(r.body()))  # no oracle: the answer says nothing of the right one
        r = self.refused(config_password=KeyError, proof=right)
        self.assertEqual((r.status, r.code), (409, "nonce"))

    def test_a_nonce_lasts_two_minutes(self):
        proof = self.proof()
        self.now[0] += gd.NONCE_LIFETIME + 0.1
        r = self.refused(config_password=KeyError, proof=proof)
        self.assertEqual((r.status, r.code), (409, "nonce"))
        proof = self.proof()
        self.now[0] += gd.NONCE_LIFETIME - 1
        self.enrol(config_password=KeyError, proof=proof)

    def test_a_nonce_is_of_the_address_that_asked(self):
        proof = self.proof(peer="192.168.1.50")
        r = self.refused(peer="192.168.1.66", config_password=KeyError, proof=proof)
        self.assertEqual((r.status, r.code), (409, "nonce"))
        # another address asking for nonces does not take the owner's away
        for i in range(gd.NONCE_PEERS - 1):
            self.endpoint.nonce("192.168.2.%d" % i)
        self.enrol(peer="192.168.1.50", config_password=KeyError, proof=proof)
        self.assertLessEqual(len(self.endpoint._nonces), gd.NONCE_PEERS)

    def test_the_table_of_nonces_is_bounded(self):
        for i in range(gd.NONCE_PEERS * 3):
            self.endpoint.nonce("10.0.%d.%d" % (i // 250, i % 250))
        self.assertEqual(len(self.endpoint._nonces), gd.NONCE_PEERS)
        self.now[0] += gd.NONCE_LIFETIME + 1
        self.endpoint.nonce("192.168.1.50")
        self.assertEqual(len(self.endpoint._nonces), 1)

    def test_a_proof_of_another_password_or_another_nonce(self):
        with self.assertLogs("go-deploy", "WARNING"):
            self.assertEqual(self.refused(config_password=KeyError, proof=self.proof(password="Zyxwvuts98765432ABCd")).code, "proof")
            self.endpoint.nonce("192.168.1.50")
            self.assertEqual(self.refused(config_password=KeyError, proof=PROOF).code, "proof")

    def test_wrong_proofs_make_an_address_wait_and_never_for_good(self):
        attacker, owner = "192.168.1.66", "192.168.1.50"
        with self.assertLogs("go-deploy", "WARNING"):
            for _ in range(gd.PROOF_FREE):
                self.endpoint.nonce(attacker)
                self.assertEqual(self.refused(peer=attacker, config_password=KeyError, proof="0" * 64).code, "proof")
                self.now[0] += 2
        r = self.assertRaises(gd.Refusal, self.endpoint.nonce, attacker)
        with self.assertRaises(gd.Refusal) as ctx:
            self.endpoint.nonce(attacker)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (429, "locked"))
        self.assertTrue(0 < ctx.exception.retry_after <= 30)
        # The owner, at another address, is not held up by it.
        self.re_enrol(peer=owner)
        # Nor at the same address, once the wait is over: the right proof passes and wipes the slate.
        self.now[0] += 31
        self.re_enrol(peer=attacker)
        self.assertEqual(self.endpoint.guard.waiting(attacker, self.now[0]), 0)

    def test_a_locked_address_cannot_use_a_nonce_it_still_had(self):
        peer = "192.168.1.66"
        with self.assertLogs("go-deploy", "WARNING"):
            for _ in range(gd.PROOF_FREE):
                self.endpoint.nonce(peer)
                self.refused(peer=peer, config_password=KeyError, proof="0" * 64)
        value = gd.secrets.token_bytes(16)
        self.endpoint._nonces[peer] = (value, self.now[0] + 60)
        r = self.refused(peer=peer, config_password=KeyError, proof=gd.config_proof(PASSWORD, value))
        self.assertEqual((r.status, r.code), (429, "locked"))
        self.assertIn(peer, self.endpoint._nonces)  # not used up by a refusal that looked at nothing

    def test_nothing_is_written_for_a_wrong_proof(self):
        before = {name: self.read(name) for name in ("CONFIG_PATH", "APT_KEYRING_FILE", "DEFAULT_APT_LIST")}
        self.endpoint.nonce("192.168.1.66")
        with self.assertLogs("go-deploy", "WARNING"):
            self.refused(peer="192.168.1.66", config_password=KeyError, proof="f" * 64, app_id="GS-ATTACKER",
                         apt__key=base64.b64encode(bytes([0x99, 0x66])).decode())
        self.assertEqual({name: self.read(name) for name in before}, before)

    def test_the_proof_is_compared_in_constant_time(self):
        with mock.patch.object(gd.hmac, "compare_digest", wraps=gd.hmac.compare_digest) as compare:
            self.re_enrol()
        self.assertEqual(compare.call_count, 1)


class InfoTests(Controller):
    def test_info(self):
        os.makedirs(self.path("DEVICETREE_DIR"))
        for name, value in (("platform", b"Moduline L4\x00"), ("hardware", b"Moduline IV V3.06\x00")):
            with open(os.path.join(self.path("DEVICETREE_DIR"), name), "wb") as f:
                f.write(value)
        self.write("OS_RELEASE_FILE", b'PRETTY_NAME="Debian"\nVERSION_CODENAME=trixie\n')
        self.write("ELF_FILE", b"\x7fELF" + bytes(96))
        self.write("A2L_FILE", b'/begin MOD_PAR ""\n  EPK "build 42"\n/end MOD_PAR\n'
                               b"/begin IF_DATA XCP\n/begin XCP_ON_TCP_IP\n 0x0100 0xC352\n ADDRESS \"127.0.0.1\"\n/end XCP_ON_TCP_IP\n")
        info = self.endpoint.info()
        self.assertEqual(list(info), ["server", "controller", "application", "fleet", "system"])
        self.assertEqual(info["server"], {"name": "go-deploy", "version": gd.VERSION, "api": 3,
                                          "enrolment": {"v": 1, "blocks": ["broker", "apt", "services", "credentials", "variables"]}})
        self.assertEqual({k: info["controller"][k] for k in ("platform", "hardware", "serial")},
                         {"platform": "Moduline L4", "hardware": "Moduline IV V3.06", "serial": SERIAL})
        self.assertIsInstance(info["controller"]["hostname"], str)
        self.assertFalse(info["application"]["running"])
        self.assertEqual(info["application"]["elf"]["size"], 100)
        self.assertEqual((info["application"]["a2l"]["epk"], info["application"]["a2l"]["xcp_port"]), ("build 42", 50002))
        self.assertGreater(info["application"]["a2l"]["modified"], 0)
        self.assertEqual(info["system"], {"debian": "trixie"})
        json.dumps(info)

    def test_what_is_not_there_is_null(self):
        self.serial = None
        info = self.endpoint.info()
        self.assertEqual(info["controller"]["platform"], None)
        self.assertEqual(info["controller"]["serial"], None)
        self.assertEqual(info["application"], {"running": False, "elf": None, "a2l": None})
        self.assertEqual(info["system"], {"debian": None})

    def test_never_a_password(self):
        self.enrol()
        text = json.dumps(self.endpoint.info())
        self.assertNotIn(BROKER_PASSWORD, text)
        self.assertNotIn(PASSWORD, text)

    def test_a2l_facts(self):
        for text, expected in ((b"", (None, None)), (b'EPK "x"', ("x", None)), (b'EPKX "x"', (None, None)),
                               (b"/begin XCP_ON_TCP_IP 256 50002", (None, 50002)),
                               (b"/begin XCP_ON_TCP_IP 256 99999", (None, None)),
                               (b"/begin XCP_ON_TCP_IP 256 nonsense", (None, None)),
                               (b"/begin XCP_ON_TCP_IP", (None, None))):
            self.write("A2L_FILE", text)
            self.assertEqual(gd.a2l_facts(self.path("A2L_FILE")), expected, text)

    def test_the_application(self):
        self.endpoint.application("stop")
        self.endpoint.application("start")
        self.assertIn(["systemctl", "stop", "go-simulink"], self.commands)
        self.assertIn(["systemctl", "start", "go-simulink"], self.commands)
        with self.assertRaises(gd.Refusal):
            self.endpoint.application("restart; reboot")
        self.assertEqual(sum(1 for c in self.commands if c[0] == "systemctl" and c[1] not in ("is-active", "start", "stop")), 0)
        self.endpoint._runner = lambda argv, timeout, env=None: (1, "")
        with self.assertRaises(gd.Refusal) as ctx:
            self.endpoint.application("start")
        self.assertEqual((ctx.exception.status, ctx.exception.code), (500, "systemctl"))


class SupervisorTests(Controller):
    def test_a_blank_controller_has_no_agent(self):
        supervisor = gd.Supervisor(self.path("CONFIG_PATH"))
        self.assertIsNone(supervisor.make_agent())
        self.assertFalse(supervisor.busy())

    def test_a_config_that_cannot_be_used_is_no_reason_to_stop(self):
        self.write("CONFIG_PATH", b"[agent]\napp_id = APP\n")
        with self.assertLogs("go-deploy", "ERROR"):
            self.assertIsNone(gd.Supervisor(self.path("CONFIG_PATH")).make_agent())

    def test_after_an_enrolment_it_runs_the_fleet(self):
        """Blank → the enrolment writes the settings → the supervisor starts the fleet agent."""
        supervisor = gd.Supervisor(self.path("CONFIG_PATH"))
        agents = []

        class Agent:
            terminated = False

            def __init__(self, cfg):
                self.cfg = cfg
                agents.append(self)

            def busy(self):
                return False

            def stop(self):
                pass

            def run(self, signals=True):
                assert signals is False
                supervisor.stop()

        self.endpoint.on_enrolled = supervisor.request_reload
        import threading
        import time
        with mock.patch.object(gd, "FleetAgent", Agent), mock.patch.object(gd.signal, "signal"), \
                mock.patch.object(gd, "_is_abs_normalised", return_value=True):
            thread = threading.Thread(target=supervisor.run, daemon=True)
            thread.start()
            time.sleep(0.2)
            self.assertEqual(agents, [])  # blank: it waits
            self.enrol()
            self.endpoint.on_enrolled()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual([(a.cfg.mode, a.cfg.app_id) for a in agents], [("fleet", "GS-QNE46V94")])


if __name__ == "__main__":
    unittest.main()
