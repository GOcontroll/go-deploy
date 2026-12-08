"""cmd/cancel, release candidates and the refresh of the other apt sources (1.7.0)."""

import json
import os
import threading
import time
import unittest
from unittest import mock

import support
from test_fleet_agent import BASE, FleetTestCase, command

gd = support.go_deploy()
PKG = "gocontroll-application"


class ParseCancelTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(gd.parse_cancel(b'{"req":"c-0123456789abcdef"}'), {"req": "c-0123456789abcdef", "version": None})
        self.assertEqual(gd.parse_cancel(b'{"req":"c-1","version":"1.3.0-rc1"}'), {"req": "c-1", "version": "1.3.0-rc1"})

    def test_anything_else_is_nothing(self):
        for raw in (b"", b"{}", b"[]", b"null", b"x", b"\xff", b'{"req":1}', b'{"req":"a b"}', b'{"version":"1.2.3"}',
                    b'{"req":"c-1","version":"1.2"}', b'{"req":"c-1","version":null}', b'{"req":"c-1","version":1}',
                    b'{"req":"c-1","all":true}', b'{"req":"c-1","version":"1.3.0~rc1"}', b'{"req":"' + b"a" * 41 + b'"}'):
            self.assertIsNone(gd.parse_cancel(raw), raw)


