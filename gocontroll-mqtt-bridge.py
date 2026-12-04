#!/usr/bin/env python3
"""GOcontroll MQTT bridge — bidirectioneel. Draait op de VPS naast EMQX, niet op een controller.

Richting 1 (Worker → EMQX): HTTP POST /publish van de Cloudflare Worker, HMAC-SHA256 over de
  body gecontroleerd, daarna gepubliceerd op EMQX (alleen gocontroll/<serial>/cmd/<naam>).

Richting 2 (EMQX → Worker): luistert op gocontroll/+/status/update en stuurt elk bericht door
  naar de Worker (/api/mqtt-status) met een HMAC-SHA256-handtekening.

Geheimen staan niet in dit bestand. Ze komen uit de omgeving (BRIDGE_HMAC_SECRET,
BRIDGE_MQTT_PASSWORD, bijvoorbeeld via EnvironmentFile= van de systemd-unit) of uit een bestand
van root met mode 0600 (BRIDGE_SECRETS_FILE, standaard /etc/gocontroll-mqtt-bridge/secrets, regels
KEY=waarde). Zonder beide start de bridge niet.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Mapping, Optional

try:
    import paho.mqtt.client as mqtt
except ImportError:  # main() refuses to start without it; the tests stub it
    mqtt = None  # type: ignore[assignment]

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s mqtt-bridge: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("mqtt-bridge")

DEFAULT_SECRETS_FILE = "/etc/gocontroll-mqtt-bridge/secrets"
DEFAULT_WEBHOOK = "https://gocontroll-db.rickgijsberts.workers.dev/api/mqtt-status"
SECRET_KEYS = ("BRIDGE_HMAC_SECRET", "BRIDGE_MQTT_PASSWORD")
MIN_HMAC_SECRET = 32
MAX_BODY = 64 * 1024
PUBLISH_TIMEOUT = 5.0
# De Worker publiceert alleen commando's: gocontroll/<serial>/cmd/update en .../cmd/tunnel.
TOPIC_RE = re.compile(r"gocontroll/[A-Za-z0-9._-]{1,64}/cmd/[a-z]{1,32}")


class SettingsError(Exception):
    """The bridge cannot start; the message never holds a secret."""


class Settings:
    def __init__(self, hmac_secret: bytes, mqtt_password: str, env: Mapping[str, str]) -> None:
        self.hmac_secret = hmac_secret
        self.mqtt_password = mqtt_password
        self.mqtt_host = env.get("BRIDGE_MQTT_HOST", "localhost")
        self.mqtt_user = env.get("BRIDGE_MQTT_USER", "bridge")
        self.webhook = env.get("BRIDGE_WORKER_WEBHOOK", DEFAULT_WEBHOOK)
        try:
            self.mqtt_port = int(env.get("BRIDGE_MQTT_PORT", "28741"))
            self.http_port = int(env.get("BRIDGE_HTTP_PORT", "9190"))
        except ValueError:
            raise SettingsError("BRIDGE_MQTT_PORT and BRIDGE_HTTP_PORT must be numbers")
        if not self.webhook.startswith("https://"):
            raise SettingsError("BRIDGE_WORKER_WEBHOOK must be an https:// URL")

    def __repr__(self) -> str:  # never a secret
        return "Settings(mqtt=%s@%s:%d, http=127.0.0.1:%d)" % (
            self.mqtt_user, self.mqtt_host, self.mqtt_port, self.http_port)


def read_secrets_file(path: str) -> Dict[str, str]:
    """KEY=value lines of a file that only root may read (and nobody else may write)."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise SettingsError("cannot read %s: %s" % (path, exc.strerror or exc))
    if not stat.S_ISREG(st.st_mode):
        raise SettingsError("%s is not a regular file" % path)
    if st.st_uid != 0:
        raise SettingsError("%s must be owned by root" % path)
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise SettingsError("%s must not be readable by group or others (chmod 600)" % path)
    values: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for number, line in enumerate(f, 1):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                key, sep, value = line.partition("=")
                if not sep:
                    raise SettingsError("%s line %d is not KEY=value" % (path, number))
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key.strip()] = value
    except (OSError, UnicodeDecodeError) as exc:
        raise SettingsError("cannot read %s: %s" % (path, type(exc).__name__))
    return values


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    """Secrets from the environment first, then from the secrets file. Both are required."""
    values = {key: env[key] for key in SECRET_KEYS if env.get(key)}
    missing = [key for key in SECRET_KEYS if key not in values]
    if missing:
        path = env.get("BRIDGE_SECRETS_FILE", DEFAULT_SECRETS_FILE)
        from_file = read_secrets_file(path)
        for key in missing:
            if from_file.get(key):
                values[key] = from_file[key]
    missing = [key for key in SECRET_KEYS if key not in values]
    if missing:
        raise SettingsError("missing %s (environment or secrets file)" % ", ".join(missing))
    if len(values["BRIDGE_HMAC_SECRET"]) < MIN_HMAC_SECRET:
        raise SettingsError("BRIDGE_HMAC_SECRET is shorter than %d characters" % MIN_HMAC_SECRET)
    return Settings(values["BRIDGE_HMAC_SECRET"].encode("utf-8"), values["BRIDGE_MQTT_PASSWORD"], env)


