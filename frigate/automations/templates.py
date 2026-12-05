"""Vetted Node-RED flow templates that chat fills in, plus their validation.

The model never writes Node-RED JSON. It picks a template and gives its
parameters; this module checks them and builds the flow, so every deployed
flow uses only the node types in ALLOWED_NODE_TYPES (no function or exec
nodes that could run arbitrary code).
"""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from frigate.config import FrigateConfig

from .node_red import build_info

TEMPLATES = ("object_alert", "http_tool")
ACTION_TYPES = ("mqtt", "webhook")
SEVERITIES = ("alert", "detection")

# Prefix for the http-in endpoints of flows exposed as chat tools.
HTTP_TOOL_PREFIX = "frigate-automations"

ALLOWED_NODE_TYPES = frozenset(
    {
        "mqtt in",
        "mqtt out",
        "mqtt-broker",
        "switch",
        "change",
        "http in",
        "http response",
        "http request",
    }
)

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class AutomationError(ValueError):
    """Raised when automation parameters are invalid."""


@dataclass
class AutomationSpec:
    """Checked parameters of one automation."""

    template: str
    name: str
    action: dict[str, str]
    description: str = ""
    cameras: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    zones: list[str] = field(default_factory=list)
    severity: str | None = None
    start_time: str | None = None
    end_time: str | None = None

    @property
    def slug(self) -> str:
        return slugify(self.name)

    def canonical(self) -> dict[str, Any]:
        return {
            "template": self.template,
            "name": self.name,
            "description": self.description,
            "cameras": sorted(self.cameras),
            "labels": sorted(self.labels),
            "zones": sorted(self.zones),
            "severity": self.severity,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "action": dict(sorted(self.action.items())),
        }

    def draft_id(self) -> str:
        """Stable id: the same request always gives the same draft."""
        raw = json.dumps(self.canonical(), sort_keys=True).encode()
        return hashlib.sha256(raw).hexdigest()[:12]


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40]
    if not slug:
        raise AutomationError("name must contain letters or digits")
    return slug


def _str_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise AutomationError(f"{field_name} must be a list of strings")
    return [v.strip() for v in value if v.strip()]


