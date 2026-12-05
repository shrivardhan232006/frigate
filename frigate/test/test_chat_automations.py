"""Tests for the chat "automations" tool group (Node-RED flows)."""

import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from frigate.automations import tools
from frigate.automations.node_red import build_info, parse_info
from frigate.automations.templates import (
    AutomationError,
    build_flow,
    in_window,
    parse_spec,
    review_matches,
    validate_flow,
)
from frigate.config.node_red import NodeRedConfig
from frigate.genai.prompts import get_tool_definitions, get_write_tool_names


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _config(enabled: bool = True, broker_id: str | None = None):
    camera = SimpleNamespace(zones={"porch": None, "driveway": None})
    return SimpleNamespace(
        cameras={"front": camera, "back": SimpleNamespace(zones={})},
        mqtt=SimpleNamespace(
            host="mqtt.local",
            port=1883,
            user=None,
            password=None,
            topic_prefix="frigate",
        ),
        node_red=NodeRedConfig(enabled=enabled, mqtt_broker_id=broker_id),
    )


ALERT_ARGS = {
    "template": "object_alert",
    "name": "Front door at night",
    "cameras": ["front"],
    "labels": ["person"],
    "zones": ["porch"],
    "start_time": "22:00",
    "end_time": "06:00",
    "action": {"type": "mqtt", "topic": "home/alerts", "message": "Person at door"},
}

TOOL_ARGS = {
    "template": "http_tool",
    "name": "Porch light on",
    "description": "Turns the porch light on",
    "action": {"type": "webhook", "url": "http://ha.local/api/webhook/porch"},
}