class CancelTests(FleetTestCase):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(gd, "start_thread", support.sync_start_thread)
        p.start()
        self.addCleanup(p.stop)

    def write_pending(self, version="1.2.3", req="m-0123456789abcdef"):
        os.makedirs(os.path.dirname(self.pending), exist_ok=True)
        with open(self.pending, "w") as f:
            json.dump({"version": version, "req": req}, f)

    def send(self, payload, retain=False, topic="/cmd/cancel"):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.agent._on_message(self.client, None, support.FakeMessage(BASE + topic, raw, retain))
        self.drain()

    def test_it_drops_the_pending_update_and_says_so(self):
        self.agent.do_update(command(install="boot"))
        self.assertEqual(self.statuses()[-1]["pending"], "1.2.3")
        self.send({"req": "c-0123456789abcdef"})
        self.assertFalse(os.path.exists(self.pending))
        status = self.statuses()[-1]
        self.assertEqual(status["req"], "c-0123456789abcdef")  # the answer to the cancel
        self.assertIsNone(status["pending"])
        self.assertEqual(status["ota"], {"target": "application", "state": "cancelled", "version": "1.2.3",
                                         "req": "m-0123456789abcdef", "install": "boot", "reason": None})
        self.assertEqual(self.saved_ota()["state"], "cancelled")  # and it stays so after a restart
        self.assertEqual(status["version"], "1.0.0")  # nothing was installed
        self.assertNotIn("install", [c[0] for c in self.apt.calls])
        # the next start has nothing to install
        self.agent._before_connect()
        self.assertFalse(self.agent._busy.locked())

    def test_only_the_version_it_names(self):
        self.write_pending("1.2.3")
        self.send({"req": "c-1", "version": "1.2.4"})
        self.assertTrue(os.path.exists(self.pending))
        status = self.statuses()[-1]
        self.assertEqual((status["req"], status["pending"], status["ota"]), ("c-1", "1.2.3", None))
        self.send({"req": "c-2", "version": "1.2.3"})
        self.assertFalse(os.path.exists(self.pending))
        self.assertEqual(self.statuses()[-1]["ota"]["state"], "cancelled")

    def test_nothing_waits(self):
        gd.write_json_atomic(self.ota, gd.ota_record("done", "1.0.0", "m-1", "now"))
        self.send({"req": "c-1"})
        status = self.statuses()[-1]
        self.assertEqual((status["req"], status["pending"], status["ota"]["state"]), ("c-1", None, "done"))
        self.assertEqual(self.saved_ota()["state"], "done")  # what the last update was is not rewritten

    def test_retained_or_malformed_is_ignored(self):
        self.write_pending()
        with self.assertLogs("go-deploy", "WARNING"):
            self.send({"req": "c-1"}, retain=True)
            self.send(b"cancel everything")
            self.send({"req": "c-1", "extra": 1})
        self.assertTrue(os.path.exists(self.pending))
        self.assertEqual(self.client.published, [])

    def test_a_pending_file_that_is_not_one_is_dropped_too(self):
        os.makedirs(os.path.dirname(self.pending))
        with open(self.pending, "w") as f:
            f.write("{")
        self.send({"req": "c-1"})
        self.assertFalse(os.path.exists(self.pending))
        self.assertIsNone(self.statuses()[-1]["ota"])

    def test_a_download_for_boot_that_is_cancelled_never_becomes_pending(self):
        self.apt.on_download = lambda: self.assertTrue(self.agent.cancel("c-1"))
        self.agent.do_update(command(install="boot"))
        self.assertEqual(self.ota_states(), [("downloading", None), ("cancelled", None)])
        self.assertFalse(os.path.exists(self.pending))
        self.assertEqual(self.saved_ota()["state"], "cancelled")
        # the next update is not cancelled by the one before
        self.apt.on_download = None
        self.agent.do_update(command(version="1.2.4", install="boot"))
        self.assertEqual(self.saved_ota()["state"], "pending")

    def test_cancelled_before_the_download_saves_the_download(self):
        self.apt.depends_result = True
        real = self.apt.update_others

        def others():
            self.agent.cancel("c-1")
            return real()

        self.apt.update_others = others
        self.agent.do_update(command(install="boot"))
        self.assertNotIn("download", [c[0] for c in self.apt.calls])
        self.assertEqual(self.saved_ota()["state"], "cancelled")

    def test_an_install_that_runs_is_never_stopped(self):
        self.apt.on_download = lambda: self.assertFalse(self.agent.cancel("c-1"))
        self.agent.do_update(command(install="now"))
        self.assertEqual(self.saved_ota()["state"], "done")
        self.assertEqual(self.statuses()[-1]["version"], "1.2.3")

    def test_cancel_of_another_version_leaves_the_download(self):
        self.apt.on_download = lambda: self.assertFalse(self.agent.cancel("c-1", "9.9.9"))
        self.agent.do_update(command(install="boot"))
        self.assertEqual(self.saved_ota()["state"], "pending")

    def test_at_the_start_a_cancel_in_the_grace_time_stops_the_install(self):
        self.write_pending()
        worker = threading.Thread(target=self.agent.install_pending, kwargs={"wait": 5, "grace": 5}, daemon=True)
        start = time.monotonic()
        worker.start()
        time.sleep(0.1)
        self.assertEqual(self.apt.calls, [])  # it waits for the fleet to have its say
        self.send({"req": "c-1"})
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - start, 3)  # and does not wait the grace out
        self.assertEqual(self.apt.calls, [])
        self.assertEqual(self.saved_ota()["state"], "cancelled")
        self.assertFalse(os.path.exists(self.pending))

    def test_at_the_start_without_a_cancel_it_installs_after_the_grace_time(self):
        self.write_pending()
        self.agent.install_pending(wait=5, grace=0.05)
        self.assertEqual(self.apt.calls, [("install", "1.2.3", False, True, False)])
        self.assertEqual(self.saved_ota()["state"], "done")

    def test_once_the_pending_install_runs_a_cancel_is_too_late(self):
        self.write_pending()
        seen = []
        real = self.apt.install

        def install(*args, **kwargs):
            seen.append(self.agent.cancel("c-1"))
            return real(*args, **kwargs)

        self.apt.install = install
        self.agent.install_pending(wait=0, grace=0)
        self.assertEqual(seen, [False])
        self.assertEqual(self.saved_ota()["state"], "done")
        self.assertFalse(os.path.exists(self.pending))