def _check_action(action: Any) -> dict[str, str]:
    if not isinstance(action, dict):
        raise AutomationError("action is required")
    action_type = action.get("type")
    message = str(action.get("message") or "")[:500]
    if action_type == "mqtt":
        topic = str(action.get("topic") or "").strip()
        if not topic or "#" in topic or "+" in topic:
            raise AutomationError("mqtt action needs a topic without wildcards")
        return {"type": "mqtt", "topic": topic, "message": message}
    if action_type == "webhook":
        url = str(action.get("url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise AutomationError("webhook action needs an http(s) url")
        return {"type": "webhook", "url": url, "message": message}
    raise AutomationError(f"action.type must be one of: {', '.join(ACTION_TYPES)}")


def parse_spec(arguments: dict[str, Any], config: FrigateConfig) -> AutomationSpec:
    """Check the model's arguments against the template and the Frigate config."""
    template = arguments.get("template")
    if template not in TEMPLATES:
        raise AutomationError(f"template must be one of: {', '.join(TEMPLATES)}")

    name = str(arguments.get("name") or "").strip()[:80]
    slugify(name)
    spec = AutomationSpec(
        template=template,
        name=name,
        description=str(arguments.get("description") or "").strip()[:300],
        action=_check_action(arguments.get("action")),
    )

    if template == "http_tool":
        return spec

    spec.cameras = _str_list(arguments.get("cameras"), "cameras")
    if not spec.cameras:
        raise AutomationError("object_alert needs at least one camera")
    unknown = [c for c in spec.cameras if c not in config.cameras]
    if unknown:
        raise AutomationError(f"unknown cameras: {', '.join(unknown)}")

    spec.labels = _str_list(arguments.get("labels"), "labels")
    spec.zones = _str_list(arguments.get("zones"), "zones")
    known_zones = {z for c in spec.cameras for z in config.cameras[c].zones}
    unknown = [z for z in spec.zones if z not in known_zones]
    if unknown:
        raise AutomationError(f"unknown zones: {', '.join(unknown)}")

    severity = arguments.get("severity")
    if severity is not None and severity not in SEVERITIES:
        raise AutomationError(f"severity must be one of: {', '.join(SEVERITIES)}")
    spec.severity = severity

    start, end = arguments.get("start_time"), arguments.get("end_time")
    if (start is None) != (end is None):
        raise AutomationError("give both start_time and end_time, or neither")
    for value in (start, end):
        if value is not None and not _TIME_RE.match(str(value)):
            raise AutomationError("times must be HH:MM in 24 hour format")
    spec.start_time, spec.end_time = start, end
    return spec


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def in_window(minute_of_day: int, start: str, end: str) -> bool:
    """True when the minute is inside the window; windows may cross midnight."""
    lo, hi = _minutes(start), _minutes(end)
    if lo <= hi:
        return lo <= minute_of_day < hi
    return minute_of_day >= lo or minute_of_day < hi


def review_matches(
    spec: AutomationSpec, camera: str, severity: str, data: dict, start: datetime
) -> bool:
    """Python twin of the flow's filter, used for the dry run."""
    if camera not in spec.cameras:
        return False
    if spec.severity and severity != spec.severity:
        return False
    if spec.labels and not set(spec.labels) & set(data.get("objects") or []):
        return False
    if spec.zones and not set(spec.zones) & set(data.get("zones") or []):
        return False
    if spec.start_time and spec.end_time:
        minute = start.hour * 60 + start.minute
        if not in_window(minute, spec.start_time, spec.end_time):
            return False
    return True


def _jsonata_str(value: str) -> str:
    # A JSON string literal is also a valid JSONata string literal.
    return json.dumps(value)


def _jsonata_list(values: list[str]) -> str:
    return "[" + ", ".join(_jsonata_str(v) for v in values) + "]"


def _filter_expression(spec: AutomationSpec, utc_offset: str) -> str:
    """JSONata expression that is true for reviews the automation acts on."""
    conds = [
        'payload.type = "new"',
        f"payload.after.camera in {_jsonata_list(spec.cameras)}",
    ]
    if spec.severity:
        conds.append(f"payload.after.severity = {_jsonata_str(spec.severity)}")
    if spec.labels:
        conds.append(
            f"$count(payload.after.data.objects[$ in {_jsonata_list(spec.labels)}]) > 0"
        )
    if spec.zones:
        conds.append(
            f"$count(payload.after.data.zones[$ in {_jsonata_list(spec.zones)}]) > 0"
        )
    if spec.start_time and spec.end_time:
        lo, hi = _minutes(spec.start_time), _minutes(spec.end_time)
        ms = "payload.after.start_time * 1000"
        minute = (
            f"($number($fromMillis({ms}, '[H01]', '{utc_offset}')) * 60 + "
            f"$number($fromMillis({ms}, '[m01]', '{utc_offset}')))"
        )
        if lo <= hi:
            conds.append(f"({minute} >= {lo} and {minute} < {hi})")
        else:
            conds.append(f"({minute} >= {lo} or {minute} < {hi})")
    return " and ".join(conds)


def _new_id() -> str:
    return uuid.uuid4().hex[:16]


def _payload_expression(spec: AutomationSpec) -> str:
    message = _jsonata_str(spec.action.get("message") or spec.name)
    if spec.template == "http_tool":
        return f'{{"message": {message}, "input": payload}}'
    return (
        f'{{"message": {message}, "camera": payload.after.camera, '
        '"labels": payload.after.data.objects, "zones": payload.after.data.zones, '
        '"review_id": payload.after.id}'
    )


def _broker_node(config: FrigateConfig) -> dict[str, Any]:
    mqtt = config.mqtt
    node: dict[str, Any] = {
        "id": _new_id(),
        "type": "mqtt-broker",
        "name": "Frigate MQTT",
        "broker": mqtt.host,
        "port": str(mqtt.port),
        "clientid": "",
        "usetls": False,
        "protocolVersion": "4",
        "keepalive": "60",
        "cleansession": True,
    }
    if mqtt.user:
        node["credentials"] = {"user": mqtt.user, "password": mqtt.password or ""}
    return node


def build_flow(
    spec: AutomationSpec, config: FrigateConfig, utc_offset: str | None = None
) -> dict[str, Any]:
    """Build the body for POST /flow of the Node-RED admin API."""
    if utc_offset is None:
        utc_offset = datetime.now().astimezone().strftime("%z")

    nodes: list[dict[str, Any]] = []
    configs: list[dict[str, Any]] = []
    broker_id = config.node_red.mqtt_broker_id
    needs_broker = spec.template == "object_alert" or spec.action["type"] == "mqtt"
    if needs_broker and not broker_id:
        broker = _broker_node(config)
        configs.append(broker)
        broker_id = broker["id"]

    trigger_id, filter_id, payload_id, action_id = (_new_id() for _ in range(4))

    if spec.template == "object_alert":
        nodes.append(
            {
                "id": trigger_id,
                "type": "mqtt in",
                "name": "Frigate reviews",
                "topic": f"{config.mqtt.topic_prefix}/reviews",
                "qos": "0",
                "datatype": "json",
                "broker": broker_id,
                "wires": [[filter_id]],
            }
        )
        nodes.append(
            {
                "id": filter_id,
                "type": "switch",
                "name": "Match conditions",
                "property": _filter_expression(spec, utc_offset),
                "propertyType": "jsonata",
                "rules": [{"t": "true"}],
                "checkall": "true",
                "outputs": 1,
                "wires": [[payload_id]],
            }
        )
    else:
        nodes.append(
            {
                "id": trigger_id,
                "type": "http in",
                "name": "Called from Frigate chat",
                "url": f"/{HTTP_TOOL_PREFIX}/{spec.slug}",
                "method": "post",
                "wires": [[payload_id]],
            }
        )

    nodes.append(
        {
            "id": payload_id,
            "type": "change",
            "name": "Build message",
            "rules": [
                {
                    "t": "set",
                    "p": "payload",
                    "pt": "msg",
                    "to": _payload_expression(spec),
                    "tot": "jsonata",
                }
            ],
            "wires": [[action_id]],
        }
    )

    reply_id = _new_id()
    action_wires = [[reply_id]] if spec.template == "http_tool" else [[]]
    if spec.action["type"] == "mqtt":
        nodes.append(
            {
                "id": action_id,
                "type": "mqtt out",
                "name": "Publish",
                "topic": spec.action["topic"],
                "qos": "0",
                "retain": "false",
                "broker": broker_id,
                "wires": [],
            }
        )
        if spec.template == "http_tool":
            # mqtt out has no output, so the reply is wired from the change node.
            nodes[-2]["wires"] = [[action_id, reply_id]]
    else:
        nodes.append(
            {
                "id": action_id,
                "type": "http request",
                "name": "Webhook",
                "method": "POST",
                "ret": "txt",
                "paytoqs": "ignore",
                "url": spec.action["url"],
                "wires": action_wires,
            }
        )

    if spec.template == "http_tool":
        nodes.append(
            {"id": reply_id, "type": "http response", "name": "Reply", "wires": []}
        )

    meta = {"template": spec.template, "slug": spec.slug, "draft_id": spec.draft_id()}
    if spec.template == "http_tool":
        meta["description"] = spec.description
    info = build_info(meta) + "\n\n" + json.dumps(spec.canonical(), indent=2)
    return {
        "label": f"Frigate: {spec.name}",
        "info": info,
        "nodes": nodes,
        "configs": configs,
    }


def validate_flow(flow: dict[str, Any]) -> list[str]:
    """Return problems with a flow body; an empty list means it is safe."""
    problems: list[str] = []
    all_nodes = list(flow.get("nodes") or []) + list(flow.get("configs") or [])
    ids = {node.get("id") for node in all_nodes}
    if len(ids) != len(all_nodes):
        problems.append("node ids are not unique")
    for node in all_nodes:
        node_type = node.get("type")
        if node_type not in ALLOWED_NODE_TYPES:
            problems.append(f"node type not allowed: {node_type}")
        for output in node.get("wires") or []:
            for target in output:
                if target not in ids:
                    problems.append(f"{node.get('id')} wires to missing node {target}")
    return problems
