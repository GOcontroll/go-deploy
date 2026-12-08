"""The lock-down against real programs. Only inside the throw-away root of run.sh (inner.sh starts it).

It enrols this "controller" as the Suite would (the same body, the owner proof), through go-deploy's
own Endpoint and its real run_command, and then tries the logins for real: over SSH with a
password, with a key, and sudo. Every password here is made up.
"""

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys

if os.environ.get("GO_DEPLOY_REAL_INSIDE") != "1" or not os.path.isdir("/repo/tests/real") or os.geteuid() != 0:
    sys.exit("drive.py: only inside the root run.sh makes")

loader = importlib.machinery.SourceFileLoader("go_deploy", "/repo/go-deploy")
gd = importlib.util.module_from_spec(importlib.util.spec_from_loader("go_deploy", loader))
sys.modules["go_deploy"] = gd
loader.exec_module(gd)

SERIAL = "D1AE-B001-B001-A001"
CONFIG_PASSWORD = "Abcdefgh23456789XYZk"
USER, LOGIN_PASSWORD = "fleet-b001", "Xk3mQ9vTz7LpR2wYc8Nd"
USER2, LOGIN_PASSWORD2 = "fleet-b002", "Bn6HsW4eJq9ZtU2xVm5K"
FACTORY = "factory-default"
SERVICES = {"upload_server": False, "node_red": True, "web_ui": True, "ssh": True}
VARIABLES = {"MQTT_ID": "a1b2c3d4e5", "QUOTE": 'say "hi"', "BACKSLASH": "C:\\dir\\name", "NEWLINE": "two\nlines",
             "TAB": "a\tb", "NOT_NEWLINE": "\\n", "UNICODE": "\u00fcn\u00ef\u2192\u2713 \U0001f600", "EMPTY": "",
             "JS": '" + require("child_process").execSync("id") + "', "CLOSE": '"}; process.exit(1); //', "END": "ends\\"}
PEER = "192.168.1.50"
HAVE_SSH = bool(shutil.which("sshd") and shutil.which("sshpass") and shutil.which("ssh") and os.path.exists("/run/sshd.pid"))
HAVE_NODE = bool(shutil.which("node"))
WATCHED = ("/etc/passwd", "/etc/shadow", "/etc/group", "/etc/gshadow", "/etc/go_webui.conf", "/root/.node-red/settings.js",
           "/etc/sudoers.d/gocontroll-fleet", "/etc/ssh/sshd_config.d/00-gocontroll-fleet.conf", "/etc/ssh/sshd_config.d/root.conf",
           "/etc/go-deploy/go-deploy.conf", "/etc/go-deploy/config-password", "/etc/go-deploy/lockdown.json",
           "/etc/gocontroll/config.json", "/etc/gocontroll/parameters.js", "/etc/apt/sources.list.d/gocontroll-fleet.list")

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print("  %-4s %s%s" % ("ok" if ok is True else ("SKIP" if ok is None else "FAIL"), name, (" (%s)" % detail) if detail else ""))


def body(**more):
    out = {"v": 1, "serial": SERIAL, "app_id": "GS-QNE46V94",
           "broker": {"host": "gs-qne46v94.mqtt.gocontroll.tech", "port": 8884, "password": "0123456789abcdef" * 2},
           "apt": {"url": "https://deploy.gocontroll.tech/GS-QNE46V94/apt", "suite": "fleet", "component": "main",
                   "key": base64.b64encode(bytes([0x99, 1, 13, 4, 90])).decode()}}
    out.update(more)
    return out


def enrol(endpoint, **more):
    """As the Suite: the first time with the configuration password, later with the proof."""
    if endpoint.enrolment_state() == "open":
        more["config_password"] = CONFIG_PASSWORD
    else:
        nonce = endpoint.nonce(PEER)["nonce"]
        more["proof"] = gd.config_proof(CONFIG_PASSWORD, bytes.fromhex(nonce))
    return endpoint.enrol(PEER, gd.parse_enrolment(json.dumps(body(**more)).encode()))