class ReleaseCandidateTests(FleetTestCase):
    def test_order(self):
        order = ["1.2.9", "1.3.0-rc1", "1.3.0-rc2", "1.3.0-rc10", "1.3.0-rc99", "1.3.0", "1.3.1-rc1", "1.3.1", "1.10.0-rc1", "1.10.0"]
        for i, a in enumerate(order):
            for j, b in enumerate(order):
                self.assertEqual(gd.compare_versions(a, b), (i > j) - (i < j), (a, b))
        self.assertEqual(gd.compare_versions("1.03.0-rc1", "1.3.0-rc1"), 0)

    def test_it_is_the_order_of_dpkg_on_the_debian_form(self):
        calls = []

        def runner(argv, timeout, env=None):
            calls.append(argv)
            return 0, ""

        # what is not a release (a package made by hand) goes to dpkg, in the Debian form
        self.assertEqual(gd.compare_versions("1.3.0-rc1", "1.3.0+local", runner), -1)
        self.assertEqual(calls[0], ["dpkg", "--compare-versions", "1.3.0~rc1", "lt", "1.3.0+local"])

    def test_translation_only_at_dpkg_and_apt(self):
        for release, deb in (("1.3.0-rc1", "1.3.0~rc1"), ("1.3.0", "1.3.0"), ("10.20.30-rc99", "10.20.30~rc99")):
            self.assertEqual(gd.deb_version(release), deb)
            self.assertEqual(gd.release_version(deb), release)
        for other in ("1.3.0-1", "1.3.0~beta1", "1.3.0~rc0", "1.3.0~rc100", "2:1.3.0~rc1", "", "1.3.0~rc1\n"):
            self.assertEqual(gd.release_version(other), other)
            self.assertEqual(gd.deb_version(other), other)
        self.assertIsNone(gd.release_version(None))

    def test_the_command_takes_a_release_candidate(self):
        raw = json.dumps({"apt": {"package": PKG}, "version": "1.3.0-rc1", "install": "now", "req": "m-1"}).encode()
        self.assertEqual(gd.parse_update_command(raw, PKG)["version"], "1.3.0-rc1")
        self.assertEqual(gd.parse_update_command(raw.replace(b"1.3.0-rc1", b"999.999.999-rc99"), PKG)["version"], "999.999.999-rc99")
        for bad in ("1.3.0~rc1", "1.3.0-rc0", "1.3.0-rc100", "1.3.0-rc", "1.3.0-RC1", "1.3.0-rc1 ", "1.3.0-beta1", "1.3-rc1",
                    "1.3.0-rc01", "1.3.0-rc1-rc2", "1.3.0-rc1\n"):
            with self.assertRaises(gd.Rejection):
                gd.parse_update_command(raw.replace(b'"1.3.0-rc1"', json.dumps(bad).encode()), PKG)

    def test_install_and_status_name_it_as_the_suite_does(self):
        self.agent.do_update(command(version="1.3.0-rc1"))
        self.assertEqual(self.apt.calls[-1], ("install", "1.3.0-rc1", False, False, False))
        with open(self.status_file) as f:
            self.assertIn("Version: 1.3.0~rc1\n", f.read())  # what dpkg has
        status = self.statuses()[-1]
        self.assertEqual((status["version"], status["ota"]["version"], status["ota"]["state"]), ("1.3.0-rc1", "1.3.0-rc1", "done"))

    def test_from_a_candidate_to_its_release_is_up_and_back_is_down(self):
        self.set_installed("1.3.0~rc2")
        self.agent.do_update(command(version="1.3.0", install="boot"))
        self.assertEqual(self.saved_ota()["state"], "pending")
        self.assertEqual(self.statuses()[-1]["pending"], "1.3.0")
        os.remove(self.pending)
        self.agent.do_update(command(version="1.3.0-rc3", install="boot"))
        self.assertEqual(self.saved_ota()["state"], "pending")

        self.set_installed("1.3.0")
        self.apt.calls.clear()
        for version in ("1.3.0-rc3", "1.2.9"):
            self.agent.do_update(command(version=version, install="boot"))
            self.assertEqual((self.saved_ota()["state"], self.saved_ota()["reason"]), ("rejected", "downgrade"))
        self.assertEqual(self.apt.calls, [])
        self.agent.do_update(command(version="1.3.0-rc3", install="now"))  # a person may go back
        self.assertIn(("download", "1.3.0-rc3", True, False), self.apt.calls)
        self.assertEqual(self.statuses()[-1]["version"], "1.3.0-rc3")

    def test_the_same_candidate_again_is_a_reinstall(self):
        self.set_installed("1.3.0~rc1")
        self.agent.do_update(command(version="1.3.0-rc1"))
        self.assertIn(("install", "1.3.0-rc1", False, False, True), self.apt.calls)

    def test_a_pending_candidate_that_became_a_downgrade_is_refused_at_the_start(self):
        self.set_installed("1.3.0")
        os.makedirs(os.path.dirname(self.pending))
        gd.write_json_atomic(self.pending, {"version": "1.3.0-rc1", "req": "m-1"})
        self.agent.install_pending(wait=0, grace=0)
        self.assertEqual(self.apt.calls, [])
        self.assertEqual(self.saved_ota()["reason"], "downgrade")

    def test_a_failed_candidate_rolls_back_to_the_candidate_before(self):
        self.set_installed("1.3.0~rc1")
        self.apt.install_results = ["half", True]
        self.agent.do_update(command(version="1.3.0-rc2"))
        self.assertEqual(self.apt.calls[-1], ("install", "1.3.0-rc1", True, True, False))
        self.assertEqual(self.statuses()[-1]["version"], "1.3.0-rc1")


