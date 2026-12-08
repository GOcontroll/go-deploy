"""The local endpoint over a real socket on the loopback: routes, Origin, preflight, bodies."""

import http.client
import json
import os
import socket
import threading
import time
import unittest
from unittest import mock

import support
from test_enrolment import BROKER_PASSWORD, PASSWORD, SERIAL, Controller, body

gd = support.go_deploy()

SUITE = "https://suite.gocontroll.tools"
PORTAL = "https://suite.gocontroll.com"


class EndpointCase(Controller):
    def setUp(self):
        super().setUp()
        self.server = gd.EndpointServer(("127.0.0.1", 0), self.endpoint)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def request(self, method, path, data=None, origin=SUITE, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        send = {"Host": "127.0.0.1:%d" % self.port if host is None else host}
        if origin is not None:
            send["Origin"] = origin
        if data is not None and not isinstance(data, bytes):
            data = json.dumps(data).encode("utf-8")
        if data is not None:
            send["Content-Type"] = "application/json"
        send.update(headers or {})
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in send.items():
            if value is not None:
                conn.putheader(name, value)
        if data is not None and "Content-Length" not in send:
            conn.putheader("Content-Length", str(len(data)))
        conn.endheaders()
        if data:
            conn.send(data)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response, (json.loads(raw) if raw else None)

    def raw(self, data, wait=5.0):
        """Send bytes as they are; what comes back until the other side closes."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=wait)
        self.addCleanup(s.close)
        s.sendall(data)
        out = b""
        try:
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                out += chunk
        except (socket.timeout, ConnectionError):
            pass
        return out

    def nonce(self, origin=SUITE):
        response, answer = self.request("POST", "/fleet/nonce", origin=origin)
        self.assertEqual(response.status, 200, answer)
        return answer["nonce"]

    def proof_body(self, password=PASSWORD, **changes):
        out = body(**changes)
        out.pop("config_password", None)
        out["proof"] = gd.config_proof(password, bytes.fromhex(self.nonce()))
        return out


class InfoTests(EndpointCase):
    def test_info_to_a_page_of_the_suite(self):
        for origin in (SUITE, PORTAL, "http://localhost:8787", "http://127.0.0.1", "http://localhost"):
            response, info = self.request("GET", "/info", origin=origin)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Access-Control-Allow-Origin"), origin)
            self.assertEqual(response.getheader("Vary"), "Origin")
            self.assertEqual(response.getheader("Content-Type"), "application/json")
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(response.getheader("Server"), "go-deploy")
            self.assertEqual(info["server"]["name"], "go-deploy")
            self.assertEqual(info["controller"]["serial"], SERIAL)
            self.assertEqual(info["fleet"]["hasPassword"], False)
            self.assertEqual(info["fleet"]["enrolment"], "open")

    def test_info_without_an_origin(self):
        response, info = self.request("GET", "/info", origin=None)  # curl on the bench
        self.assertEqual(response.status, 200)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        self.assertEqual(info["fleet"]["mode"], "blank")

    def test_another_page_gets_nothing(self):
        for origin in ("https://evil.example", "https://suite.gocontroll.tools.evil.example", "http://suite.gocontroll.tools",
                       "https://suite.gocontroll.tools:8443", "null", "https://SUITE.gocontroll.tools", "http://localhost.evil.example",
                       "http://localhost:99999x", "https://localhost"):
            for method, path in (("GET", "/info"), ("POST", "/application/stop"), ("POST", "/fleet/nonce"), ("POST", "/fleet"),
                                 ("OPTIONS", "/fleet")):
                response, answer = self.request(method, path, origin=origin)
                self.assertEqual((response.status, answer["error"]), (403, "origin"), (origin, path))
                self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        self.assertEqual([c for c in self.commands if c[0] == "systemctl" and c[1] in ("start", "stop")], [])

    def test_two_origins_are_none(self):
        out = self.raw(b"GET /info HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: %s\r\nOrigin: https://evil.example\r\n\r\n" % SUITE.encode())
        self.assertTrue(out.startswith(b"HTTP/1.0 403"), out[:40])
        self.assertNotIn(b"Access-Control-Allow-Origin", out)

    def test_a_name_as_host_is_refused(self):
        for host in ("controller.evil.example", "suite.gocontroll.tools", "evil.example:8002", "", "192.168.1.13:80:80",
                     "192.168.1.13:x", "a" * 200):
            response, answer = self.request("GET", "/info", host=host)
            self.assertEqual((response.status, answer["error"]), (403, "host"), host)
        out = self.raw(b"GET /info HTTP/1.0\r\n\r\n")  # no Host at all
        self.assertTrue(out.startswith(b"HTTP/1.0 403"))
        for host in ("192.168.1.13:8002", "192.168.1.13", "localhost:8002", "[fe80::1]:8002", "[::1]"):
            self.assertEqual(self.request("GET", "/info", host=host)[0].status, 200, host)

    def test_only_from_its_own_network(self):
        for address, local in (("192.168.1.50", True), ("10.4.5.6", True), ("172.16.0.1", True), ("172.31.255.254", True),
                               ("169.254.10.10", True), ("127.0.0.1", True), ("::1", True), ("fe80::1%eth0", True),
                               ("fd00::1", True), ("::ffff:192.168.1.5", True),
                               ("8.8.8.8", False), ("172.32.0.1", False), ("100.64.0.1", False), ("2001:db8::1", False),
                               ("::ffff:8.8.8.8", False), ("", False), ("nonsense", False)):
            self.assertEqual(gd.is_local_peer(address), local, address)
        with mock.patch.object(gd, "is_local_peer", return_value=False):
            response, answer = self.request("GET", "/info")
            self.assertEqual((response.status, answer["error"]), (403, "network"))
            response, answer = self.request("POST", "/fleet", body())
            self.assertEqual((response.status, answer["error"]), (403, "network"))
        self.assertFalse(os.path.exists(self.path("CONFIG_PATH")))

    def test_routes_and_methods(self):
        for path in ("/", "/info/", "/INFO", "/fleet/", "/fleet/x", "/application", "/application/restart", "/upload", "/xcp",
                     "/info/../fleet", "/%69nfo", "*"):
            for method in ("GET", "POST", "OPTIONS"):
                response, answer = self.request(method, path)
                self.assertEqual((response.status, answer["error"]), (404, "not_found"), (method, path))
        for method, path, allow in (("POST", "/info", "GET, OPTIONS"), ("GET", "/fleet", "POST, OPTIONS"),
                                    ("GET", "/fleet/nonce", "POST, OPTIONS"), ("GET", "/application/stop", "POST, OPTIONS")):
            response, answer = self.request(method, path)
            self.assertEqual((response.status, answer["error"], response.getheader("Allow")), (405, "method", allow))
        for method in ("PUT", "DELETE", "PATCH", "HEAD", "TRACE", "CONNECT"):
            out = self.raw(("%s /fleet HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: %s\r\n\r\n" % (method, SUITE)).encode())
            self.assertTrue(out.startswith(b"HTTP/1.0 501"), (method, out[:30]))
        self.assertEqual(self.request("GET", "/info?x=1")[0].status, 200)

    def test_an_error_is_json_and_never_what_was_sent(self):
        for data in (b"GET /<script>alert(1)</script> HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
                     b"NONSENSE\r\n\r\n", b"GET /info HTTP/9.9\r\nHost: 127.0.0.1\r\n\r\n",
                     b"GET " + b"/a" * 40000 + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
                     b"GET /info HTTP/1.1\r\n" + b"X-A: b\r\n" * 200 + b"\r\n",
                     b"GET /info HTTP/1.1\r\nHost: 127.0.0.1\r\nX: " + b"a" * 70000 + b"\r\n\r\n"):
            out = self.raw(data)
            head, _sep, payload = out.partition(b"\r\n\r\n")
            self.assertRegex(head.split(b"\r\n")[0], rb"HTTP/1\.0 [45][0-9][0-9]", data[:40])
            self.assertNotIn(b"<script>", out)
            self.assertNotIn(b"Python", out)
            self.assertIn("error", json.loads(payload))


class PreflightTests(EndpointCase):
    def test_preflight(self):
        for path in ("/info", "/fleet", "/fleet/nonce", "/application/start"):
            for origin in (SUITE, PORTAL):
                response, answer = self.request("OPTIONS", path, origin=origin, headers={
                    "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type",
                    "Access-Control-Request-Private-Network": "true"})
                self.assertEqual(response.status, 204)
                self.assertIsNone(answer)
                self.assertEqual(response.getheader("Access-Control-Allow-Origin"), origin)
                self.assertEqual(response.getheader("Access-Control-Allow-Methods"), "GET, POST, OPTIONS")
                self.assertEqual(response.getheader("Access-Control-Allow-Headers"), "content-type")
                self.assertEqual(response.getheader("Access-Control-Allow-Private-Network"), "true")
                self.assertEqual(response.getheader("Access-Control-Max-Age"), "600")
                self.assertEqual(response.getheader("Vary"), "Origin")
                self.assertEqual(response.getheader("Content-Length"), "0")

    def test_preflight_without_an_origin(self):
        response, answer = self.request("OPTIONS", "/fleet", origin=None)
        self.assertEqual((response.status, answer["error"]), (403, "origin"))
        self.assertIsNone(response.getheader("Access-Control-Allow-Private-Network"))


class ApplicationTests(EndpointCase):
    def test_start_and_stop(self):
        response, info = self.request("POST", "/application/stop")
        self.assertEqual((response.status, info["application"]["running"]), (200, False))
        self.assertEqual(self.request("POST", "/application/start", origin=None)[0].status, 200)
        self.assertEqual([c for c in self.commands if c[0] == "systemctl" and c[1] in ("start", "stop")],
                         [["systemctl", "stop", "go-simulink"], ["systemctl", "start", "go-simulink"]])


class FleetTests(EndpointCase):
    def test_first_enrolment_then_one_with_the_proof(self):
        response, info = self.request("POST", "/fleet", body(), origin=PORTAL)
        self.assertEqual(response.status, 200, info)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), PORTAL)
        self.assertEqual((info["fleet"]["mode"], info["fleet"]["app_id"], info["fleet"]["hasPassword"], info["fleet"]["enrolment"]),
                         ("fleet", "GS-QNE46V94", True, "proof"))
        text = json.dumps(info)
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn(BROKER_PASSWORD, text)
        for _ in range(100):  # the answer first, then the start with the new settings
            if self.enrolled:
                break
            time.sleep(0.02)
        self.assertEqual(self.enrolled, [1])

        # Again without the proof: refused, and nothing starts again.
        response, answer = self.request("POST", "/fleet", body(app_id="GS-OTHER"))
        self.assertEqual((response.status, answer["error"]), (409, "has_password"))
        out = body(app_id="GS-OTHER")
        out.pop("config_password")
        response, answer = self.request("POST", "/fleet", out)
        self.assertEqual((response.status, answer["error"], answer["field"]), (400, "invalid", "proof"))

        response, info = self.request("POST", "/fleet", self.proof_body(app_id="GS-AB12CD34"))
        self.assertEqual((response.status, info["fleet"]["app_id"]), (200, "GS-AB12CD34"))
        time.sleep(0.2)
        self.assertEqual(self.enrolled, [1, 1])

    def test_the_nonce_route(self):
        response, answer = self.request("POST", "/fleet/nonce")
        self.assertEqual((response.status, answer["error"]), (409, "no_password"))  # blank: nothing to prove
        self.request("POST", "/fleet", body())
        response, answer = self.request("POST", "/fleet/nonce")
        self.assertEqual(response.status, 200)
        self.assertEqual((list(answer), answer["serial"], answer["expires_in"]), (["serial", "nonce", "expires_in"], SERIAL, 120))
        self.assertRegex(answer["nonce"], r"\A[0-9a-f]{32}\Z")
        self.assertEqual(response.getheader("Cache-Control"), "no-store")

    def test_a_wrong_proof_a_replay_and_the_lock(self):
        self.request("POST", "/fleet", body())
        good = self.proof_body()
        with self.assertLogs("go-deploy", "WARNING"):
            bad = dict(self.proof_body(), proof="0" * 64)
            response, answer = self.request("POST", "/fleet", bad)
            self.assertEqual((response.status, answer), (403, {
                "error": "proof", "message": "The proof does not match the configuration password of this controller."}))
            # the nonce the good proof was made for was replaced when the bad one asked: a replay is no use
            response, answer = self.request("POST", "/fleet", good)
            self.assertEqual((response.status, answer["error"]), (409, "nonce"))
            for _ in range(gd.PROOF_FREE - 1):
                self.assertEqual(self.request("POST", "/fleet", dict(self.proof_body(), proof="f" * 64))[0].status, 403)
        response, answer = self.request("POST", "/fleet/nonce")
        self.assertEqual((response.status, answer["error"]), (429, "locked"))
        self.assertEqual(response.getheader("Retry-After"), str(answer["retry_after"]))
        self.assertTrue(0 < answer["retry_after"] <= 30)
        self.now[0] += 31
        response, info = self.request("POST", "/fleet", self.proof_body())
        self.assertEqual(response.status, 200, info)
        self.assertEqual(len(self.enrolled), 2)

    def test_without_an_origin_no_enrolment(self):
        for path, data in (("/fleet", body()), ("/fleet/nonce", None)):
            response, answer = self.request("POST", path, data, origin=None)
            self.assertEqual((response.status, answer["error"]), (403, "origin"))
        self.assertFalse(os.path.exists(self.path("CONFIG_PATH")))

    def test_the_content_type(self):
        for content_type in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None, "application/jsonx"):
            response, answer = self.request("POST", "/fleet", body(), headers={"Content-Type": content_type})
            self.assertEqual((response.status, answer["error"]), (415, "content_type"), content_type)
        response, _info = self.request("POST", "/fleet", body(), headers={"Content-Type": "Application/JSON; charset=utf-8"})
        self.assertEqual(response.status, 200)

    def test_bodies_that_are_too_large_or_not_whole(self):
        head = ("POST /fleet HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: %s\r\nContent-Type: application/json\r\n" % SUITE).encode()
        cases = (
            (b"Content-Length: %d\r\n\r\n" % (gd.HTTP_MAX_BODY + 1), 413, "too_large"),
            (b"Content-Length: 999999999\r\n\r\n", 413, "too_large"),
            (b"Content-Length: 99999999999999999999\r\n\r\n", 411, "length"),
            (b"\r\n{}", 411, "length"),
            (b"Content-Length: -1\r\n\r\n", 411, "length"),
            (b"Content-Length: 2\r\nContent-Length: 2\r\n\r\n{}", 411, "length"),
            (b"Content-Length: x\r\n\r\n", 411, "length"),
            (b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n", 411, "length"),
            (b"Transfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{}", 411, "length"),
            (b"Content-Length: 2\r\n\r\n{}", 400, "invalid"),
            (b"Content-Length: 0\r\n\r\n", 400, "json"),
            (b"Content-Length: 5\r\n\r\n\xff\xfe{}]", 400, "json"),
        )
        for tail, status, code in cases:
            out = self.raw(head + tail)
            self.assertTrue(out.startswith(b"HTTP/1.0 %d" % status), (tail[:40], out[:40]))
            self.assertEqual(json.loads(out.partition(b"\r\n\r\n")[2])["error"], code, tail[:40])
        # The largest body that is taken is read whole (and then refused for what is in it).
        data = json.dumps(dict(body(), padding="x" * (gd.HTTP_MAX_BODY - 700))).encode()
        self.assertLessEqual(len(data), gd.HTTP_MAX_BODY)
        response, answer = self.request("POST", "/fleet", data)
        self.assertEqual((response.status, answer["error"]), (400, "unknown_field"))
        self.assertFalse(os.path.exists(self.path("CONFIG_PATH")))
        self.assertEqual(self.enrolled, [])

    def test_a_body_that_stops_halfway(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(("POST /fleet HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
                   "Content-Length: 100\r\n\r\n{\"v\":1" % SUITE).encode())
        s.shutdown(socket.SHUT_WR)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            out += chunk
        self.assertTrue(out.startswith(b"HTTP/1.0 400"), out[:40])
        self.assertEqual(json.loads(out.partition(b"\r\n\r\n")[2])["error"], "body")

    def test_a_request_that_takes_too_long_is_cut_off(self):
        with mock.patch.object(gd, "HTTP_REQUEST_TIMEOUT", 0.3):
            start = time.monotonic()
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            self.addCleanup(s.close)
            s.sendall(("POST /fleet HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
                       "Content-Length: 100\r\n\r\n{" % SUITE).encode())
            try:
                out = s.recv(65536)
            except ConnectionError:
                out = b""
            self.assertLess(time.monotonic() - start, 4)
            self.assertFalse(out.startswith(b"HTTP/1.0 200"))
        self.assertFalse(os.path.exists(self.path("CONFIG_PATH")))
        self.assertEqual(self.request("GET", "/info")[0].status, 200)  # and the endpoint goes on

    def test_a_silent_connection_does_not_hold_the_endpoint(self):
        idle = [socket.create_connection(("127.0.0.1", self.port), timeout=5) for _ in range(gd.HTTP_MAX_CONNECTIONS + 4)]
        try:
            time.sleep(0.2)
            # every place is taken: one more is closed without an answer, and never waits
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            s.sendall(b"GET /info HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
            try:
                self.assertEqual(s.recv(100), b"")
            except ConnectionError:
                pass
            s.close()
        finally:
            for s in idle:
                s.close()
        for _ in range(100):
            try:
                if self.request("GET", "/info")[0].status == 200:
                    break
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.05)
        else:
            self.fail("the endpoint did not come back")

    def test_one_enrolment_at_a_time(self):
        self.endpoint._enrolling.acquire()
        try:
            response, answer = self.request("POST", "/fleet", body())
            self.assertEqual((response.status, answer["error"]), (409, "enrolling"))
        finally:
            self.endpoint._enrolling.release()

    def test_two_at_once_one_wins_and_the_other_is_told(self):
        results = []
        gate = threading.Barrier(2)

        def enrol(password, app_id):
            gate.wait()
            response, answer = self.request("POST", "/fleet", body(config_password=password, app_id=app_id))
            results.append((response.status, app_id, answer.get("error")))

        threads = [threading.Thread(target=enrol, args=("Abcdefgh23456789XYZk", "GS-FIRST")),
                   threading.Thread(target=enrol, args=("Zyxwvuts98765432ABCd", "GS-SECOND"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        won = [r for r in results if r[0] == 200]
        lost = [r for r in results if r[0] != 200]
        self.assertEqual((len(won), len(lost)), (1, 1), results)
        self.assertIn(lost[0][2], ("enrolling", "has_password"))
        self.assertEqual(lost[0][0], 409)
        # the settings and the password are of the same one
        password = "Abcdefgh23456789XYZk" if won[0][1] == "GS-FIRST" else "Zyxwvuts98765432ABCd"
        self.assertEqual(self.read("CONFIG_PASSWORD_FILE"), password.encode() + b"\n")
        self.assertIn(("app_id = %s\n" % won[0][1]).encode(), self.read("CONFIG_PATH"))

    def test_an_error_inside_is_a_500_without_details(self):
        with mock.patch.object(self.endpoint, "info", side_effect=RuntimeError("secret detail")), \
                self.assertLogs("go-deploy", "ERROR"):
            response, answer = self.request("GET", "/info")
        self.assertEqual((response.status, answer), (500, {"error": "internal", "message": "The request could not be handled."}))


class ServeTests(unittest.TestCase):
    def test_a_port_that_is_taken_is_tried_again(self):
        taken = socket.socket()
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        port = taken.getsockname()[1]
        stop = threading.Event()
        endpoint = gd.Endpoint(runner=lambda argv, timeout, env=None: (1, ""))
        with mock.patch.object(gd.EndpointServer, "allow_reuse_address", False), self.assertLogs("go-deploy", "ERROR"):
            thread = threading.Thread(target=gd.serve_endpoint, args=(endpoint, stop, "127.0.0.1", port, 0.05), daemon=True)
            thread.start()
            time.sleep(0.3)
            self.assertTrue(thread.is_alive())
            taken.close()
            answer = None
            for _ in range(100):
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                    conn.request("GET", "/info")
                    answer = conn.getresponse().status
                    conn.close()
                    break
                except OSError:
                    time.sleep(0.05)
            stop.set()
            thread.join(5)
        self.assertEqual(answer, 200)
        self.assertFalse(thread.is_alive())

    def test_the_port(self):
        self.assertEqual((gd.HTTP_HOST, gd.HTTP_PORT), ("0.0.0.0", 8002))


if __name__ == "__main__":
    unittest.main()
