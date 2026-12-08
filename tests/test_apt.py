"""The apt-get command lines of the fleet and how their output is read."""

import os
import re
import unittest
from unittest import mock

import support

gd = support.go_deploy()
PKG = "gocontroll-application"
LIST = "/etc/apt/sources.list.d/gocontroll-fleet.list"


class CommandLineTests(unittest.TestCase):
    def test_update_only_the_fleet_source(self):
        self.assertEqual(gd.apt_update_command(LIST), [
            "apt-get", "update",
            "-o", "Dir::Etc::sourcelist=" + LIST,
            "-o", "Dir::Etc::sourceparts=-",
            "-o", "APT::Get::List-Cleanup=0"])

    def test_download_only(self):
        self.assertEqual(gd.apt_download_command(PKG, "1.2.3"), [
            "apt-get", "-y", "-o", "DPkg::Lock::Timeout=120", "--no-install-recommends", "--download-only",
            "install", "gocontroll-application=1.2.3"])
        cmd = gd.apt_download_command(PKG, "1.2.3", allow_downgrades=True, reinstall=True)
        self.assertIn("--allow-downgrades", cmd)
        self.assertIn("--reinstall", cmd)
        self.assertEqual(cmd[-2:], ["install", "gocontroll-application=1.2.3"])

    def test_install_now(self):
        self.assertEqual(gd.apt_install_command(PKG, "1.2.3"), [
            "apt-get", "-y",
            "-o", "Dpkg::Options::=--force-confdef",
            "-o", "Dpkg::Options::=--force-confold",
            "-o", "DPkg::Lock::Timeout=120",
            "--no-remove", "--no-install-recommends",
            "install", "gocontroll-application=1.2.3"])
        self.assertIn("--allow-downgrades", gd.apt_install_command(PKG, "1.0.0", allow_downgrades=True))

    def test_install_from_the_cache(self):
        cmd = gd.apt_install_command(PKG, "1.2.3", no_download=True)
        self.assertIn("--no-download", cmd)
        self.assertNotIn("--allow-downgrades", cmd)

    def test_a_release_candidate_is_asked_of_apt_as_its_debian_version(self):
        self.assertEqual(gd.apt_download_command(PKG, "1.3.0-rc1")[-1], "gocontroll-application=1.3.0~rc1")
        self.assertEqual(gd.apt_install_command(PKG, "1.3.0-rc12")[-1], "gocontroll-application=1.3.0~rc12")
        self.assertEqual(gd.apt_show_command(PKG, "1.3.0-rc1"),
                         ["apt-cache", "show", "--no-all-versions", "gocontroll-application=1.3.0~rc1"])

    def test_update_of_every_source(self):
        self.assertEqual(gd.apt_update_all_command(), ["apt-get", "update"])

    def test_environment(self):
        env = gd.apt_environment()
        self.assertEqual(env["DEBIAN_FRONTEND"], "noninteractive")
        self.assertEqual(env["LC_ALL"], "C")
        self.assertIn("PATH", env)


class UpdateOutputTests(unittest.TestCase):
    OK = ("Get:1 https://deploy.gocontroll.tech/GS-QNE46V94/apt fleet InRelease [1,234 B]\n"
          "Get:2 https://deploy.gocontroll.tech/GS-QNE46V94/apt fleet/main arm64 Packages [567 B]\n"
          "Fetched 1,801 B in 1s (1,801 B/s)\nReading package lists...\n")

    def test_success(self):
        self.assertIsNone(gd.classify_apt_update(0, self.OK))
        self.assertIsNone(gd.classify_apt_update(
            0, self.OK + "W: Target Packages is configured multiple times in x.list:1\n"))

    def test_signature(self):
        cases = [
            (100, "Err:1 https://x fleet InRelease\n  The following signatures couldn't be verified "
                  "because the public key is not available: NO_PUBKEY 0123ABCD\n"
                  "E: The repository 'https://x fleet InRelease' is not signed.\n"),
            # apt keeps the old lists and exits 0 on a bad signature of a known repository
            (0, "W: An error occurred during the signature verification. The repository is not "
                "updated and the previous index files will be used. GPG error: https://x fleet "
                "InRelease: The following signatures were invalid: BADSIG 0123ABCD\n"),
            (100, "Err:1 https://x fleet InRelease\n  Signature by key 0123 is not valid\n"),
        ]
        for rc, output in cases:
            self.assertEqual(gd.classify_apt_update(rc, output), "signature", output)

    def test_download(self):
        cases = [
            (100, "Err:1 https://x fleet InRelease\n  401  Unauthorized [IP: 1.2.3.4 443]\n"
                  "E: Failed to fetch https://x/dists/fleet/InRelease  401  Unauthorized\n"),
            (0, "W: Failed to fetch https://x/dists/fleet/InRelease  Could not resolve 'x'\n"
                "W: Some index files failed to download. They have been ignored, or old ones used instead.\n"),
            (100, "E: Release file for https://x/dists/fleet/InRelease is not valid yet "
                  "(invalid for another 2h 3min). Updates for this repository will not be applied.\n"),
            (100, ""),
        ]
        for rc, output in cases:
            self.assertEqual(gd.classify_apt_update(rc, output), "download", output)


