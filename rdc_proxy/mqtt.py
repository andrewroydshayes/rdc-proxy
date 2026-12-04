"""MQTT publishing for Home Assistant ingestion with upfront discovery and mode sensors."""

from datetime import datetime, timedelta
import json
import re
import threading
import time

from rdc_proxy.config import CFG
from rdc_proxy.wire import PARAM_MAP

FIELD_UNITS = {name: units for name, _transform, units in PARAM_MAP.values()}
HA_UNITS = {
    "C": "\u00b0C",
    "VAR": "var",
}

FIELD_META = {
    "batteryVoltageV": {"device_class": "voltage", "state_class": "measurement"},
    "controllerTempC": {"device_class": "temperature", "state_class": "measurement"},
    "engineFrequencyHz": {"device_class": "frequency", "state_class": "measurement"},
    "engineFrequencyHz_2": {"device_class": "frequency", "state_class": "measurement"},
    "engineSpeedRpm": {"state_class": "measurement"},
    "engineSpeedRpm_2": {"state_class": "measurement"},
    "generatorVoltageV": {"device_class": "voltage", "state_class": "measurement"},
    "generatorVoltageV_2": {"device_class": "voltage", "state_class": "measurement"},
    "generatorVoltageV_3": {"device_class": "voltage", "state_class": "measurement"},
    "generatorVoltageV_4": {"device_class": "voltage", "state_class": "measurement"},
    "generatorLoadW": {"device_class": "power", "state_class": "measurement"},
    "generatorLoadPercent": {"state_class": "measurement", "icon": "mdi:gauge"},
    "generatorCurrentA": {"device_class": "current", "state_class": "measurement"},
    "generatorPowerFactor": {"device_class": "power_factor", "state_class": "measurement"},
    "generatorApparentPowerVA": {"device_class": "apparent_power", "state_class": "measurement"},
    "generatorReactivePowerVAR": {"device_class": "reactive_power", "state_class": "measurement"},
    "lubeOilTempC": {"device_class": "temperature", "state_class": "measurement"},
    "maintHoursSinceLast": {"device_class": "duration", "state_class": "total_increasing"},
    "timestamp": {
        "device_class": "timestamp",
        "enabled_by_default": False,
        "entity_category": "diagnostic",
    },
    "totalOperationHours": {"device_class": "duration", "state_class": "total_increasing"},
    "totalOperationHours_2": {"device_class": "duration", "state_class": "total_increasing"},
    "totalRuntimeHours": {"device_class": "duration", "state_class": "total_increasing"},
    "utilityFrequencyHz": {"device_class": "frequency", "state_class": "measurement"},
    "utilityVoltageV": {"device_class": "voltage", "state_class": "measurement"},
    "utilityVoltageV_B": {"device_class": "voltage", "state_class": "measurement"},
}

UPFRONT_FIELDS = [
    "batteryVoltageV",
    "utilityVoltageV",
    "utilityVoltageV_B",
    "utilityFrequencyHz",
    "controllerTempC",
    "engineSpeedRpm",
    "generatorVoltageV",
    "engineFrequencyHz",
    "generatorLoadW",
    "generatorLoadPercent",
    "generatorCurrentA",
    "totalRuntimeHours",
    "totalOperationHours",
    "maintHoursSinceLast",
]

CUSTOM_ENTITIES = {
    "mode": {
        "component": "sensor",
        "name": "Generator Mode",
        "icon": "mdi:generator-stationary",
    },
    "running": {
        "component": "binary_sensor",
        "name": "Generator Running",
        "device_class": "running",
        "payload_on": "ON",
        "payload_off": "OFF",
    },
    "utility_power": {
        "component": "binary_sensor",
        "name": "Utility Power",
        "device_class": "power",
        "payload_on": "ON",
        "payload_off": "OFF",
    },
    "proxy_mode": {
        "component": "sensor",
        "name": "Proxy Mode",
        "icon": "mdi:server-network",
        "entity_category": "diagnostic",
    },
    "oil_check_warn": {
        "component": "binary_sensor",
        "name": "Oil Check Warning",
        "device_class": "problem",
        "entity_category": "diagnostic",
        "payload_on": "ON",
        "payload_off": "OFF",
    },
    "oil_runtime_since_check": {
        "component": "sensor",
        "name": "Oil Runtime Since Check",
        "device_class": "duration",
        "entity_category": "diagnostic",
        "unit_of_measurement": "h",
    },
}

DEVICE_FIELDS = {"modelCode", "serialNumber"}