class OtherSourcesTests(FleetTestCase):
    def test_a_release_without_dependencies_leaves_the_other_sources_alone(self):
        self.apt.depends_result = False
        self.agent.do_update(command())
        self.assertEqual([c[0] for c in self.apt.calls], ["update", "download", "install"])

    def test_a_release_with_dependencies_refreshes_them_first(self):
        for depends in (True, None):  # None: apt could not say
            self.apt.calls.clear()
            self.apt.depends_result = depends
            self.agent.do_update(command())
            self.assertEqual([c[0] for c in self.apt.calls], ["update", "update_others", "download", "install"])
            self.assertEqual(self.saved_ota()["state"], "done")

    def test_a_refresh_that_fails_does_not_stop_a_release_that_resolves(self):
        self.apt.depends_result = True
        self.apt.others_result = "The other apt sources could not be refreshed: W: Failed to fetch http://deb.debian.org"
        self.agent.do_update(command())
        self.assertEqual(self.saved_ota()["state"], "done")
        self.assertNotIn("detail", self.saved_ota())

    def test_the_fleet_source_itself_is_still_strict(self):
        self.apt.depends_result = True
        self.apt.update_result = "signature"
        self.agent.do_update(command())
        self.assertEqual(self.apt.calls, [("update",)])
        self.assertEqual(self.ota_states()[-1], ("failed", "signature"))

    def test_a_dependency_that_does_not_resolve_is_told_as_one(self):
        self.apt.depends_result = True
        self.apt.others_result = "The other apt sources could not be refreshed: W: Failed to fetch http://deb.debian.org"
        self.apt.download_result = False
        self.apt.download_output = ("Reading package lists...\nSome packages could not be installed.\n"
                                    "The following packages have unmet dependencies:\n"
                                    " gocontroll-application : Depends: go-modules (>= 9.0.0) but 2.2.0 is to be installed\n"
                                    "E: Unable to correct problems, you have held broken packages.\n")
        self.agent.do_update(command())
        self.assertEqual(self.ota_states()[-1], ("failed", "dependency"))
        detail = self.saved_ota()["detail"]
        self.assertIn("Depends: go-modules (>= 9.0.0)", detail)
        self.assertTrue(detail.startswith("The other apt sources could not be refreshed"))
        self.assertLessEqual(len(detail), gd.DETAIL_LIMIT)
        self.assertEqual(self.statuses()[-1]["ota"]["detail"], detail)
        self.assertNotIn("install", [c[0] for c in self.apt.calls])
        self.assertEqual(self.statuses()[-1]["version"], "1.0.0")

    def test_another_download_failure_stays_download(self):
        self.apt.download_result = False
        self.agent.do_update(command())
        self.assertEqual(self.ota_states()[-1], ("failed", "download"))
        self.assertNotIn("detail", self.saved_ota())

    def test_reasons_and_states_are_known(self):
        self.assertIn("dependency", gd.OTA_REASONS)
        self.assertIn("cancelled", gd.OTA_STATES)


if __name__ == "__main__":
    unittest.main()