class AptRunnerTests(unittest.TestCase):
    def test_runner_gets_argument_lists_and_the_apt_environment(self):
        calls = []

        def runner(argv, timeout, env=None):
            calls.append((argv, env))
            return 0, ""

        apt = gd.Apt(PKG, LIST, runner=runner, sleep=lambda s: None)
        self.assertIsNone(apt.update())
        self.assertEqual(apt.download("1.2.3", False, False), (True, ""))
        self.assertIsNone(apt.update_others())
        self.assertIs(apt.depends("1.2.3"), False)
        self.assertEqual(apt.install("1.2.3", no_download=True), (True, ""))
        for argv, env in calls:
            self.assertIsInstance(argv, list)
            self.assertTrue(all(isinstance(a, str) for a in argv))
            self.assertEqual(env["DEBIAN_FRONTEND"], "noninteractive")

    def test_depends(self):
        show = ("Package: gocontroll-application\nVersion: 1.2.3\nArchitecture: arm64\n"
                "Depends: go-modules (>= 2.0.0), libmosquitto1\nDescription: x\n Depends: not this line\n")
        self.assertTrue(gd.package_depends(show))
        self.assertTrue(gd.package_depends("Package: x\nPre-Depends: dpkg (>= 1.17)\n"))
        self.assertFalse(gd.package_depends("Package: x\nVersion: 1\nDescription: y\n Depends: z\n"))
        self.assertFalse(gd.package_depends("Package: x\nDepends:\n"))
        apt = gd.Apt(PKG, LIST, runner=lambda argv, timeout, env=None: (0, show), sleep=lambda s: None)
        self.assertIs(apt.depends("1.2.3"), True)
        # apt cannot say (the version is not in the lists): not "no"
        apt = gd.Apt(PKG, LIST, runner=lambda argv, timeout, env=None: (100, "E: No packages found"),
                     sleep=lambda s: None)
        self.assertIsNone(apt.depends("1.2.3"))

    def test_a_failing_refresh_of_the_other_sources_is_told_not_raised(self):
        out = ("Hit:1 https://deploy.gocontroll.tech/GS-QNE46V94/apt fleet InRelease\n"
               "Err:2 http://deb.debian.org/debian trixie InRelease\n  Could not resolve 'deb.debian.org'\n"
               "W: Failed to fetch http://deb.debian.org/debian/dists/trixie/InRelease  Could not resolve 'deb.debian.org'\n")
        apt = gd.Apt(PKG, LIST, runner=lambda argv, timeout, env=None: (0, out), sleep=lambda s: None)
        with self.assertLogs("go-deploy", "WARNING"):
            why = apt.update_others()
        self.assertTrue(why.startswith("The other apt sources could not be refreshed: W: Failed to fetch"))
        self.assertNotIn("\n", why)

    def test_lock_is_retried(self):
        results = [(100, "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 1"),
                   (100, "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 1"),
                   (0, "")]
        sleeps = []
        apt = gd.Apt(PKG, LIST, runner=lambda argv, timeout, env=None: results.pop(0),
                     sleep=sleeps.append)
        self.assertIsNone(apt.update())
        self.assertEqual(len(sleeps), 2)

    def test_lock_gives_up(self):
        apt = gd.Apt(PKG, LIST, runner=lambda argv, timeout, env=None: (100, "E: Could not get lock x"),
                     sleep=lambda s: None)
        self.assertEqual(apt.update(), "download")

    def test_run_command_never_uses_a_shell(self):
        with mock.patch.object(gd.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout="ok")
            self.assertEqual(gd.run_command(["apt-get", "update"], 5), (0, "ok"))
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["apt-get", "update"])
        self.assertNotIn("shell", kwargs)

    def test_run_command_timeout_and_missing_program(self):
        with mock.patch.object(gd.subprocess, "run",
                               side_effect=gd.subprocess.TimeoutExpired(["apt-get"], 5)):
            self.assertEqual(gd.run_command(["apt-get"], 5)[0], -1)
        self.assertEqual(gd.run_command(["/nonexistent/program-go-deploy-test"], 5)[0], -1)

    def test_no_shell_anywhere_in_the_scripts(self):
        for name in ("go-deploy", "gocontroll-mqtt-bridge.py"):
            with open(os.path.join(support.ROOT, name), encoding="utf-8") as f:
                source = f.read()
            self.assertIsNone(re.search(r"shell\s*=\s*True", source), name)
            self.assertNotIn("os.system(", source, name)
            self.assertNotIn("os.popen(", source, name)
            self.assertNotIn("tls_insecure_set", source, name)


if __name__ == "__main__":
    unittest.main()