def ssh(user, argv, password=None, key=None, stdin=None):
    """(exit code, output) of a real SSH login on the sshd of the test."""
    base = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=10", "-o", "NumberOfPasswordPrompts=1"]
    env = dict(os.environ)
    if key:
        base += ["-i", key, "-o", "BatchMode=yes", "-o", "PreferredAuthentications=publickey", "-o", "IdentitiesOnly=yes"]
    else:
        base = ["sshpass", "-e"] + base + ["-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password"]
        env["SSHPASS"] = password
    result = subprocess.run(base + ["%s@127.0.0.1" % user] + argv, input=stdin, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=60, env=env)
    return result.returncode, result.stdout.strip()


def logs_in(user, password):
    return ssh(user, ["id", "-un"], password=password) == (0, user)


def is_root_through_sudo(user, password):
    code, out = ssh(user, ["sudo", "-S", "-p", "''", "id", "-u"], password=password, stdin=password + "\n")
    if (code, out.splitlines()[-1:]) != (0, ["0"]):
        print("       sudo over SSH as %s: exit %d: %s" % (user, code, out[-300:].replace(password, "<password>")))
    return (code, out.splitlines()[-1:]) == (0, ["0"])


def snapshot():
    out = {}
    for path in WATCHED:
        try:
            with open(path, "rb") as f:
                out[path] = hashlib.sha256(f.read()).hexdigest()
        except FileNotFoundError:
            out[path] = None
    out["home"] = sorted(os.listdir("/home"))
    return out


def somebody_can_log_in(user=USER, password=LOGIN_PASSWORD):
    if not HAVE_SSH:
        return None
    return logs_in("root", "root") or (logs_in(user, password) and is_root_through_sudo(user, password))


def crash_before(program_line, **blocks):
    """An enrolment in a process of its own that dies (as when the power goes: no clean-up, no way
    back) just before it would start the program whose command line begins with `program_line`."""
    sys.stdout.flush()
    sys.stderr.flush()
    pid = os.fork()
    if pid == 0:
        def runner(argv, timeout, env=None, **kwargs):
            if " ".join(argv).startswith(program_line):
                os._exit(77)
            return gd.run_command(argv, timeout, env, **kwargs)
        try:
            endpoint = gd.Endpoint()
            endpoint.lockdown = gd.Lockdown(runner=runner)
            enrol(endpoint, **blocks)
        finally:
            os._exit(1)  # it should have died
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 77


