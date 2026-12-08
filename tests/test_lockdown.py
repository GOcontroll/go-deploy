"""The lock-down of an enrolment (1.8.0): the blocks services, credentials and variables.

Every program go-deploy would start is a fake that keeps its state in files of a temporary
directory (the accounts, sudo's rule, sshd's settings, the units), so the order of the steps, every
point where one can fail and what is on disk after it are tested without root and on any system.
What only a real system can show (useradd, PAM, sudo, sshd) is in tests/real/.
"""

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import stat
import threading
import unittest
from unittest import mock

import support
from test_enrolment import PASSWORD, POSIX, SERIAL, Controller, raw, refusal

gd = support.go_deploy()

USER = "fleet-b001"
LOGIN_PASSWORD = "Xk3mQ9vTz7LpR2wYc8Nd"  # made up
OTHER_PASSWORD = "Bn6HsW4eJq9ZtU2xVm5K"
SERVICES = {"upload_server": False, "node_red": True, "web_ui": True, "ssh": True}
CREDENTIALS = {"username": USER, "password": LOGIN_PASSWORD}
ALL_UNITS = ("go-upload-server.service", "nodered.service", "go-web-ui.service", "ssh.service")
FACTORY_PASSWORD = "factory-default"  # made up: what the image gives its second login is not repeated here
FACTORY_PASS_HASH = "d39eb9fc399b84f811f4cdfbd5fb1d369bbeb1736a3f0feb07ef66520169d8bb"  # SHA-256 of "factory-passkey", also made up
WEBUI_REPO = os.path.join(os.path.dirname(support.ROOT), "go-web-ui", "ModulineWebUI", "handlers", "parameters.py")

WEBUI_CONF = """#the ip the server listens on
ip=0.0.0.0
#the port the server listens on
port=5000
#set pass_hash with a sha256 of your passkey
pass_hash=d39eb9fc399b84f811f4cdfbd5fb1d369bbeb1736a3f0feb07ef66520169d8bb
#blacklist services which are not allowed to be switched with the web UI, comma seperated list
service_blacklist=
#generate a new ssl certificate/key when this program is executed
ssl_gen=false
#set ssl_key with a path to your ssl key, does nothing if ssl_gen is true
ssl_key=
#set ssl_cert with a path to your ssl certificate, does nothing if ssl_gen is true
ssl_cert=
"""
NODERED_SETTINGS = """module.exports = {
    flowFile: "flows.json",
    adminAuth: {
        "type": "credentials",
        "users": [{ "username": "GOcontroll", "password": "$2a$08$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ01234", "permissions": "*" }]
    },
    uiPort: process.env.PORT || 1880,
}
"""


def fake_crypt(phrase, setting):
    """crypt(3) for the tests: a hash that is the same for the same phrase and never shows it."""
    digest = hashlib.sha256(("salt:" + phrase).encode()).digest()
    if setting.startswith("$2"):
        return "$2b$08$" + base64.b64encode(digest * 2, b"./").decode()[:53]
    return "$6$fake$" + digest.hex()


def fake_bcrypt(password):
    return fake_crypt(password, "$2b$")


class Crash(BaseException):
    """The power goes at this point: nothing after it runs, also no clean-up."""