SIGNIFICANT_DELTAS = {
    "utilityVoltageV": 2.0,
    "utilityVoltageV_B": 2.0,
    "generatorVoltageV": 2.0,
    "generatorVoltageV_2": 2.0,
    "generatorVoltageV_3": 2.0,
    "generatorVoltageV_4": 2.0,
    "batteryVoltageV": 0.2,
    "engineSpeedRpm": 50,
    "engineFrequencyHz": 0.5,
    "utilityFrequencyHz": 0.2,
    "generatorLoadW": 100.0,
    "generatorLoadPercent": 2,
    "generatorCurrentA": 1.0,
    "lubeOilTempC": 1.0,
    "controllerTempC": 1.0,
    "totalRuntimeHours": 0.05,
    "totalOperationHours": 0.1,
    "maintHoursSinceLast": 0.1,
}


def _slug(value):
    return re.sub(r"[^a-z0-9_]+", "_", value.lower()).strip("_")


def _field_slug(field):
    return _slug(re.sub(r"(?<!^)(?=[A-Z])", "_", field))


def _friendly_name(field):
    words = re.sub(r"(?<!^)(?=[A-Z])", " ", field).replace("_", " ")
    return (
        words.title()
        .replace(" Voltage V", " Voltage")
        .replace(" Temp C", " Temp")
        .replace(" Frequency Hz", " Frequency")
        .replace(" Rpm", " RPM")
    )


def _topic(*parts):
    return "/".join(str(p).strip("/") for p in parts if str(p).strip("/"))


def _timestamp_payload(value):
    ts = datetime(1, 1, 1) + timedelta(microseconds=int(value) / 10)
    return ts.astimezone().isoformat()


def _field_payload(field, value):
    if field == "timestamp":
        try:
            return _timestamp_payload(value)
        except (OverflowError, TypeError, ValueError):
            return str(value)
    return str(value)