class TestAutomationTemplates(unittest.TestCase):
    def test_time_window_crosses_midnight(self):
        self.assertTrue(in_window(23 * 60, "22:00", "06:00"))
        self.assertTrue(in_window(5 * 60, "22:00", "06:00"))
        self.assertFalse(in_window(12 * 60, "22:00", "06:00"))
        self.assertTrue(in_window(12 * 60, "09:00", "17:00"))

    def test_rejects_unknown_camera_zone_and_bad_action(self):
        config = _config()
        cases = [
            {**ALERT_ARGS, "cameras": ["garage"]},
            {**ALERT_ARGS, "zones": ["pool"]},
            {**ALERT_ARGS, "start_time": "25:00"},
            {**ALERT_ARGS, "end_time": None},
            {**ALERT_ARGS, "action": {"type": "mqtt", "topic": "home/#"}},
            {**ALERT_ARGS, "action": {"type": "webhook", "url": "file:///etc"}},
            {**ALERT_ARGS, "action": {"type": "exec", "command": "rm"}},
            {**ALERT_ARGS, "template": "function"},
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(AutomationError):
                parse_spec(args, config)

    def test_object_alert_flow_is_valid_and_filters(self):
        config = _config()
        spec = parse_spec(ALERT_ARGS, config)
        flow = build_flow(spec, config, utc_offset="+0530")
        self.assertEqual(validate_flow(flow), [])
        types = [n["type"] for n in flow["nodes"]]
        self.assertEqual(types, ["mqtt in", "switch", "change", "mqtt out"])
        self.assertEqual(flow["nodes"][0]["topic"], "frigate/reviews")
        expr = flow["nodes"][1]["property"]
        self.assertIn('payload.after.camera in ["front"]', expr)
        self.assertIn("'+0530'", expr)
        self.assertIn(">= 1320 or", expr)
        self.assertEqual(parse_info(flow["info"])["slug"], "front-door-at-night")
        self.assertEqual(flow["configs"][0]["type"], "mqtt-broker")

    def test_existing_broker_is_reused(self):
        config = _config(broker_id="abc123")
        flow = build_flow(parse_spec(ALERT_ARGS, config), config)
        self.assertEqual(flow["configs"], [])
        self.assertEqual(flow["nodes"][0]["broker"], "abc123")

    def test_http_tool_flow_replies(self):
        config = _config()
        flow = build_flow(parse_spec(TOOL_ARGS, config), config)
        self.assertEqual(validate_flow(flow), [])
        self.assertEqual(flow["nodes"][0]["url"], "/frigate-automations/porch-light-on")
        self.assertEqual(flow["nodes"][-1]["type"], "http response")
        self.assertEqual(flow["configs"], [])

    def test_validate_rejects_function_nodes_and_bad_wires(self):
        flow = {
            "nodes": [
                {"id": "a", "type": "function", "func": "x", "wires": [["b"]]},
            ]
        }
        problems = validate_flow(flow)
        self.assertIn("node type not allowed: function", problems)
        self.assertIn("a wires to missing node b", problems)

    def test_review_matches_mirrors_filter(self):
        spec = parse_spec(ALERT_ARGS, _config())
        data = {"objects": ["person"], "zones": ["porch"]}
        night = datetime(2026, 12, 5, 23, 15)
        noon = datetime(2026, 12, 5, 12, 0)
        self.assertTrue(review_matches(spec, "front", "alert", data, night))
        self.assertFalse(review_matches(spec, "front", "alert", data, noon))
        self.assertFalse(review_matches(spec, "back", "alert", data, night))
        self.assertFalse(
            review_matches(spec, "front", "alert", {"objects": ["car"]}, night)
        )

    def test_info_marker_round_trip(self):
        self.assertEqual(
            parse_info(build_info({"slug": "x"}) + "\nnotes"), {"slug": "x"}
        )
        self.assertIsNone(parse_info("a flow the user made"))


class TestAutomationTools(unittest.TestCase):
    def setUp(self):
        tools._drafts.clear()

    def test_tools_only_listed_when_enabled(self):
        names = {t["function"]["name"] for t in get_tool_definitions()}
        self.assertNotIn("draft_automation", names)
        defs = get_tool_definitions(node_red_enabled=True)
        self.assertEqual(
            get_write_tool_names(defs) & tools.AUTOMATION_TOOL_NAMES,
            {"deploy_automation", "run_automation", "delete_automation"},
        )

    @patch.object(tools, "_dry_run", return_value=3)
    def test_identical_draft_is_cached(self, dry_run):
        config = _config()
        first = tools.draft_automation(config, ALERT_ARGS)
        second = tools.draft_automation(config, dict(ALERT_ARGS))
        self.assertEqual(first, second)
        self.assertEqual(first["would_have_fired_last_24h"], 3)
        self.assertTrue(first["valid"])
        dry_run.assert_called_once()

    def test_write_tools_need_admin(self):
        result = _run(
            tools.execute_automation_tool(
                "deploy_automation", {"draft_id": "x"}, _config(), ["viewer"]
            )
        )
        self.assertIn("Admin", result["error"])

    def test_disabled_config_refuses(self):
        result = _run(
            tools.execute_automation_tool("list_automations", {}, _config(False), [])
        )
        self.assertIn("not enabled", result["error"])

    @patch.object(tools, "NodeRedClient")
    def test_deploy_draft(self, client_cls):
        client = MagicMock()
        client.list_managed_flows.return_value = []
        client.add_flow.return_value = "flow1"
        client_cls.return_value = client
        config = _config()
        draft = tools.draft_automation(config, TOOL_ARGS)
        result = _run(
            tools.execute_automation_tool(
                "deploy_automation", {"draft_id": draft["draft_id"]}, config, ["admin"]
            )
        )
        self.assertEqual(
            result, {"success": True, "flow_id": "flow1", "slug": "porch-light-on"}
        )
        client.add_flow.assert_called_once()

    @patch.object(tools, "NodeRedClient")
    def test_deploy_refuses_duplicate_slug(self, client_cls):
        client = MagicMock()
        client.list_managed_flows.return_value = [{"slug": "porch-light-on"}]
        client_cls.return_value = client
        config = _config()
        draft = tools.draft_automation(config, TOOL_ARGS)
        result = _run(
            tools.execute_automation_tool(
                "deploy_automation", {"draft_id": draft["draft_id"]}, config, ["admin"]
            )
        )
        self.assertIn("already deployed", result["error"])
        client.add_flow.assert_not_called()

    @patch.object(tools, "NodeRedClient")
    def test_delete_only_managed_flows(self, client_cls):
        client = MagicMock()
        client.list_managed_flows.return_value = [{"id": "mine"}]
        client_cls.return_value = client
        result = _run(
            tools.execute_automation_tool(
                "delete_automation", {"flow_id": "users-own"}, _config(), ["admin"]
            )
        )
        self.assertIn("error", result)
        client.delete_flow.assert_not_called()

    @patch.object(tools, "NodeRedClient")
    def test_run_http_tool(self, client_cls):
        client = MagicMock()
        client.list_managed_flows.return_value = [
            {
                "id": "f",
                "slug": "porch-light-on",
                "template": "http_tool",
                "disabled": False,
            }
        ]
        client.call_http_endpoint.return_value = {"ok": True}
        client_cls.return_value = client
        result = _run(
            tools.execute_automation_tool(
                "run_automation", {"slug": "porch-light-on"}, _config(), ["admin"]
            )
        )
        self.assertEqual(result["reply"], {"ok": True})
        client.call_http_endpoint.assert_called_once_with(
            "frigate-automations/porch-light-on", {}
        )


if __name__ == "__main__":
    unittest.main()