class Fleet(Controller):
    """A controller as the image leaves it: root and GOcontroll with a password everybody knows, the
    four services installed and on, go-web-ui on plain HTTP, Node-RED with its default login."""

    def setUp(self):
        super().setUp()
        d = self.root
        extra = {
            "LOCKDOWN_FILE": os.path.join(d, "etc", "go-deploy", "lockdown.json"),
            "PASSWD_FILE": os.path.join(d, "etc", "passwd"),
            "SHADOW_FILE": os.path.join(d, "etc", "shadow"),
            "GROUP_FILE": os.path.join(d, "etc", "group"),
            "NOLOGIN_FILE": os.path.join(d, "etc", "nologin"),
            "SUDOERS_FILE": os.path.join(d, "etc", "sudoers.d", "gocontroll-fleet"),
            "SSHD_DROPIN": os.path.join(d, "etc", "ssh", "sshd_config.d", "00-gocontroll-fleet.conf"),
            "SSHD_RUN_DIR": os.path.join(d, "run", "sshd"),
            "ROOT_KEYS_FILE": os.path.join(d, "root", ".ssh", "authorized_keys"),
            "WEBUI_CONF": os.path.join(d, "etc", "go_webui.conf"),
            "NODERED_SETTINGS": os.path.join(d, "root", ".node-red", "settings.js"),
            "APP_CONFIG_FILE": os.path.join(d, "etc", "gocontroll", "config.json"),
            "APP_PARAMS_FILE": os.path.join(d, "etc", "gocontroll", "parameters.js"),
            "LEGACY_APP_CONFIG": os.path.join(d, "usr", "moduline", "application", "config.json"),
            "LEGACY_APP_PARAMS": os.path.join(d, "usr", "moduline", "application", "parameters.js"),
            "LEGACY_SIMULINK_DIR": os.path.join(d, "etc", "go-simulink"),
        }
        self.paths.update(extra)
        for name, value in list(extra.items()) + [("crypt_hash", fake_crypt), ("bcrypt_hash", fake_bcrypt)]:
            p = mock.patch.object(gd, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.write("PASSWD_FILE", b"root:x:0:0:root:/root:/bin/bash\ndaemon:x:1:1:daemon:/usr/sbin:/usr/sbin/nologin\n"
                                  b"GOcontroll:x:1000:1000:GOcontroll:/home/GOcontroll:/bin/bash\n")
        self.write("SHADOW_FILE", ("root:%s:20000:0:99999:7:::\ndaemon:*:20000:0:99999:7:::\n"
                                   "GOcontroll:%s:20000:0:99999:7:::\n"
                                   % (fake_crypt("root", ""), fake_crypt(FACTORY_PASSWORD, ""))).encode())
        self.write("GROUP_FILE", b"root:x:0:\nsudo:x:27:GOcontroll\nGOcontroll:x:1000:\n")
        self.write("WEBUI_CONF", WEBUI_CONF.encode())
        self.write("NODERED_SETTINGS", NODERED_SETTINGS.encode())
        os.makedirs(os.path.dirname(self.path("SUDOERS_FILE")))
        self.tools = {"useradd", "usermod", "userdel", "chpasswd", "visudo", "sudo", "sshd", "openssl", "node"}
        self.units = {unit: {"load": "loaded", "enabled": True, "active": True} for unit in ALL_UNITS}
        self.failing = {}  # the start of a command line → (exit code, output)
        self.crash_at = None  # the number of the lock-down command at which the power goes
        self.calls = []  # (argv, input) of every program of the lock-down, in order
        self.restarted = []
        self.sshd_reloads = 0
        self.sshd_extra = []  # lines sshd -T adds
        self.node_ok = True
        self.synced = 0
        self.endpoint.lockdown = gd.Lockdown(runner=self.runner, which=self.which, sync=self.sync)

    # ── The fakes ──
    def which(self, tool):
        return "/usr/bin/" + tool if tool in self.tools else None

    def sync(self):
        self.synced += 1

    def lines(self, name):
        try:
            return self.read(name).decode().splitlines()
        except FileNotFoundError:
            return []

    def put_lines(self, name, lines):
        self.write(name, ("\n".join(lines) + "\n").encode() if lines else b"")

    def shadow(self, user):
        for line in self.lines("SHADOW_FILE"):
            if line.split(":")[0] == user:
                return line.split(":")[1]
        return None

    def set_shadow(self, user, hashed):
        self.put_lines("SHADOW_FILE", [":".join([f[0], hashed] + f[2:]) if f[0] == user else ":".join(f)
                                       for f in (line.split(":") for line in self.lines("SHADOW_FILE"))])

    def accounts(self):
        return [line.split(":")[0] for line in self.lines("PASSWD_FILE")]

    def runner(self, argv, timeout, env=None, input=None, cwd=None):  # noqa: A002
        if argv[0] in ("go-sn",) or argv[:3] == ["systemctl", "is-active", "--quiet"] and argv[3] == "go-simulink":
            return super().runner(argv, timeout, env)
        number = len(self.calls)
        self.calls.append((list(argv), input))
        if self.crash_at is not None and number >= self.crash_at:
            raise Crash()
        for start, answer in self.failing.items():
            if " ".join(argv).startswith(start):
                return answer
        program, args = argv[0], argv[1:]
        if program == "useradd":
            user = args[-1]
            if user in self.accounts():
                return 9, "useradd: user exists"
            self.put_lines("PASSWD_FILE", self.lines("PASSWD_FILE") + ["%s:x:1001:1001:GOcontroll fleet:/home/%s:/bin/bash" % (user, user)])
            self.put_lines("SHADOW_FILE", self.lines("SHADOW_FILE") + ["%s:!:20000:0:99999:7:::" % user])
            self.put_lines("GROUP_FILE", self.lines("GROUP_FILE") + ["%s:x:1001:" % user])
            return 0, ""
        if program == "userdel":
            user = args[-1]
            for name in ("PASSWD_FILE", "SHADOW_FILE", "GROUP_FILE"):
                self.put_lines(name, [line for line in self.lines(name) if line.split(":")[0] != user])
            return 0, ""
        if program == "chpasswd":
            user, _colon, secret = input.rstrip("\n").partition(":")
            self.set_shadow(user, secret if args == ["-e"] else fake_crypt(secret, ""))
            return 0, ""
        if program == "usermod":
            hashed = self.shadow(args[1])
            self.set_shadow(args[1], "!" + hashed if args[0] == "-L" else hashed.lstrip("!"))
            return 0, ""
        if program == "visudo":
            if "-f" in args:
                with open(args[-1], "rb") as f:
                    return (0, "parsed OK") if b"ALL=(ALL:ALL) ALL" in f.read() else (1, "syntax error")
            return 0, "/etc/sudoers: parsed OK\n%s: parsed OK\n" % gd.SUDOERS_FILE if os.path.exists(gd.SUDOERS_FILE) \
                else "/etc/sudoers: parsed OK\n"
        if program == "sudo":
            user = args[-1]
            rule = "%s ALL=(ALL:ALL) ALL" % user
            if os.path.exists(gd.SUDOERS_FILE) and rule in self.read("SUDOERS_FILE").decode():
                return 0, "User %s may run the following commands on moduline:\n    (ALL : ALL) ALL\n" % user
            return 0, "User %s is not allowed to run sudo on moduline.\n" % user
        if program == "sshd":
            if args[0] == "-t":
                return 0, ""
            closed = os.path.exists(gd.SSHD_DROPIN) and b"PermitRootLogin no" in self.read("SSHD_DROPIN")
            return 0, "\n".join(["port 22", "permitrootlogin %s" % ("no" if closed else "yes"),
                                 "passwordauthentication yes", "usepam yes"] + self.sshd_extra) + "\n"
        if program == "node":
            return (0, "") if self.node_ok and ('username: "%s"' % args[-1]) in self.read("NODERED_SETTINGS").decode() else (1, "")
        if program == "systemctl":
            verb, unit = args[0], args[-1]
            state = self.units.get(unit)
            if verb == "show":
                return 0, (state["load"] if state else "not-found") + "\n"
            if state is None:
                return 5, "Unit %s not found." % unit
            if verb in ("is-active", "is-enabled"):
                return (0 if state["active" if verb == "is-active" else "enabled"] else 3), ""
            if verb in ("enable", "disable"):
                state["enabled"] = state["active"] = verb == "enable"
                return 0, ""
            if verb == "reload":
                self.sshd_reloads += 1
                return 0, ""
            if verb == "try-restart":
                if state["active"]:
                    self.restarted.append(unit)
                return 0, ""
        return 0, ""

    # ── What a test asks ──
    def programs(self):
        return [" ".join(argv[:3]) for argv, _input in self.calls]

    def tree(self):
        """Everything on the controller's disk, and the state of its services."""
        out = {}
        for folder, _dirs, names in os.walk(self.root):
            for name in names:
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    out[os.path.relpath(path, self.root)] = f.read()
        return out, json.dumps(self.units, sort_keys=True)

    def root_open(self):
        return gd.crypt_verify("root", self.shadow("root") or "!")

    def fleet_login_works(self, user=USER, password=LOGIN_PASSWORD):
        sudo = os.path.exists(gd.SUDOERS_FILE) and ("%s ALL=(ALL:ALL) ALL" % user) in self.read("SUDOERS_FILE").decode()
        return user in self.accounts() and gd.crypt_verify(password, self.shadow(user) or "!") and sudo

    def lock(self, **blocks):
        blocks.setdefault("credentials", dict(CREDENTIALS))
        return self.enrol(**blocks)

    def start_over(self):
        """The same controller, freshly flashed."""
        self.doCleanups()
        self.setUp()

    def restarted_go_deploy(self):
        """go-deploy starts again (the power came back); the Suite sends its enrolment again."""
        self.crash_at = None
        self.endpoint = gd.Endpoint(runner=self.runner, clock=lambda: self.now[0], wall=lambda: self.wall[0])
        self.endpoint.lockdown = gd.Lockdown(runner=self.runner, which=self.which, sync=self.sync)
        return self.re_enrol if self.endpoint.enrolment_state() == "proof" else self.enrol

    def locked_refusal(self, **blocks):
        blocks.setdefault("credentials", dict(CREDENTIALS))
        return self.refused(**blocks)


# ══ The body ══════════════════════════════════════════════════════════════════════════════════════

class BlockBodyTests(unittest.TestCase):
    def test_the_blocks_are_optional(self):
        e = gd.parse_enrolment(raw())
        self.assertEqual((e.services, e.username, e.password, e.variables), (None, None, None, None))
        e = gd.parse_enrolment(raw(services=SERVICES, credentials=CREDENTIALS, variables={"A_1": "x", "_b": ""}))
        self.assertEqual(e.services, SERVICES)
        self.assertEqual((e.username, e.password), (USER, LOGIN_PASSWORD))
        self.assertEqual(e.variables, [("A_1", "x"), ("_b", "")])

    def test_info_names_the_blocks(self):
        self.assertEqual(gd.ENROLMENT_BLOCKS, ("broker", "apt", "services", "credentials", "variables"))
        self.assertEqual(gd.VERSION, "1.8.0")

    def test_services_names_all_four_as_true_or_false(self):
        for name in SERVICES:
            r = refusal(raw(services={k: v for k, v in SERVICES.items() if k != name}))
            self.assertEqual((r.status, r.code, r.field), (400, "invalid", "services." + name))
            for bad in (1, 0, "on", None, [True]):
                r = refusal(raw(services=dict(SERVICES, **{name: bad})))
                self.assertEqual((r.code, r.field), ("invalid", "services." + name), bad)
        r = refusal(raw(services=dict(SERVICES, bluetooth=False)))
        self.assertEqual((r.code, r.field), ("unknown_field", "services.bluetooth"))
        self.assertEqual(refusal(raw(services=[True])).field, "services")

    def test_the_login(self):
        for name in ("abc", "a" + "b" * 31, "fleet-b001", "f_1-x"):
            gd.parse_enrolment(raw(credentials={"username": name, "password": LOGIN_PASSWORD}))
        for name in ("ab", "a" * 33, "Fleet", "1abc", "-abc", "ab c", "ab:c", "ab\nc", "root", "gocontroll", "a.b", "", 7, None,
                     "abc\n", "ab/c", "ab$c"):
            r = refusal(raw(credentials={"username": name, "password": LOGIN_PASSWORD}))
            self.assertEqual((r.status, r.code, r.field), (400, "invalid", "credentials.username"), name)
        for password in ("A" * 16, "a1" * 32):
            gd.parse_enrolment(raw(credentials={"username": USER, "password": password}))
        for password in ("A" * 15, "A" * 65, "abcdefgh ijklmnop", "abcdefgh:ijklmnop", "abcdefgh\nijklmnop", "abcdefghijklmnop\n",
                         "abcdefghijklmnöp", 'abcdefgh"ijklmnop', "", 1, None):
            r = refusal(raw(credentials={"username": USER, "password": password}))
            self.assertEqual((r.status, r.code, r.field), (400, "invalid", "credentials.password"), password)
        self.assertEqual(refusal(raw(credentials={"username": USER})).field, "credentials.password")
        self.assertEqual(refusal(raw(credentials={"password": LOGIN_PASSWORD})).field, "credentials.username")
        r = refusal(raw(credentials=dict(CREDENTIALS, uid=0)))
        self.assertEqual((r.code, r.field), ("unknown_field", "credentials.uid"))

    def test_variables(self):
        gd.parse_enrolment(raw(variables={}))
        gd.parse_enrolment(raw(variables={"N%d" % i: "x" for i in range(gd.VARIABLES_MAX)}))
        r = refusal(raw(variables={"N%d" % i: "x" for i in range(gd.VARIABLES_MAX + 1)}))
        self.assertEqual((r.code, r.field), ("invalid", "variables"))
        for name in ("1A", "", "A-B", "A.B", "A B", "A\n", "é", "A" * 65, "a/b", "..", "A\"B"):
            r = refusal(raw(variables={name: "x"}))
            self.assertEqual((r.status, r.code, r.field), (400, "invalid", "variables"), name)
            self.assertNotIn("\n", r.message)
        for value in (1, None, True, ["x"], {"a": "b"}):
            self.assertEqual(refusal(raw(variables={"A": value})).field, "variables.A")
        gd.parse_enrolment(raw(variables={"A": "x" * gd.VARIABLE_VALUE_MAX}))
        self.assertEqual(refusal(raw(variables={"A": "x" * (gd.VARIABLE_VALUE_MAX + 1)})).field, "variables.A")
        self.assertEqual(refusal(raw(variables=[["A", "x"]])).field, "variables")

    def test_a_value_survives_or_is_refused(self):
        for value in ('say "hi"', "back\\slash", "two\nlines", "a\ttab", "\\n is not a newline", '\\"', "\\\\", "ünï→✓ 😀",
                      "'single'", "${HOME} `x` $(y)", "trailing\\", "a,b", "}", "//", ""):
            self.assertIsNone(gd.variable_value_problem(value), value)
        for value in ("carriage\rreturn", "nul\x00", "esc\x1b[0m", "del\x7f", "c1\x85", "ls\u2028", "ps\u2029", "\ud800"):
            self.assertIsNotNone(gd.variable_value_problem(value), repr(value))
        # Half a surrogate pair can be sent as JSON and cannot be written: refused at the door.
        r = refusal(raw().replace(b'"v": 1', b'"v": 1, "variables": {"A": "\\ud800"}'))
        self.assertEqual((r.status, r.code, r.field), (400, "invalid", "variables.A"))

    def test_a_refusal_never_repeats_a_secret(self):
        for changes in ({"credentials": {"username": USER, "password": LOGIN_PASSWORD + " "}},
                        {"credentials": {"username": "Bad Name", "password": LOGIN_PASSWORD}},
                        {"variables": {"KEY": "secret\rvalue"}}):
            r = refusal(raw(**changes))
            text = json.dumps(r.body())
            self.assertNotIn(LOGIN_PASSWORD, text)
            self.assertNotIn("secret", text)
            self.assertNotIn("Bad Name", text)

    def test_an_enrolment_is_never_printed_with_its_secrets(self):
        e = gd.parse_enrolment(raw(credentials=CREDENTIALS, variables={"KEY": "secretvalue"}))
        self.assertNotIn(LOGIN_PASSWORD, repr(e))
        self.assertNotIn("secretvalue", repr(e))


# ══ Variables ═════════════════════════════════════════════════════════════════════════════════════

def port_of_the_parser(text):
    """go-web-ui's parser of parameters.js (handlers/parameters.py at 6cafa7d), copied here so the
    round trip is tested where its repository is not checked out."""
    line = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*:\s*process\.env\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"')
    return [{"alias": m.group(1), "env": m.group(2),
             "value": (m.group(3).replace('\\\\', '\x00').replace('\\"', '"').replace('\\n', '\n')
                       .replace('\\t', '\t').replace('\x00', '\\'))} for m in line.finditer(text)]


def webui_parameters(test):
    """go-web-ui's own handlers/parameters.py from the repository next to this one, pointed at the
    files of the test; None where that repository is not there (the release workflow)."""
    if not os.path.isfile(WEBUI_REPO):
        return None
    from pathlib import Path
    loader = importlib.machinery.SourceFileLoader("webui_parameters", WEBUI_REPO)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("webui_parameters", loader))
    loader.exec_module(module)
    module.CONFIG_DIR = Path(os.path.dirname(test.path("APP_CONFIG_FILE")))
    module.CONFIG_PATH = Path(test.path("APP_CONFIG_FILE"))
    module.PARAMS_PATH = Path(test.path("APP_PARAMS_FILE"))
    module.LEGACY_APP_DIR = Path(os.path.dirname(test.path("LEGACY_APP_CONFIG")))
    module.LEGACY_APP_CONFIG = Path(test.path("LEGACY_APP_CONFIG"))
    module.LEGACY_APP_PARAMS = Path(test.path("LEGACY_APP_PARAMS"))
    module.LEGACY_SIMULINK_DIR = Path(test.path("LEGACY_SIMULINK_DIR"))
    return module