def main():
    print("go-deploy %s against real programs: python %s, sshd %s, node %s, libcrypt %s" % (
        gd.VERSION, sys.version.split()[0], "yes" if HAVE_SSH else "NO", "yes" if HAVE_NODE else "NO",
        "yes" if gd._crypt_library() else "NO"))
    blocks = {"credentials": {"username": USER, "password": LOGIN_PASSWORD}, "services": SERVICES, "variables": VARIABLES}
    endpoint = gd.Endpoint()

    print("1. The controller as the image leaves it")
    check("root logs in over SSH with the password everybody knows", logs_in("root", "root") if HAVE_SSH else None)
    check("so does the image's second login, which is in the group sudo", logs_in("GOcontroll", FACTORY) if HAVE_SSH else None)
    check("root logs in over SSH with its key", ssh("root", ["id", "-u"], key="/root/.ssh/id_test") == (0, "0") if HAVE_SSH else None)
    check("the enrolment is open (a blank controller)", endpoint.enrolment_state() == "open")
    before = snapshot()

    print("2. An enrolment that fails at the last step (locking root's password) is put back whole")
    open("/tmp/usermod-fails", "w").close()
    try:
        enrol(endpoint, **blocks)
        check("it is refused", False)
    except gd.Refusal as refusal:
        check("it is refused: 500 lockdown, step root, everything put back",
              (refusal.status, refusal.code, refusal.step) == (500, "lockdown", "root") and "Everything was put back" in refusal.message,
              refusal.message)
        check("the answer holds no password", LOGIN_PASSWORD not in json.dumps(refusal.body()))
    os.unlink("/tmp/usermod-fails")
    after = snapshot()
    check("every file is as it was (accounts, sudo, sshd, the Web UI, Node-RED, the variables, the fleet settings)",
          after == before, ", ".join(k for k in before if before[k] != after[k]))
    check("the account is gone again", subprocess.run(["id", USER], capture_output=True).returncode != 0)
    check("root still logs in with its password", logs_in("root", "root") if HAVE_SSH else None)
    check("the enrolment is open again (no configuration password was left)", endpoint.enrolment_state() == "open")

    print("3. The power goes halfway, at five points; after each somebody can still log in")
    for line in ("visudo -c -f", "sshd -t", "usermod -L root", "usermod -L GOcontroll", "systemctl disable --now go-upload-server"):
        died = crash_before(line, **blocks)
        root_open = gd.password_usable((gd.read_shadow("root") or ["", "!"])[1])
        check("dies before `%s`: %s" % (line, "root is still open" if root_open else "root is closed, the new login works"),
              died and (somebody_can_log_in() is not False)
              and (root_open or not HAVE_SSH or (logs_in(USER, LOGIN_PASSWORD) and is_root_through_sudo(USER, LOGIN_PASSWORD))))

    print("4. The same enrolment again, with the proof, goes through")
    answer = enrol(gd.Endpoint(), **blocks)
    applied = answer.get("applied", {})
    print("     applied: %s" % json.dumps(applied, sort_keys=True))
    credentials = applied.get("credentials", {})
    check("the answer: root closed, the Web UI and Node-RED set, no secret",
          credentials.get("root", {}).get("password") == "locked" and credentials.get("web_ui") == "set"
          and credentials.get("node_red") == ("set" if os.path.exists(gd.NODERED_SETTINGS) else "not_installed")
          and LOGIN_PASSWORD not in json.dumps(answer) and CONFIG_PASSWORD not in json.dumps(answer))
    check("root's password no longer logs in over SSH", (not logs_in("root", "root")) if HAVE_SSH else None)
    check("root's key no longer logs in over SSH (PermitRootLogin no), and the answer counts it",
          (ssh("root", ["id", "-u"], key="/root/.ssh/id_test")[0] != 0 and credentials["root"] == {"password": "locked", "ssh": "closed", "keys": 1})
          if HAVE_SSH else None)
    check("the image's second login no longer logs in", (not logs_in("GOcontroll", FACTORY)) if HAVE_SSH else None)
    check("the login of the Suite logs in over SSH with its password", logs_in(USER, LOGIN_PASSWORD) if HAVE_SSH else None)
    check("and is root through sudo with the same password", is_root_through_sudo(USER, LOGIN_PASSWORD) if HAVE_SSH else None)
    check("a wrong password does not log in", (not logs_in(USER, LOGIN_PASSWORD2)) if HAVE_SSH else None)
    check("su to root with the old password fails for the new login",
          (ssh(USER, ["sh", "-c", "echo root | su -c 'id -u' root"], password=LOGIN_PASSWORD)[0] != 0) if HAVE_SSH else None)
    shadow_root = (gd.read_shadow("root") or ["", ""])[1]
    check("root's line in /etc/shadow is locked, its old hash kept behind the !", shadow_root.startswith("!$"))
    check("visudo -c passes and names the rule", "gocontroll-fleet: parsed OK" in subprocess.run(
        ["visudo", "-c"], capture_output=True, text=True).stdout)
    check("the rule and the note have their modes (0440, 0600)",
          (os.stat(gd.SUDOERS_FILE).st_mode & 0o777, os.stat(gd.LOCKDOWN_FILE).st_mode & 0o777) == (0o440, 0o600))

    print("5. The passwords as each program reads them")
    conf_py = "/others/go-web-ui/ModulineWebUI/conf.py"
    if os.path.exists(conf_py):
        loader = importlib.machinery.SourceFileLoader("webui_conf", conf_py)
        webui = importlib.util.module_from_spec(importlib.util.spec_from_loader("webui_conf", loader))
        loader.exec_module(webui)
        conf = webui.get_conf()
        check("go-web-ui's own conf.py reads the passkey hash of the password, and ssl_gen true",
              conf.get("pass_hash") == hashlib.sha256(LOGIN_PASSWORD.encode()).hexdigest() and conf.get("ssl_gen") == "true"
              and conf.get("port") == "5000" and (os.stat("/etc/go_webui.conf").st_mode & 0o777) == 0o600)
    else:
        check("go-web-ui's own conf.py reads the settings", None, "its repository is not next to this one")
    if HAVE_NODE and os.path.isdir("/usr/share/nodejs/bcryptjs"):
        script = ('const a=require("/root/.node-red/settings.js").adminAuth;const b=require("bcryptjs");'
                  'const u=a.users[0];console.log(JSON.stringify([a.type,a.users.length,u.username,u.permissions,'
                  'b.compareSync(process.argv[1],u.password),b.compareSync(process.argv[2],u.password)]))')
        out = subprocess.run(["node", "-e", script, "--", LOGIN_PASSWORD, LOGIN_PASSWORD2], capture_output=True, text=True,
                             env=dict(os.environ, NODE_PATH="/usr/share/nodejs"))
        check("node loads settings.js; bcryptjs (what Node-RED checks a login with) takes the password and no other",
              out.stdout.strip() == json.dumps(["credentials", 1, USER, "*", True, False], separators=(",", ":")), out.stdout.strip() or out.stderr.strip()[-200:])
    else:
        check("node and bcryptjs take the hash in settings.js", None, "no node or no bcryptjs here")

    print("6. The variables as each reader reads them")
    with open("/etc/gocontroll/config.json", encoding="utf-8") as f:
        check("config.json holds every value", json.load(f) == VARIABLES)
    params_py = "/others/go-web-ui/ModulineWebUI/handlers/parameters.py"
    if os.path.exists(params_py):
        loader = importlib.machinery.SourceFileLoader("webui_parameters", params_py)
        webui = importlib.util.module_from_spec(importlib.util.spec_from_loader("webui_parameters", loader))
        loader.exec_module(webui)
        read = webui.get_env_parameters()
        with open("/etc/gocontroll/parameters.js", "rb") as f:
            written = f.read()
        check("go-web-ui's own code reads both tables as they were sent, and would write the same bytes",
              webui.get_config() == VARIABLES and {e["env"]: e["value"] for e in read} == VARIABLES
              and webui._format_params(read).encode("utf-8") == written)
    else:
        check("go-web-ui's own code reads both tables", None, "its repository is not next to this one")
    if HAVE_NODE:
        script = ('const p=require("/etc/gocontroll/parameters.js");const want=JSON.parse(process.argv[1]);'
                  'const bad=Object.keys(want).filter(k=>p[k]!==want[k]||process.env[k]!==want[k]);'
                  'console.log(bad.length?"differs: "+bad:Object.keys(p).length)')
        out = subprocess.run(["node", "-e", script, "--", json.dumps(VARIABLES)], capture_output=True, text=True)
        check("node loads parameters.js: every value is in the object and in process.env, none ran as code",
              out.stdout.strip() == str(len(VARIABLES)), out.stdout.strip() or out.stderr.strip()[-200:])
    else:
        check("node loads parameters.js", None, "no node here")

    print("7. The services (systemctl is a stand-in here: what go-deploy asked of it)")
    with open("/var/log/fake/systemctl") as f:
        asked = f.read().splitlines()
    check("go-upload-server off, the three others on, sshd reloaded and never restarted",
          "disable --now go-upload-server.service" in asked and all("enable --now %s" % u in asked for u in
          ("nodered.service", "go-web-ui.service", "ssh.service")) and ("reload ssh.service" in asked or not HAVE_SSH)
          and not any(line.startswith(("restart ssh", "stop ssh", "try-restart ssh")) for line in asked))

    print("8. An enrolment again with another login closes the one before")
    answer = enrol(gd.Endpoint(), credentials={"username": USER2, "password": LOGIN_PASSWORD2})
    check("the new login logs in and is root through sudo",
          (logs_in(USER2, LOGIN_PASSWORD2) and is_root_through_sudo(USER2, LOGIN_PASSWORD2)) if HAVE_SSH else None)
    check("the login of before no longer logs in", (not logs_in(USER, LOGIN_PASSWORD)) if HAVE_SSH else None)
    check("and has no sudo rule any more", USER not in open(gd.SUDOERS_FILE).read())
    check("root stays closed", (not logs_in("root", "root")) if HAVE_SSH else None)

    if "--self-test" in sys.argv:  # does a failed check reach the exit status of run.sh
        check("a check that fails on purpose (--self-test)", False)
    failed = [name for name, ok in results if not ok and ok is not None]
    skipped = [name for name, ok in results if ok is None]
    print("\n%d checks: %d ok, %d failed, %d skipped" % (len(results), len(results) - len(failed) - len(skipped), len(failed), len(skipped)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