def sign(secret: bytes, body: bytes) -> str:
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


def parse_publish(body: bytes) -> Optional[Dict[str, Any]]:
    """{topic, payload, qos} of a POST /publish, or None when it is not one the Worker sends."""
    try:
        data = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    topic, payload, qos = data.get("topic"), data.get("payload"), data.get("qos", 1)
    if not isinstance(topic, str) or not TOPIC_RE.fullmatch(topic):
        return None
    if not isinstance(payload, str) or len(payload) > MAX_BODY:
        return None
    if isinstance(qos, bool) or qos not in (0, 1, 2):
        return None
    return {"topic": topic, "payload": payload, "qos": qos}


def new_mqtt_client(client_id: str):
    kwargs: Dict[str, Any] = {"client_id": client_id, "protocol": mqtt.MQTTv311, "clean_session": True}
    if hasattr(mqtt, "CallbackAPIVersion"):  # paho 2: keep the 1.x callback signatures
        kwargs["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION1
    return mqtt.Client(**kwargs)


class Bridge:
    """One MQTT connection: subscribes to status/update and publishes the Worker's commands.

    Publishing goes through paho, not mosquitto_pub: a password on a command line is readable
    by every user of the VPS (ps, /proc/<pid>/cmdline).
    """

    def __init__(self, settings: Settings, client: Any = None) -> None:
        self.settings = settings
        self.client = client if client is not None else new_mqtt_client("go-bridge-sub")

    def start(self) -> None:
        self.client.username_pw_set(self.settings.mqtt_user, self.settings.mqtt_password)
        self.client.reconnect_delay_set(min_delay=5, max_delay=60)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.connect_async(self.settings.mqtt_host, self.settings.mqtt_port, keepalive=60)
        self.client.loop_start()

    def _on_connect(self, client, _ud, _flags, rc) -> None:
        if rc == 0:
            client.subscribe("gocontroll/+/status/update", qos=1)
            log.info("Subscriber verbonden — luistert op gocontroll/+/status/update")
        else:
            log.error("Subscriber verbinding mislukt (rc=%d)", rc)

    def _on_message(self, _client, _ud, msg) -> None:
        try:
            payload_str = msg.payload.decode("utf-8")
            threading.Thread(target=self.forward_to_worker, args=(msg.topic, payload_str),
                             daemon=True).start()
        except Exception as exc:
            log.warning("Verwerking status mislukt: %s", exc)

    def forward_to_worker(self, topic: str, payload_str: str) -> None:
        try:
            body = json.dumps({"topic": topic, "payload": payload_str}).encode("utf-8")
            req = urllib.request.Request(
                self.settings.webhook,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Bridge-Sig": sign(self.settings.hmac_secret, body),
                    "User-Agent": "gocontroll-mqtt-bridge/1.1",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10):
                pass
            log.info("Status doorgestuurd: %s", topic)
        except Exception as exc:
            log.warning("Doorsturen naar Worker mislukt: %s", exc)

    def publish(self, topic: str, payload: str, qos: int) -> int:
        """Publish and wait for the broker; an HTTP status for the Worker."""
        is_connected = getattr(self.client, "is_connected", None)
        if is_connected is not None and not is_connected():
            return 503  # not queued: a command delivered later than the Worker thinks is worse
        info = self.client.publish(topic, payload, qos=qos)
        if getattr(info, "rc", 0) != 0:
            return 502
        deadline = time.monotonic() + PUBLISH_TIMEOUT
        while qos > 0 and not info.is_published():
            if time.monotonic() > deadline:
                return 504
            time.sleep(0.02)
        return 200


def make_handler(settings: Settings, bridge: Bridge):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # journald logs al via stdout

        def _answer(self, code: int, body: bytes = b"") -> None:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_POST(self):
            # Any path, as before (the proxy in front decides which one reaches us); the HMAC
            # over the body is the access control.
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_BODY:
                self._answer(413 if length > MAX_BODY else 400)
                return
            body = self.rfile.read(length)
            sig = self.headers.get("X-Bridge-Sig", "").encode("utf-8", "replace")
            if not hmac.compare_digest(sig, sign(settings.hmac_secret, body).encode("ascii")):
                self._answer(403)
                return
            message = parse_publish(body)
            if message is None:
                log.warning("Publish geweigerd: geen geldig commando")
                self._answer(400)
                return
            try:
                code = bridge.publish(message["topic"], message["payload"], message["qos"])
            except Exception as exc:
                log.error("Publish mislukt: %s", exc)
                code = 500
            if code != 200:
                log.error("Publish naar %s mislukt (%d)", message["topic"], code)
            self._answer(code, b"ok" if code == 200 else b"")

    return Handler


class ReuseServer(HTTPServer):
    allow_reuse_address = True


def main() -> int:
    try:
        settings = load_settings()
    except SettingsError as exc:
        log.error("%s — not starting", exc)
        return 1
    if mqtt is None:
        log.error("python3-paho-mqtt is not installed — not starting")
        return 1
    bridge = Bridge(settings)
    bridge.start()
    server = ReuseServer(("127.0.0.1", settings.http_port), make_handler(settings, bridge))
    log.info("HTTP bridge gestart op poort %d", settings.http_port)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