HARD = {"QUOTE": 'say "hi"', "BACKSLASH": "C:\\dir\\name", "NEWLINE": "two\nlines", "TAB": "a\tb", "NOT_NEWLINE": "\\n",
        "MIXED": '\\"\\\\"\n\\t\t"', "UNICODE": "ünï→✓ 😀", "EMPTY": "", "SHELL": "$(reboot) `x` ${y}; rm -rf /",
        "JS": '" + require("child_process").execSync("id") + "', "CLOSE": '"}; process.exit(1); //', "END": "ends\\"}


class VariablesTests(Fleet):
    def test_both_tables_byte_for_byte(self):
        answer = self.enrol(variables={"MQTT_ID": "a1b2c3d4e5", "LATITUDE": "51.9", "NOTE": 'say "hi"\n\\'})
        self.assertEqual(answer["applied"], {"variables": {"written": 3}})
        self.assertEqual(self.read("APP_CONFIG_FILE"),
                         b'{\n    "MQTT_ID": "a1b2c3d4e5",\n    "LATITUDE": "51.9",\n    "NOTE": "say \\"hi\\"\\n\\\\"\n}\n')
        self.assertEqual(self.read("APP_PARAMS_FILE"),
                         b'module.exports = {\nMQTT_ID: process.env.MQTT_ID = "a1b2c3d4e5",\n'
                         b'LATITUDE: process.env.LATITUDE = "51.9",\nNOTE: process.env.NOTE = "say \\"hi\\"\\n\\\\"\n}\n')
        self.assertEqual(self.calls, [])  # no program is started for the variables

    def test_every_other_key_and_line_stays(self):
        self.write("APP_CONFIG_FILE", b'{"old": "1", "number": 5, "flag": true, "nothing": null, "MQTT_ID": "before"}')
        self.write("APP_PARAMS_FILE", b'module.exports = {\nold: process.env.OLD_ENV = "kept",\n'
                                      b'MQTT_ID: process.env.OTHER = "x",\nx: process.env.MQTT_ID = "y",\nlast: process.env.LAST = "z"\n}\n')
        self.enrol(variables={"MQTT_ID": "new", "ADDED": "1"})
        # As go-web-ui saves it: every value a string, the order kept, the new key at the end.
        self.assertEqual(json.loads(self.read("APP_CONFIG_FILE")),
                         {"old": "1", "number": "5", "flag": "true", "nothing": "", "MQTT_ID": "new", "ADDED": "1"})
        self.assertEqual(list(json.loads(self.read("APP_CONFIG_FILE"))), ["old", "number", "flag", "nothing", "MQTT_ID", "ADDED"])
        self.assertEqual(self.read("APP_PARAMS_FILE"),
                         b'module.exports = {\nold: process.env.OLD_ENV = "kept",\nMQTT_ID: process.env.MQTT_ID = "new",\n'
                         b'last: process.env.LAST = "z",\nADDED: process.env.ADDED = "1"\n}\n')

    def test_hard_values_come_back_through_go_web_uis_parser(self):
        self.enrol(variables=HARD)
        text = self.read("APP_PARAMS_FILE").decode("utf-8")
        self.assertEqual({e["env"]: e["value"] for e in port_of_the_parser(text)}, HARD)
        self.assertEqual([e["alias"] for e in port_of_the_parser(text)], list(HARD))
        self.assertEqual(json.loads(self.read("APP_CONFIG_FILE")), HARD)
        self.assertEqual(text.count("\n"), len(HARD) + 2)  # one line each: no value broke out of its own
        self.assertEqual([(a, v) for a, _e, v in gd.parse_parameters(text)], list(HARD.items()))

    def test_through_go_web_uis_own_code(self):
        webui = webui_parameters(self)
        if webui is None:
            self.skipTest("the repository go-web-ui is not next to this one")
        self.write("APP_CONFIG_FILE", b'{"old": 5}')
        self.write("APP_PARAMS_FILE", b'module.exports = {\nold: process.env.OLD = "k\\"ept"\n}\n')
        self.enrol(variables=HARD)
        # What go-web-ui reads is what was sent ...
        self.assertEqual(webui.get_config(), dict({"old": "5"}, **HARD))
        read = webui.get_env_parameters()
        self.assertEqual({e["env"]: e["value"] for e in read}, dict({"OLD": 'k"ept'}, **HARD))
        # ... and what it would write back is these files, byte for byte.
        params, config = self.read("APP_PARAMS_FILE"), self.read("APP_CONFIG_FILE")
        self.assertEqual(webui._format_params(read).encode("utf-8"), params)
        self.assertEqual((json.dumps(webui.get_config(), indent=4) + "\n").encode("utf-8"), config)
        if POSIX:  # on Windows its write_text turns every newline into CR LF
            webui.save_env_parameters(read)
            webui.save_config(webui.get_config())
            self.assertEqual((self.read("APP_PARAMS_FILE"), self.read("APP_CONFIG_FILE")), (params, config))
        # The two functions go-deploy carries are go-web-ui's.
        for value in list(HARD.values()) + ["\\\\n", '\\\\"', "a\\\\\\tb"]:
            self.assertEqual(gd.js_escape(value), webui._escape_js(value))
            self.assertEqual(gd.js_unescape(gd.js_escape(value)), value)
            self.assertEqual(webui._unescape_js(webui._escape_js(value)), value)
        self.assertEqual(gd.RE_PARAMS_LINE.pattern, webui._PARAMS_LINE.pattern)

    def test_the_old_places_are_kept_in_step_where_they_exist(self):
        self.write("LEGACY_APP_CONFIG", b'{"legacy": "1"}')
        self.write("LEGACY_APP_PARAMS", b'module.exports = {\nlegacy: process.env.LEGACY = "1"\n}\n')
        os.makedirs(self.path("LEGACY_SIMULINK_DIR"))
        for name, data in (("MQTT_ID", b"old"), ("untouched", b"same")):
            with open(os.path.join(self.path("LEGACY_SIMULINK_DIR"), name), "wb") as f:
                f.write(data)
        self.enrol(variables={"MQTT_ID": "new", "OTHER": "x"})
        # A first write starts from the old places, as go-web-ui's first read does.
        self.assertEqual(json.loads(self.read("APP_CONFIG_FILE")),
                         {"legacy": "1", "MQTT_ID": "new", "untouched": "same", "OTHER": "x"})
        self.assertEqual(self.read("LEGACY_APP_CONFIG"), self.read("APP_CONFIG_FILE"))
        self.assertEqual(self.read("LEGACY_APP_PARAMS"), self.read("APP_PARAMS_FILE"))
        self.assertIn(b'legacy: process.env.LEGACY = "1"', self.read("APP_PARAMS_FILE"))
        simulink = self.path("LEGACY_SIMULINK_DIR")
        with open(os.path.join(simulink, "MQTT_ID"), "rb") as f:
            self.assertEqual(f.read(), b"new")
        self.assertEqual(sorted(os.listdir(simulink)), ["MQTT_ID", "untouched"])  # no new file there

    def test_without_the_old_places_none_is_made(self):
        self.enrol(variables={"A": "1"})
        for name in ("LEGACY_APP_CONFIG", "LEGACY_APP_PARAMS", "LEGACY_SIMULINK_DIR"):
            self.assertFalse(os.path.exists(self.path(name)))

    def test_an_enrolment_run_again_overwrites_and_one_without_the_block_leaves_them(self):
        self.enrol(variables={"A": "1", "B": "2"})
        self.write("APP_CONFIG_FILE", b'{\n    "A": "changed in the Web UI",\n    "B": "2",\n    "C": "added there"\n}\n')
        before = self.read("APP_CONFIG_FILE"), self.read("APP_PARAMS_FILE")
        self.assertNotIn("applied", self.re_enrol())
        self.assertEqual((self.read("APP_CONFIG_FILE"), self.read("APP_PARAMS_FILE")), before)
        self.re_enrol(variables={"A": "1"})
        self.assertEqual(json.loads(self.read("APP_CONFIG_FILE")), {"A": "1", "B": "2", "C": "added there"})

    def test_a_table_that_cannot_be_read_is_not_overwritten(self):
        for broken in (b"not json", b"[1, 2]", b"\xff\xfe"):
            self.write("APP_CONFIG_FILE", broken)
            r = self.refused(variables={"A": "1"})
            self.assertEqual((r.status, r.code, r.field, r.step), (500, "variables", "variables", "read"))
            self.assertEqual(self.read("APP_CONFIG_FILE"), broken)
            self.assertFalse(os.path.exists(self.path("APP_PARAMS_FILE")))
            self.assertFalse(os.path.exists(self.path("CONFIG_PATH")))  # the whole enrolment was put back
            self.assertEqual(self.endpoint.enrolment_state(), "open")

    def test_a_failure_halfway_puts_every_file_back(self):
        self.write("APP_CONFIG_FILE", b'{"old": "1"}')
        before = self.tree()
        real = gd.write_file_atomic

        def failing(path, mode, data, owner=None):
            if path == self.path("APP_PARAMS_FILE"):
                raise OSError(28, "No space left on device")
            real(path, mode, data, owner)

        with mock.patch.object(gd, "write_file_atomic", failing):
            r = self.refused(variables={"A": "secretvalue"})
        self.assertEqual((r.status, r.code, r.step), (500, "variables", "write"))
        self.assertIn("Everything was put back", r.message)
        self.assertNotIn("secretvalue", json.dumps(r.body()))
        self.assertEqual(self.tree(), before)

    def test_a_value_is_never_logged_or_answered(self):
        with self.assertLogs("go-deploy", level="DEBUG") as logs:
            answer = self.enrol(variables={"BROKER_PASSWORD": "s3cretValue", "ID": "idvalue99"})
        for text in ("\n".join(logs.output), json.dumps(answer)):
            self.assertNotIn("s3cretValue", text)
            self.assertNotIn("idvalue99", text)

    @unittest.skipUnless(POSIX, "file modes")
    def test_the_files_keep_their_mode(self):
        self.enrol(variables={"A": "1"})
        self.assertEqual(self.mode("APP_CONFIG_FILE"), 0o644)  # as go-web-ui makes them
        os.chmod(self.path("APP_CONFIG_FILE"), 0o600)
        self.re_enrol(variables={"A": "2"})
        self.assertEqual(self.mode("APP_CONFIG_FILE"), 0o600)

    @unittest.skipUnless(POSIX, "symbolic links")
    def test_a_link_is_not_followed(self):
        target = os.path.join(self.root, "elsewhere")
        with open(target, "wb") as f:
            f.write(b"{}")
        os.makedirs(os.path.dirname(self.path("APP_CONFIG_FILE")))
        os.symlink(target, self.path("APP_CONFIG_FILE"))
        r = self.refused(variables={"A": "1"})
        self.assertEqual((r.code, r.step), ("variables", "read"))
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"{}")


