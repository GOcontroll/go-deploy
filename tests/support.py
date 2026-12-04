"""Loads the go-deploy script (no .py extension) and the MQTT bridge with paho stubbed.

Nothing here needs paho-mqtt, root or a controller: the fake client records what would go over
MQTT, and the paths of the scripts are pointed at temporary directories by the tests.
"""

import importlib.machinery
import importlib.util
import logging
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeMessageInfo:
    rc = 0

    def is_published(self):
        return True


class FakeClient:
    """Records what paho would send. Accepts the constructor arguments of paho 1.x and 2.x."""

    def __init__(self, client_id="", clean_session=None, userdata=None, protocol=4,
                 transport="tcp", **kwargs):
        self.client_id = client_id
        self.clean_session = clean_session
        self.protocol = protocol
        self.kwargs = kwargs
        self.published = []
        self.subscribed = []
        self.will = None
        self.tls_context = None
        self.credentials = None
        self.connected = True
        self.on_connect = self.on_disconnect = self.on_message = None

    def username_pw_set(self, username, password=None):
        self.credentials = (username, password)

    def tls_set_context(self, context=None):
        self.tls_context = context

    def will_set(self, topic, payload=None, qos=0, retain=False):
        self.will = (topic, payload, qos, retain)

    def reconnect_delay_set(self, min_delay=1, max_delay=120):
        pass

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))
        return FakeMessageInfo()

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic if isinstance(topic, list) else (topic, qos))

    def connect_async(self, host, port=1883, keepalive=60):
        pass

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def is_connected(self):
        return self.connected


class FakeMessage:
    def __init__(self, topic, payload, retain=False):
        self.topic = topic
        self.payload = payload if isinstance(payload, bytes) else payload.encode("utf-8")
        self.retain = retain


def stub_paho():
    client = types.ModuleType("paho.mqtt.client")
    client.Client = FakeClient
    client.MQTTv311 = 4
    client.MQTT_ERR_SUCCESS = 0
    mqtt_pkg = types.ModuleType("paho.mqtt")
    mqtt_pkg.client = client
    paho = types.ModuleType("paho")
    paho.mqtt = mqtt_pkg
    sys.modules.update({"paho": paho, "paho.mqtt": mqtt_pkg, "paho.mqtt.client": client})
    return client


def _load(name, filename, logger):
    if name in sys.modules:
        return sys.modules[name]
    stub_paho()
    path = os.path.join(ROOT, filename)
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    logging.getLogger(logger).setLevel(logging.CRITICAL + 1)  # quiet; assertLogs still works
    return module


def go_deploy():
    return _load("go_deploy", "go-deploy", "go-deploy")


def bridge():
    return _load("gocontroll_mqtt_bridge", "gocontroll-mqtt-bridge.py", "mqtt-bridge")


def fake_stat(mode, uid=0, size=10):
    """An os.stat_result: (mode, ino, dev, nlink, uid, gid, size, atime, mtime, ctime)."""
    return os.stat_result((mode, 1, 1, 1, uid, 0, size, 0, 0, 0))


def sync_start_thread(target, args=(), name=""):
    """Replaces go-deploy's start_thread: the worker runs at once, its result is there."""
    target(*args)