class MqttPublisher:
    def __init__(self, cfg, client_factory=None):
        self.cfg = cfg
        self.base_topic = cfg.get("base_topic", "rdc_proxy")
        self.discovery_prefix = cfg.get("discovery_prefix", "homeassistant")
        self.configured_device_id = _slug(cfg.get("device_id", ""))
        self.device_name = cfg.get("device_name", "Generator")
        self.retain = bool(cfg.get("retain", True))
        self.qos = int(cfg.get("qos", 0))
        self.min_publish_interval_s = float(cfg.get("min_publish_interval_s", 0))
        self.running_publish_interval_s = float(cfg.get("running_publish_interval_s", 0))
        self.client = self._make_client(client_factory)
        self._discovered = set()
        self._pending_discovery = set()
        self._serial_number = None
        self._model_code = None
        self._availability_online = False
        self.state = None
        self._last_mode = None
        self._last_published_payload = {}
        self._last_published_value = {}
        self._last_published_ts = {}
        self._last_derived = {}
        self._stop_watchdog = threading.Event()
        self._watchdog_thread = None

    def _make_client(self, client_factory):
        if client_factory:
            return client_factory()

        import paho.mqtt.client as mqtt

        client_id = self.cfg.get("client_id", "rdc-proxy")
        if hasattr(mqtt, "CallbackAPIVersion"):
            return mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        return mqtt.Client(client_id=client_id)

    def start(self, state):
        self.state = state
        username = self.cfg.get("username")
        password = self.cfg.get("password")
        if username:
            self.client.username_pw_set(username, password or None)
        self.client.on_connect = self._on_connect
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)
        self.client.will_set(
            _topic(self.base_topic, "status"),
            "offline",
            qos=self.qos,
            retain=True,
        )
        self.client.connect_async(
            self.cfg["host"],
            int(self.cfg.get("port", 1883)),
            keepalive=60,
        )
        self.client.loop_start()
        state.add_update_listener(self.publish_update)
        print(
            f"[mqtt] publishing to {self.cfg['host']}:{int(self.cfg.get('port', 1883))}",
            flush=True,
        )
        self._start_watchdog()

    def _start_watchdog(self):
        if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
            self._stop_watchdog.clear()
            self._watchdog_thread = threading.Thread(target=self._watchdog_loop, daemon=True)
            self._watchdog_thread.start()

    def _watchdog_loop(self):
        while not self._stop_watchdog.wait(5):
            try:
                if self._device_id() is not None:
                    self._publish_derived_states()
            except Exception as e:
                print(f"[mqtt] watchdog error: {e}", flush=True)

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties=None):
        if reason_code == 0 or str(reason_code) == "Success":
            self._last_published_payload.clear()
            self._last_published_value.clear()
            self._last_published_ts.clear()
            self._last_derived.clear()
            self.publish_availability(True)
            if self._device_id() is not None:
                self._publish_all_discoveries()
                self._publish_derived_states(force=True)

    def publish_availability(self, online):
        payload = "online" if online else "offline"
        self.client.publish(
            _topic(self.base_topic, "status"),
            payload,
            qos=self.qos,
            retain=True,
        )
        self._availability_online = online

    def _publish_field_interval(self):
        if self.state and hasattr(self.state, "get_display_mode"):
            if self.state.get_display_mode() in ("running", "exercise"):
                return self.running_publish_interval_s
        return self.min_publish_interval_s

    def publish_update(self, field, value, timestamp):
        if not self._availability_online:
            self.publish_availability(True)
        had_device_id = self._device_id() is not None
        device_metadata_changed = False
        if field == "serialNumber" and value:
            serial_number = str(value)
            device_metadata_changed = serial_number != self._serial_number
            self._serial_number = serial_number
        if field == "modelCode" and value:
            model_code = str(value)
            device_metadata_changed = model_code != self._model_code
            self._model_code = model_code

        if self._device_id() is not None:
            if not had_device_id:
                self._publish_all_discoveries()
                self._publish_pending_discovery()
            elif device_metadata_changed:
                self._republish_discovery()

        if field not in DEVICE_FIELDS:
            self._publish_discovery(field)

        payload = _field_payload(field, value)
        if self._last_published_payload.get(field) == payload:
            self._publish_derived_states()
            return

        now = timestamp if isinstance(timestamp, (int, float)) else time.time()
        interval = self._publish_field_interval()
        last_ts = self._last_published_ts.get(field)
        if interval > 0 and last_ts is not None and (now - last_ts) < interval:
            delta = SIGNIFICANT_DELTAS.get(field)
            prev_val = self._last_published_value.get(field)
            if delta is None:
                self._publish_derived_states()
                return
            try:
                if abs(float(value) - float(prev_val)) < delta:
                    self._publish_derived_states()
                    return
            except (TypeError, ValueError):
                self._publish_derived_states()
                return

        self.client.publish(
            _topic(self.base_topic, field),
            payload,
            qos=self.qos,
            retain=self.retain,
        )
        self._last_published_payload[field] = payload
        self._last_published_value[field] = value
        self._last_published_ts[field] = now

        self._publish_derived_states()

    def _device_id(self):
        if self.configured_device_id:
            return self.configured_device_id
        if self._serial_number:
            return _slug(self._serial_number)
        return None

    def _device_identifier(self):
        if self._serial_number:
            return f"kohler_generator_{_slug(self._serial_number)}"
        return f"rdc_proxy_{self._device_id()}"

    def _publish_pending_discovery(self):
        pending = sorted(self._pending_discovery)
        self._pending_discovery.clear()
        for field in pending:
            self._publish_discovery(field)

    def _republish_discovery(self):
        for field in sorted(self._discovered):
            self._publish_discovery(field, force=True)

    def _publish_all_discoveries(self):
        for field in UPFRONT_FIELDS:
            self._publish_discovery(field)
        for custom_field in CUSTOM_ENTITIES:
            self._publish_custom_discovery(custom_field)

    def _publish_discovery(self, field, force=False):
        if field in CUSTOM_ENTITIES:
            self._publish_custom_discovery(field, force=force)
            return

        device_id = self._device_id()
        if device_id is None:
            self._pending_discovery.add(field)
            return
        if field in self._discovered and not force:
            return
        self._discovered.add(field)

        object_id = f"generator_{device_id}_{_field_slug(field)}"
        payload = {
            "name": _friendly_name(field),
            "unique_id": object_id,
            "state_topic": _topic(self.base_topic, field),
            "availability_topic": _topic(self.base_topic, "status"),
            "device": {
                "identifiers": [self._device_identifier()],
                "name": self.device_name,
                "manufacturer": "Kohler",
            },
        }
        if self._serial_number:
            payload["device"]["serial_number"] = self._serial_number
        if self._model_code:
            payload["device"]["model"] = self._model_code
        unit = FIELD_UNITS.get(field)
        if unit:
            payload["unit_of_measurement"] = HA_UNITS.get(unit, unit)
        payload.update(FIELD_META.get(field, {}))

        self.client.publish(
            _topic(self.discovery_prefix, "sensor", device_id, field, "config"),
            json.dumps(payload, sort_keys=True),
            qos=self.qos,
            retain=True,
        )

    def _publish_custom_discovery(self, key, force=False):
        device_id = self._device_id()
        if device_id is None:
            self._pending_discovery.add(key)
            return
        if key in self._discovered and not force:
            return
        self._discovered.add(key)

        info = CUSTOM_ENTITIES.get(key, {})
        component = info.get("component", "sensor")
        object_id = f"generator_{device_id}_{_field_slug(key)}"
        payload = {
            "name": info.get("name", _friendly_name(key)),
            "unique_id": object_id,
            "state_topic": _topic(self.base_topic, key),
            "availability_topic": _topic(self.base_topic, "status"),
            "device": {
                "identifiers": [self._device_identifier()],
                "name": self.device_name,
                "manufacturer": "Kohler",
            },
        }
        if self._serial_number:
            payload["device"]["serial_number"] = self._serial_number
        if self._model_code:
            payload["device"]["model"] = self._model_code
        for k in ("device_class", "icon", "entity_category", "payload_on", "payload_off", "unit_of_measurement"):
            if k in info:
                payload[k] = info[k]

        self.client.publish(
            _topic(self.discovery_prefix, component, device_id, key, "config"),
            json.dumps(payload, sort_keys=True),
            qos=self.qos,
            retain=True,
        )

    def _publish_derived(self, key, value_str, force=False):
        if not force and self._last_derived.get(key) == value_str:
            return
        self.client.publish(_topic(self.base_topic, key), value_str, qos=self.qos, retain=self.retain)
        self._last_derived[key] = value_str

    def _publish_zero(self, field, value_str, force=False):
        if not force and self._last_published_payload.get(field) == value_str:
            return
        self.client.publish(_topic(self.base_topic, field), value_str, qos=self.qos, retain=self.retain)
        self._last_published_payload[field] = value_str
        self._last_published_value[field] = float(value_str)

    def _publish_derived_states(self, force=False):
        if not self.state:
            return

        now = time.time()
        if hasattr(self.state, "get_display_mode"):
            mode = self.state.get_display_mode()
        else:
            mode = "standby"

        running = "ON" if mode in ("exercise", "running") else "OFF"
        if hasattr(self.state, "has_utility_power"):
            utility_power = "ON" if self.state.has_utility_power() else "OFF"
        else:
            util_v = self.state.values.get("utilityVoltageV", 0) or 0
            on_v = CFG.get("utility_power_on_v", 200.0)
            off_v = CFG.get("utility_power_off_v", 160.0)
            utility_power = "ON" if util_v >= (on_v + off_v) / 2.0 else "OFF"
        proxy_mode = getattr(self.state, "proxy_mode", "unknown")

        mode_changed = mode != self._last_mode
        self._last_mode = mode

        # If entering standby or first initialization, set engine parameters to 0
        if mode == "standby" and (mode_changed or force):
            rpm_ts = self.state.value_timestamps.get("engineSpeedRpm")
            rpm = self.state.values.get("engineSpeedRpm", 0) or 0 if (rpm_ts and now - rpm_ts <= 15) else 0
            if "engineSpeedRpm" not in self.state.values or rpm == 0:
                self._publish_zero("engineSpeedRpm", "0", force=force)
            if "generatorVoltageV" not in self.state.values or rpm == 0:
                self._publish_zero("generatorVoltageV", "0.0", force=force)
            if "engineFrequencyHz" not in self.state.values or rpm == 0:
                self._publish_zero("engineFrequencyHz", "0.0", force=force)
            self._publish_zero("generatorLoadW", "0.0", force=force)
            self._publish_zero("generatorLoadPercent", "0", force=force)
            self._publish_zero("generatorCurrentA", "0.0", force=force)

        self._publish_derived("mode", mode, force=force)
        self._publish_derived("running", running, force=force)
        self._publish_derived("utility_power", utility_power, force=force)
        self._publish_derived("proxy_mode", proxy_mode, force=force)

        if hasattr(self.state, "oil_check_warn"):
            oil_warn = "ON" if getattr(self.state, "oil_check_warn", False) else "OFF"
            self._publish_derived("oil_check_warn", oil_warn, force=force)
        if hasattr(self.state, "oil_runtime_since_check"):
            self._publish_derived(
                "oil_runtime_since_check",
                str(getattr(self.state, "oil_runtime_since_check", 0)),
                force=force,
            )


def start_mqtt_publisher(cfg, state):
    mqtt_cfg = cfg.get("mqtt", {})
    if not mqtt_cfg.get("enabled"):
        return None
    publisher = MqttPublisher(mqtt_cfg)
    publisher.start(state)
    return publisher