# ══ The login: the order, the check, the way back ═════════════════════════════════════════════════

class CloseTests(Fleet):
    def test_the_order_of_the_steps(self):
        answer = self.lock(services=SERVICES)
        self.assertEqual(self.programs(), [
            "useradd --create-home --user-group",            # the login ...
            "chpasswd",
            "visudo -c -f",                                  # ... with root rights, the rule checked alone first
            "visudo -c",
            "sudo -n -l",                                    # the check: sudo, sshd
            "sshd -T -C",
            "node -e " + gd.NODERED_CHECK,                   # the programs: Node-RED's settings load
            "sshd -t",                                       # root over SSH: parses, then a reload
            "systemctl is-active --quiet",
            "systemctl reload ssh.service",
            "sshd -T -C",                                    # is it closed for root
            "sudo -n -l",                                    # the check once more, as it will be
            "sshd -T -C",
            "usermod -L root",                               # only now: the passwords everybody knows
            "usermod -L GOcontroll",
            "systemctl show --property=LoadState",           # and the services
            "systemctl disable --now",
            "systemctl show --property=LoadState",
            "systemctl enable --now",
            "systemctl try-restart nodered.service",
            "systemctl show --property=LoadState",
            "systemctl enable --now",
            "systemctl try-restart go-web-ui.service",
            "systemctl show --property=LoadState",
            "systemctl enable --now",
        ])
        self.assertEqual(self.synced, 2)  # the new login is on disk before root is locked, and the lock after
        self.assertEqual(answer["applied"]["credentials"], {
            "account": "created", "sudo": True, "logins_closed": ["root", "GOcontroll"],
            "root": {"password": "locked", "ssh": "closed", "keys": 0}, "web_ui": "set", "node_red": "set"})
        self.assertEqual(answer["applied"]["services"], {
            "upload_server": {"state": "off"}, "node_red": {"state": "on"}, "web_ui": {"state": "on"}, "ssh": {"state": "on"}})
        self.assertEqual(answer["fleet"]["mode"], "fleet")

    def test_what_is_on_the_controller_afterwards(self):
        self.lock()
        self.assertFalse(self.root_open())
        self.assertTrue(self.shadow("root").startswith("!"))
        self.assertTrue(self.shadow("GOcontroll").startswith("!"))
        self.assertFalse(gd.crypt_verify(FACTORY_PASSWORD, self.shadow("GOcontroll")))
        self.assertTrue(self.fleet_login_works())
        self.assertEqual(self.read("SUDOERS_FILE").decode().splitlines()[-1], USER + " ALL=(ALL:ALL) ALL")
        self.assertEqual(self.read("SSHD_DROPIN").decode().splitlines()[-1], "PermitRootLogin no")
        self.assertEqual(json.loads(self.read("LOCKDOWN_FILE")), {"user": USER, "retired": []})
        self.assertEqual(self.sshd_reloads, 1)
        if POSIX:
            self.assertEqual((self.mode("SUDOERS_FILE"), self.mode("SSHD_DROPIN"), self.mode("LOCKDOWN_FILE"),
                              self.mode("WEBUI_CONF")), (0o440, 0o644, 0o600, 0o600))

    def test_the_web_ui_gets_the_password_and_https(self):
        self.lock()
        conf = self.read("WEBUI_CONF").decode()
        expected = WEBUI_CONF.replace("pass_hash=" + FACTORY_PASS_HASH,
                                      "pass_hash=" + hashlib.sha256(LOGIN_PASSWORD.encode()).hexdigest())
        self.assertEqual(conf, expected.replace("ssl_gen=false", "ssl_gen=true"))  # every other line as it was
        self.assertEqual(self.restarted, ["nodered.service", "go-web-ui.service"])

    def test_node_red_gets_the_login_also_while_it_is_off(self):
        self.units["nodered.service"].update(enabled=False, active=False)
        answer = self.lock()
        self.assertEqual(answer["applied"]["credentials"]["node_red"], "set")
        text = self.read("NODERED_SETTINGS").decode()
        self.assertTrue(text.startswith(NODERED_SETTINGS))  # what was there is not taken apart
        block = text[len(NODERED_SETTINGS):]
        self.assertEqual(block, '\n%s\nmodule.exports.adminAuth = {type: "credentials", users: [{username: "%s", '
                                'password: "%s", permissions: "*"}]};\n%s\n'
                         % (gd.NODERED_BEGIN, USER, fake_bcrypt(LOGIN_PASSWORD), gd.NODERED_END))
        self.assertNotIn("nodered.service", self.restarted)  # off stays off
        self.assertFalse(self.units["nodered.service"]["active"])
        self.assertNotIn("services", answer["applied"])  # without the block no service is switched

    def test_without_a_block_it_is_1_7_0_exactly(self):
        before_accounts, before_shadow = self.accounts(), self.read("SHADOW_FILE")
        answer = self.enrol()
        self.assertNotIn("applied", answer)
        self.assertEqual(self.calls, [])  # no program of the lock-down ran
        self.assertEqual((self.accounts(), self.read("SHADOW_FILE")), (before_accounts, before_shadow))
        for name in ("LOCKDOWN_FILE", "SUDOERS_FILE", "SSHD_DROPIN", "APP_CONFIG_FILE", "APP_PARAMS_FILE"):
            self.assertFalse(os.path.exists(self.path(name)), name)
        self.assertEqual((self.read("WEBUI_CONF"), self.read("NODERED_SETTINGS")), (WEBUI_CONF.encode(), NODERED_SETTINGS.encode()))
        self.assertTrue(self.root_open())
        self.assertNotIn("applied", self.re_enrol())
        self.assertEqual(self.calls, [])

    def test_the_proof_guards_the_blocks_as_it_guards_the_settings(self):
        self.enrol()
        for changes in ({}, {"proof": "0" * 64}, {"config_password": PASSWORD}):
            r = self.refused(credentials=CREDENTIALS, services=SERVICES, variables={"A": "1"},
                             **dict({"config_password": KeyError}, **changes))
            self.assertIn(r.code, ("invalid", "nonce", "has_password"))
        self.endpoint.nonce("192.168.1.50")
        r = self.refused(credentials=CREDENTIALS, services=SERVICES, variables={"A": "1"}, config_password=KeyError, proof="0" * 64)
        self.assertEqual((r.status, r.code), (403, "proof"))
        self.assertEqual(self.calls, [])
        self.assertTrue(self.root_open())
        self.assertFalse(os.path.exists(self.path("APP_CONFIG_FILE")))
        self.assertEqual(self.units["go-upload-server.service"], {"load": "loaded", "enabled": True, "active": True})

    def test_an_invalid_block_refuses_the_whole_enrolment_before_anything(self):
        before = self.tree()
        with self.assertRaises(gd.Refusal):
            self.enrol(credentials=CREDENTIALS, variables={"A": "x\ry"})
        with self.assertRaises(gd.Refusal):
            self.enrol(variables={"A": "1"}, services=dict(SERVICES, ssh="off"))
        self.assertEqual((self.tree(), self.calls), (before, []))
        self.assertEqual(self.endpoint.enrolment_state(), "open")

    def test_a_name_that_is_somebody_elses_is_refused_before_anything(self):
        for taken in ("daemon", "sudo"):  # an account, a group
            before = self.tree()
            r = self.locked_refusal(credentials={"username": taken, "password": LOGIN_PASSWORD})
            self.assertEqual((r.status, r.code, r.field), (409, "username", "credentials.username"))
            self.assertIn("Nothing was changed", r.message)
            self.assertNotIn(taken, r.message)
            self.assertEqual((self.tree(), self.calls), (before, []))
            self.assertEqual(self.endpoint.enrolment_state(), "open")  # also no configuration password

    def test_what_must_be_there_is_looked_for_before_anything(self):
        for missing in gd.Lockdown.TOOLS:
            self.tools.discard(missing)
            before = self.tree()
            r = self.locked_refusal()
            self.assertEqual((r.status, r.code, r.step, r.field), (500, "lockdown", "tools", "credentials"))
            self.assertEqual((self.tree(), self.calls), (before, []))
            self.tools.add(missing)
        with mock.patch.object(gd, "bcrypt_hash", lambda password: None):
            self.assertEqual(self.locked_refusal().step, "tools")
        self.write("NOLOGIN_FILE", b"maintenance")
        self.assertEqual(self.locked_refusal().step, "check")
        self.assertEqual(self.calls, [])
        self.assertTrue(self.root_open())

    def test_every_failure_puts_everything_back(self):
        points = (
            ("useradd", "account"), ("chpasswd", "password"), ("visudo -c -f", "sudo"),
            ("visudo -c", "sudo"), ("sudo -n -l", "check"), ("sshd -T", "check"), ("sshd -t", "sshd"),
            ("systemctl reload ssh.service", "sshd"), ("usermod -L root", "root"), ("usermod -L GOcontroll", "root"),
        )
        for start, step in points:
            with self.subTest(start):
                self.calls, self.failing = [], {start: (1, "it said: " + (LOGIN_PASSWORD if start == "chpasswd" else "boom"))}
                before = self.tree()
                with self.assertLogs("go-deploy", level="DEBUG") as logs:
                    r = self.locked_refusal(services=SERVICES, variables={"A": "1"})
                self.assertEqual((r.status, r.code, r.field, r.step), (500, "lockdown", "credentials", step))
                self.assertIn("Everything was put back: the controller is as it was.", r.message)
                self.assertNotIn(LOGIN_PASSWORD, json.dumps(r.body()) + "\n".join(logs.output))
                self.assertEqual(self.tree(), before)  # every file, every account, every service
                self.assertTrue(self.root_open())
                self.assertEqual(self.endpoint.enrolment_state(), "open")
                self.assertEqual(self.enrolled, [])
                if start != "chpasswd":  # the output of chpasswd is never logged at all
                    self.assertIn("it said", "\n".join(logs.output))
                self.assertNotIn("chpasswd ended with 1:", "\n".join(logs.output))
        self.failing = {}
        self.lock()  # and afterwards it goes through
        self.assertTrue(self.fleet_login_works())

    def test_a_check_that_does_not_pass_closes_nothing(self):
        cases = (
            ("sudo does not give it root rights", lambda: self.failing.update({"sudo": (0, "User x is not allowed to run sudo on moduline.")})),
            ("sshd on this controller takes no passwords", lambda: self.failing.update({"sshd -T": (0, "passwordauthentication no\n")})),
            ("only lets named users", lambda: self.sshd_extra.append("allowusers admin")),
            ("only lets named users", lambda: self.sshd_extra.append("allowgroups staff")),
            ("only lets named users", lambda: self.sshd_extra.append("denyusers eve " + USER)),
            ("its password in", lambda: self.failing.update({"chpasswd": (0, "")})),  # it said yes and did nothing
            ("does not read", lambda: self.failing.update({"visudo -c": (0, "/etc/sudoers: parsed OK")})),
        )
        for text, arrange in cases:
            with self.subTest(text):
                self.failing, self.sshd_extra, self.calls = {}, [], []
                before = self.tree()
                arrange()
                r = self.locked_refusal()
                self.assertIn(text, r.message)
                self.assertEqual((r.status, r.code), (500, "lockdown"))
                self.assertNotIn("usermod -L root", self.programs())
                self.assertEqual(self.tree(), before)
                self.assertTrue(self.root_open())

    def test_a_locked_or_expired_new_login_does_not_pass(self):
        real = self.runner

        def expired(argv, timeout, env=None, input=None, cwd=None):  # noqa: A002
            out = real(argv, timeout, env, input, cwd)
            if argv[0] == "chpasswd":
                self.put_lines("SHADOW_FILE", [line[:-1] + "1:" if line.startswith(USER + ":") else line
                                               for line in self.lines("SHADOW_FILE")])
            return out

        self.endpoint.lockdown = gd.Lockdown(runner=expired, which=self.which, sync=self.sync)
        r = self.locked_refusal()
        self.assertIn("expired", r.message)
        self.assertTrue(self.root_open())
        self.assertNotIn(USER, self.accounts())

    def test_the_files_of_others_are_not_harmed_when_they_cannot_be_put_back_whole(self):
        # A sudo rule that is not a plain file is left alone, and nothing else is changed either.
        os.rmdir(os.path.dirname(self.path("SUDOERS_FILE")))
        os.makedirs(self.path("SUDOERS_FILE"))
        before = self.tree()
        r = self.locked_refusal()
        self.assertEqual((r.code, r.step), ("lockdown", "sudo"))
        self.assertEqual(self.tree(), before)
        self.assertTrue(os.path.isdir(self.path("SUDOERS_FILE")))

    def test_a_way_back_that_fails_is_said_and_root_stays_open(self):
        self.failing = {"usermod -L root": (1, ""), "userdel": (8, "user is logged in")}
        with self.assertLogs("go-deploy", level="ERROR") as logs:
            r = self.locked_refusal()
        self.assertEqual((r.status, r.code, r.step), (500, "lockdown", "root"))
        self.assertIn("Not everything could be put back", r.message)
        self.assertIn("Root is not closed", r.message)
        self.assertIn("cannot put the account back", "\n".join(logs.output))
        self.assertTrue(self.root_open())
        self.assertFalse(os.path.exists(self.path("SUDOERS_FILE")))  # the steps after the one that failed still go back
        self.assertFalse(os.path.exists(self.path("SSHD_DROPIN")))

    def test_when_the_second_lock_fails_the_first_is_opened_again(self):
        self.failing = {"usermod -L GOcontroll": (1, "")}
        self.locked_refusal()
        self.assertIn("usermod -U root", self.programs())
        self.assertTrue(self.root_open())
        self.assertTrue(gd.crypt_verify(FACTORY_PASSWORD, self.shadow("GOcontroll")))

    def test_the_power_can_go_at_any_program_and_somebody_can_still_log_in(self):
        self.lock(services=SERVICES, variables={"A": "1"})
        total = len(self.calls)
        self.assertGreater(total, 20)
        for at in range(total):
            with self.subTest(at):
                self.start_over()
                self.crash_at = at
                with self.assertRaises(Crash):
                    self.lock(services=SERVICES, variables={"A": "1"})
                ran = self.programs()[:-1]  # the last one is the one that never ran
                # What is on disk now: root as before, or the new login, checked: never neither.
                self.assertTrue(self.root_open() or self.fleet_login_works(), ran)
                if "usermod -L root" not in ran:
                    self.assertTrue(self.root_open(), ran)
                else:
                    self.assertTrue(self.fleet_login_works(), ran)
                answer = self.restarted_go_deploy()(credentials=CREDENTIALS, services=SERVICES, variables={"A": "1"})
                self.assertEqual(answer["applied"]["credentials"]["root"]["password"], "locked")
                self.assertTrue(self.fleet_login_works())
                self.assertFalse(self.root_open())
                self.assertTrue(self.shadow("GOcontroll").startswith("!"))
                self.assertFalse(self.units["go-upload-server.service"]["active"])

    def test_the_power_can_go_at_any_file_and_somebody_can_still_log_in(self):
        real = gd.os.replace
        count = [0]

        def counting(src, dst):
            count[0] += 1
            real(src, dst)

        with mock.patch.object(gd.os, "replace", counting):
            self.lock(variables={"A": "1"})
        for at in range(1, count[0] + 1):
            with self.subTest(at):
                self.start_over()
                seen = [0]

                def dying(src, dst):
                    seen[0] += 1
                    if seen[0] == at:
                        raise Crash()
                    real(src, dst)

                with mock.patch.object(gd.os, "replace", dying):
                    with self.assertRaises(Crash):
                        self.lock(variables={"A": "1"})
                self.assertTrue(self.root_open() or self.fleet_login_works())
                self.restarted_go_deploy()(credentials=CREDENTIALS, variables={"A": "1"})
                self.assertTrue(self.fleet_login_works())
                self.assertFalse(self.root_open())

    def test_a_password_is_only_ever_on_stdin_and_never_in_a_log_or_an_answer(self):
        with self.assertLogs("go-deploy", level="DEBUG") as logs:
            answer = self.lock(services=SERVICES, variables={"A": "1"})
        secrets = (LOGIN_PASSWORD, fake_crypt(LOGIN_PASSWORD, ""), fake_bcrypt(LOGIN_PASSWORD),
                   hashlib.sha256(LOGIN_PASSWORD.encode()).hexdigest(), PASSWORD)
        for argv, _input in self.calls:
            for secret in secrets:
                self.assertNotIn(secret, " ".join(argv))
        self.assertEqual([argv for argv, given in self.calls if given is not None], [["chpasswd"]])
        for text in ("\n".join(logs.output), json.dumps(answer), json.dumps(self.endpoint.info()),
                     self.read("LOCKDOWN_FILE").decode(), self.read("SUDOERS_FILE").decode()):
            for secret in secrets:
                self.assertNotIn(secret, text)
        self.assertNotIn(USER, json.dumps(self.endpoint.info()))  # /info does not tell who may log in


class ReEnrolmentTests(Fleet):
    def test_the_same_again_changes_nothing_that_matters(self):
        self.lock(services=SERVICES)
        files = {name: self.read(name) for name in ("SUDOERS_FILE", "SSHD_DROPIN", "LOCKDOWN_FILE", "WEBUI_CONF", "SHADOW_FILE")}
        self.calls, self.restarted = [], []
        answer = self.re_enrol(credentials=CREDENTIALS, services=SERVICES)
        self.assertEqual(answer["applied"]["credentials"]["account"], "kept")
        self.assertEqual(answer["applied"]["credentials"]["logins_closed"], [])  # they were closed already
        self.assertNotIn("useradd --create-home --user-group", self.programs())
        self.assertNotIn("usermod -L root", self.programs())
        self.assertEqual({name: self.read(name) for name in files}, files)
        # Node-RED's hash has a new salt every time; the Web UI's settings are the same (a mode Windows does not keep).
        self.assertEqual(self.restarted, ["nodered.service"] if POSIX else ["nodered.service", "go-web-ui.service"])
        self.assertEqual(self.read("NODERED_SETTINGS").decode().count(gd.NODERED_BEGIN), 1)

    def test_other_settings_of_the_services_are_applied_again(self):
        self.lock(services=SERVICES)
        self.calls = []
        answer = self.re_enrol(services=dict(SERVICES, ssh=False, upload_server=True))
        self.assertEqual(answer["applied"], {"services": {
            "upload_server": {"state": "on"}, "node_red": {"state": "on"}, "web_ui": {"state": "on"}, "ssh": {"state": "off"}}})
        self.assertNotIn("chpasswd", self.programs())
        self.assertTrue(self.fleet_login_works())  # the login is not touched by an enrolment without credentials
        self.assertFalse(self.units["ssh.service"]["enabled"])

    def test_a_new_password(self):
        self.lock()
        self.re_enrol(credentials={"username": USER, "password": OTHER_PASSWORD})
        self.assertTrue(self.fleet_login_works(password=OTHER_PASSWORD))
        self.assertFalse(self.fleet_login_works())
        self.assertIn("pass_hash=" + hashlib.sha256(OTHER_PASSWORD.encode()).hexdigest(), self.read("WEBUI_CONF").decode())

    def test_a_new_password_that_fails_leaves_the_old_one(self):
        self.lock()
        before = self.tree()
        self.failing = {"sudo -n -l": (1, "")}
        r = self.refused(credentials={"username": USER, "password": OTHER_PASSWORD}, config_password=KeyError, proof=self.proof())
        self.assertEqual((r.code, r.step), ("lockdown", "check"))
        self.assertEqual(self.tree(), before)
        self.assertTrue(self.fleet_login_works())
        self.assertIn((["chpasswd", "-e"], "%s:%s\n" % (USER, fake_crypt(LOGIN_PASSWORD, ""))), self.calls)  # a hash, on stdin

    def test_another_name_closes_the_login_of_before(self):
        self.lock()
        answer = self.re_enrol(credentials={"username": "fleet-new", "password": OTHER_PASSWORD})
        self.assertEqual(answer["applied"]["credentials"]["account"], "created")
        self.assertTrue(self.fleet_login_works("fleet-new", OTHER_PASSWORD))
        self.assertTrue(self.shadow(USER).startswith("!"))  # locked, its files kept
        self.assertIn(USER, self.accounts())
        self.assertNotIn(USER, self.read("SUDOERS_FILE").decode())
        self.assertEqual(json.loads(self.read("LOCKDOWN_FILE")), {"user": "fleet-new", "retired": [USER]})
        # And back: the name is go-deploy's own, so it is taken again.
        self.re_enrol(credentials=CREDENTIALS)
        self.assertTrue(self.fleet_login_works())
        self.assertTrue(self.shadow("fleet-new").startswith("!"))

    def test_keys_of_root_are_counted_and_left(self):
        self.write("ROOT_KEYS_FILE", b"# a comment\nssh-ed25519 AAAA one\n\nssh-rsa BBBB two\n")
        answer = self.lock()
        self.assertEqual(answer["applied"]["credentials"]["root"], {"password": "locked", "ssh": "closed", "keys": 2})
        self.assertEqual(self.read("ROOT_KEYS_FILE"), b"# a comment\nssh-ed25519 AAAA one\n\nssh-rsa BBBB two\n")


class ProgramTests(Fleet):
    def test_without_sshd_the_login_is_still_made(self):
        self.tools.discard("sshd")
        del self.units["ssh.service"]
        answer = self.lock(services=SERVICES)
        self.assertEqual(answer["applied"]["credentials"]["root"]["ssh"], "not_installed")
        self.assertEqual(answer["applied"]["services"]["ssh"], {"state": "not_installed"})
        self.assertFalse(os.path.exists(self.path("SSHD_DROPIN")))
        self.assertFalse(self.root_open())

    def test_an_sshd_that_does_not_run_is_not_reloaded(self):
        self.units["ssh.service"].update(enabled=False, active=False)
        self.lock()
        self.assertEqual(self.sshd_reloads, 0)
        self.assertTrue(os.path.exists(self.path("SSHD_DROPIN")))

    def test_an_sshd_that_does_not_take_the_setting_is_said(self):
        self.failing = {"sshd -T -C user=root": (0, "permitrootlogin yes\npasswordauthentication yes\n")}
        answer = self.lock()
        self.assertEqual(answer["applied"]["credentials"]["root"], {"password": "locked", "ssh": "password", "keys": 0})

    def test_programs_that_are_not_installed(self):
        os.unlink(self.path("WEBUI_CONF"))
        os.unlink(self.path("NODERED_SETTINGS"))
        self.units = {"ssh.service": self.units["ssh.service"]}
        answer = self.lock(services=SERVICES)
        self.assertEqual((answer["applied"]["credentials"]["web_ui"], answer["applied"]["credentials"]["node_red"]),
                         ("not_installed", "not_installed"))
        self.assertEqual(answer["applied"]["services"], {
            "upload_server": {"state": "not_installed"}, "node_red": {"state": "not_installed"},
            "web_ui": {"state": "not_installed"}, "ssh": {"state": "on"}})
        self.assertFalse(os.path.exists(self.path("WEBUI_CONF")))

    def test_the_web_ui_without_openssl_stays_off(self):
        self.tools.discard("openssl")
        answer = self.lock(services=SERVICES)
        self.assertEqual(answer["applied"]["credentials"]["web_ui"], "set")  # the passkey is set all the same
        self.assertEqual(answer["applied"]["services"]["web_ui"], {"state": "off", "reason": "no_https"})
        self.assertIn("ssl_gen=false", self.read("WEBUI_CONF").decode())
        self.assertFalse(self.units["go-web-ui.service"]["enabled"])
        self.assertNotIn("go-web-ui.service", self.restarted)

    def test_a_web_ui_with_a_certificate_of_its_own_is_left_as_it_is(self):
        cert, key = os.path.join(self.root, "cert.pem"), os.path.join(self.root, "key.pem")
        for path in (cert, key):
            with open(path, "wb") as f:
                f.write(b"x")
        self.write("WEBUI_CONF", WEBUI_CONF.replace("ssl_key=", "ssl_key=" + key).replace("ssl_cert=", "ssl_cert=" + cert).encode())
        self.tools.discard("openssl")
        answer = self.lock(services=SERVICES)
        self.assertEqual(answer["applied"]["services"]["web_ui"], {"state": "on"})
        self.assertIn("ssl_gen=false", self.read("WEBUI_CONF").decode())

    def test_without_the_services_block_a_web_ui_that_runs_is_still_held_to_https(self):
        self.tools.discard("openssl")
        answer = self.lock()
        self.assertEqual(answer["applied"]["services"], {"web_ui": {"state": "off", "reason": "no_https"}})
        self.start_over()
        self.tools.discard("openssl")
        self.units["go-web-ui.service"].update(enabled=False, active=False)
        self.assertNotIn("services", self.lock()["applied"])  # it was off: nothing to switch, nothing to tell

    def test_node_red_whose_settings_do_not_load_stays_off_and_keeps_its_file(self):
        self.node_ok = False
        answer = self.lock(services=SERVICES)
        self.assertEqual(answer["applied"]["credentials"]["node_red"], "failed")
        self.assertEqual(answer["applied"]["services"]["node_red"], {"state": "off", "reason": "no_password"})
        self.assertEqual(self.read("NODERED_SETTINGS"), NODERED_SETTINGS.encode())
        self.assertFalse(self.units["nodered.service"]["active"])
        self.assertFalse(self.root_open())  # the enrolment itself went through

    def test_node_red_without_bcrypt_stays_off(self):
        calls = []

        def once(password):  # the first call is the look before anything is written
            calls.append(1)
            return fake_bcrypt(password) if len(calls) == 1 else None

        with mock.patch.object(gd, "bcrypt_hash", once):
            answer = self.lock(services=dict(SERVICES, node_red=False))
        self.assertEqual(answer["applied"]["credentials"]["node_red"], "failed")
        self.assertEqual(answer["applied"]["services"]["node_red"], {"state": "off"})  # asked off anyway: nothing forced

    def test_settings_that_cannot_be_written_do_not_stop_the_enrolment(self):
        real = gd.write_file_atomic

        def failing(path, mode, data, owner=None):
            if path == self.path("WEBUI_CONF"):
                raise OSError(30, "Read-only file system")
            real(path, mode, data, owner)

        with mock.patch.object(gd, "write_file_atomic", failing):
            answer = self.lock(services=SERVICES)
        self.assertEqual(answer["applied"]["credentials"]["web_ui"], "failed")
        self.assertEqual(answer["applied"]["services"]["web_ui"], {"state": "off", "reason": "no_password"})
        self.assertEqual(self.read("WEBUI_CONF"), WEBUI_CONF.encode())

    def test_the_marks_in_node_reds_settings(self):
        once = gd.nodered_settings_text(NODERED_SETTINGS, "a-user", "h" * 60)
        twice = gd.nodered_settings_text(once, "b-user", "i" * 60)
        self.assertEqual(twice, gd.nodered_settings_text(NODERED_SETTINGS, "b-user", "i" * 60))
        self.assertEqual(gd.nodered_settings_text("module.exports = {}", "u-ser", "h" * 60).count("\n\n"), 1)
        # A begin without an end (somebody cut the file): everything from the mark on is ours.
        cut = once[:once.index(gd.NODERED_END)]
        self.assertEqual(gd.nodered_settings_text(cut, "b-user", "i" * 60), twice)

    def test_go_web_uis_settings_are_written_as_it_writes_them(self):
        text = "# c\nIP = 1.2.3.4\nPass_Hash = old\n\nunknown=kept\nbroken line\npass_hash=second\n"
        self.assertEqual(gd.webui_conf_text(text, {"pass_hash": "new", "ssl_gen": "true"}),
                         "# c\nIP = 1.2.3.4\npass_hash=new\n\nunknown=kept\nbroken line\npass_hash=new\nssl_gen=true\n")
        self.assertEqual(gd.webui_conf(text)["pass_hash"], "second")  # as conf.py reads: the last one
        for value, https in (("true", True), ("YES", True), ("y", True), ("false", False), ("1", False), ("", False)):
            self.assertEqual(gd.webui_serves_https({"ssl_gen": value}), https, value)
        self.assertFalse(gd.webui_serves_https({"ssl_cert": "/nowhere/cert.pem", "ssl_key": "/nowhere/key.pem"}))
        self.assertEqual(gd.webui_pass_hash("factory-passkey"), FACTORY_PASS_HASH)


class ServicesTests(Fleet):
    def test_only_the_services(self):
        answer = self.enrol(services=SERVICES)
        self.assertEqual(answer["applied"], {"services": {
            "upload_server": {"state": "off"}, "node_red": {"state": "on"}, "web_ui": {"state": "on"}, "ssh": {"state": "on"}}})
        self.assertEqual(self.units["go-upload-server.service"], {"load": "loaded", "enabled": False, "active": False})
        self.assertTrue(self.root_open())  # services alone close no login
        self.assertEqual(self.accounts(), ["root", "daemon", "GOcontroll"])
        # The Web UI was asked on: on a fleet controller only over TLS.
        self.assertIn("ssl_gen=true", self.read("WEBUI_CONF").decode())
        self.assertIn("pass_hash=" + FACTORY_PASS_HASH, self.read("WEBUI_CONF").decode())  # its passkey is not touched
        self.assertEqual(self.restarted, ["go-web-ui.service"])
        self.assertEqual([p for p in self.programs() if not p.startswith("systemctl")], [])

    def test_everything_off(self):
        self.units["ssh.socket"] = {"load": "loaded", "enabled": True, "active": True}
        answer = self.enrol(services={name: False for name in SERVICES})
        self.assertEqual(set(v["state"] for v in answer["applied"]["services"].values()), {"off"})
        self.assertFalse(any(state["enabled"] or state["active"] for state in self.units.values()))  # the socket too
        self.assertIn("ssl_gen=false", self.read("WEBUI_CONF").decode())  # off: its settings are left alone
        self.assertEqual(self.restarted, [])

    def test_a_service_that_cannot_be_switched_is_said_and_the_rest_goes_on(self):
        self.failing = {"systemctl disable --now go-upload-server.service": (1, "failed")}
        self.units["nodered.service"]["load"] = "masked"
        answer = self.enrol(services=dict(SERVICES, web_ui=False))
        self.assertEqual(answer["applied"]["services"], {
            "upload_server": {"state": "failed"}, "node_red": {"state": "failed", "reason": "masked"},
            "web_ui": {"state": "off"}, "ssh": {"state": "on"}})
        self.assertEqual(self.enrolment_mode(), "fleet")

    def enrolment_mode(self):
        return self.endpoint.info()["fleet"]["mode"]

    def test_the_web_ui_asked_on_without_https_is_switched_off(self):
        self.tools.discard("openssl")
        answer = self.enrol(services=SERVICES)
        self.assertEqual(answer["applied"]["services"]["web_ui"], {"state": "off", "reason": "no_https"})
        self.assertFalse(self.units["go-web-ui.service"]["active"])

    def test_an_error_in_one_service_is_not_an_error_of_the_enrolment(self):
        real = self.runner

        def broken(argv, timeout, env=None, input=None, cwd=None):  # noqa: A002
            if argv[-1] == "nodered.service":
                raise RuntimeError("unexpected")
            return real(argv, timeout, env, input, cwd)

        self.endpoint.lockdown = gd.Lockdown(runner=broken, which=self.which, sync=self.sync)
        with self.assertLogs("go-deploy", level="ERROR"):
            answer = self.enrol(services=SERVICES)
        self.assertEqual(answer["applied"]["services"]["node_red"], {"state": "failed"})
        self.assertEqual(answer["applied"]["services"]["ssh"], {"state": "on"})


class HousekeepingTests(Fleet):
    def test_go_deploy_waits_for_an_enrolment_before_it_stops(self):
        self.assertTrue(self.endpoint.wait_idle(0.01))
        release, entered = threading.Event(), threading.Event()
        real = self.runner

        def slow(argv, timeout, env=None, input=None, cwd=None):  # noqa: A002
            if argv[0] == "useradd":
                entered.set()
                release.wait(10)
            return real(argv, timeout, env, input, cwd)

        self.endpoint.lockdown = gd.Lockdown(runner=slow, which=self.which, sync=self.sync)
        worker = threading.Thread(target=self.lock)
        worker.start()
        self.assertTrue(entered.wait(10))
        self.assertFalse(self.endpoint.wait_idle(0.05))
        release.set()
        self.assertTrue(self.endpoint.wait_idle(10))
        worker.join(10)
        self.assertTrue(self.fleet_login_works())

    def test_run_command_gives_a_program_its_input_on_stdin(self):
        import sys
        rc, out = gd.run_command([sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"], 20, input="abc:def\n")
        self.assertEqual((rc, out.strip()), (0, "8"))
        rc, out = gd.run_command([sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"], 20)
        self.assertEqual((rc, out.strip()), (0, "0"))

    def test_the_source_starts_no_shell_and_puts_no_password_on_a_command_line(self):
        with open(os.path.join(support.ROOT, "go-deploy"), "r", encoding="utf-8") as f:
            source = f.read()
        self.assertNotIn("shell=True", source)
        for line in source.splitlines():
            if "password" in line and re.search(r'\[\s*"(useradd|usermod|chpasswd|sudo|node|sshd)"', line):
                self.assertNotRegex(line, r"\]\s*\+\s*\[?\s*password|password\s*\]")


class OverHttpTests(Fleet):
    """The same through the listener itself: what the Suite gets as JSON."""

    def post(self, data):
        import http.client
        server = gd.EndpointServer(("127.0.0.1", 0), self.endpoint)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
            conn.request("POST", "/fleet", data, {"Content-Type": "application/json",
                                                  "Origin": "https://suite.gocontroll.com"})
            response = conn.getresponse()
            text = response.read().decode("utf-8")
            conn.close()
            return response.status, text
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_the_answer_and_the_refusal_as_the_suite_reads_them(self):
        variables = {"BROKER_PASSWORD": "s3cretValueOfAVariable"}
        self.failing["usermod -L root"] = (1, "usermod: made to fail")
        status, text = self.post(raw(services=SERVICES, credentials=CREDENTIALS, variables=variables))
        answer = json.loads(text)
        self.assertEqual((status, answer["error"], answer["field"], answer["step"]), (500, "lockdown", "credentials", "root"))
        self.assertIn("Everything was put back", answer["message"])
        self.assertNotIn(LOGIN_PASSWORD, text)
        self.assertTrue(self.root_open())
        self.failing.clear()
        status, text = self.post(raw(services=SERVICES, credentials=CREDENTIALS, variables=variables))
        answer = json.loads(text)
        self.assertEqual(status, 200, text)
        self.assertEqual(sorted(answer["applied"]), ["credentials", "services", "variables"])
        self.assertEqual(answer["applied"]["variables"], {"written": 1})
        self.assertEqual(answer["server"]["version"], gd.VERSION)
        for secret in (LOGIN_PASSWORD, variables["BROKER_PASSWORD"], PASSWORD):
            self.assertNotIn(secret, text)
        self.assertFalse(self.root_open())
        self.assertTrue(self.fleet_login_works())


@unittest.skipUnless(gd._crypt_library() is not None, "libcrypt (Linux)")
class LibcryptTests(unittest.TestCase):
    """The real libcrypt, where there is one: the hashes Node-RED and /etc/shadow hold."""

    def test_bcrypt_as_the_reference_vectors_have_it(self):
        # Openwall's crypt_blowfish test vectors.
        self.assertEqual(gd.crypt_hash("U*U", "$2a$05$CCCCCCCCCCCCCCCCCCCCC."),
                         "$2a$05$CCCCCCCCCCCCCCCCCCCCC.E5YPO9kmyuRGyh0XouQYb4YMJKvyOeW")
        self.assertEqual(gd.crypt_hash("U*U*", "$2a$05$CCCCCCCCCCCCCCCCCCCCC."),
                         "$2a$05$CCCCCCCCCCCCCCCCCCCCC.VGOzA784oUp/Z0DY336zx7pLYAy0lwK")
        self.assertTrue(gd.crypt_verify("U*U", "$2a$05$CCCCCCCCCCCCCCCCCCCCC.E5YPO9kmyuRGyh0XouQYb4YMJKvyOeW"))
        self.assertFalse(gd.crypt_verify("U*V", "$2a$05$CCCCCCCCCCCCCCCCCCCCC.E5YPO9kmyuRGyh0XouQYb4YMJKvyOeW"))

    def test_a_hash_for_node_red(self):
        one, two = gd.bcrypt_hash(LOGIN_PASSWORD), gd.bcrypt_hash(LOGIN_PASSWORD)
        self.assertRegex(one, r"^\$2b\$08\$[./A-Za-z0-9]{53}$")
        self.assertNotEqual(one, two)  # a salt of its own
        self.assertTrue(gd.crypt_verify(LOGIN_PASSWORD, one))
        self.assertFalse(gd.crypt_verify(OTHER_PASSWORD, one))

    def test_the_hashes_of_shadow(self):
        # sha512crypt, the vector of its specification (Ulrich Drepper).
        hashed = "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEOfaS35inz1"
        self.assertTrue(gd.crypt_verify("Hello world!", hashed))
        self.assertFalse(gd.crypt_verify("Hello world", hashed))
        for locked in ("!" + hashed, "*", "!", "", "!*"):
            self.assertFalse(gd.crypt_verify("Hello world!", locked))
        self.assertIsNone(gd.crypt_hash("x", "$nosuchmethod$abc"))


if __name__ == "__main__":
    unittest.main()
