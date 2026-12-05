"""Chat tool handlers for the "automations" tool group."""

import asyncio
import logging
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any

from frigate.config import FrigateConfig
from frigate.models import ReviewSegment

from .node_red import NodeRedClient, NodeRedError
from .templates import (
    HTTP_TOOL_PREFIX,
    AutomationError,
    AutomationSpec,
    build_flow,
    parse_spec,
    review_matches,
    validate_flow,
)

logger = logging.getLogger(__name__)

AUTOMATION_TOOL_NAMES = frozenset(
    {
        "list_automations",
        "draft_automation",
        "deploy_automation",
        "run_automation",
        "delete_automation",
    }
)
_ADMIN_TOOLS = frozenset({"deploy_automation", "run_automation", "delete_automation"})
_MAX_DRAFTS = 50

# Drafts and their results by draft_id. A repeated identical draft call returns
# the stored result instead of running the dry-run query again.
_drafts: OrderedDict[str, tuple[AutomationSpec, dict[str, Any]]] = OrderedDict()


def _dry_run(spec: AutomationSpec, hours: int = 24) -> int:
    since = datetime.now() - timedelta(hours=hours)
    reviews = (
        ReviewSegment.select(
            ReviewSegment.camera,
            ReviewSegment.severity,
            ReviewSegment.data,
            ReviewSegment.start_time,
        )
        .where(
            (ReviewSegment.camera << spec.cameras)
            & (ReviewSegment.start_time > since.timestamp())
        )
        .dicts()
    )
    count = 0
    for review in reviews:
        start = review["start_time"]
        if not isinstance(start, datetime):
            start = datetime.fromtimestamp(float(start))
        if review_matches(
            spec, review["camera"], review["severity"], review["data"] or {}, start
        ):
            count += 1
    return count


def _summary(spec: AutomationSpec) -> str:
    action = spec.action
    target = action.get("topic") or action.get("url")
    does = f"sends {action['type']} to {target}"
    if spec.template == "http_tool":
        return f"On demand: {does}"
    parts = [f"When a new review on {', '.join(spec.cameras)}"]
    if spec.labels:
        parts.append(f"has {' or '.join(spec.labels)}")
    if spec.zones:
        parts.append(f"in {' or '.join(spec.zones)}")
    if spec.severity:
        parts.append(f"with severity {spec.severity}")
    if spec.start_time:
        parts.append(f"between {spec.start_time} and {spec.end_time}")
    return " ".join(parts) + f", {does}"


def draft_automation(config: FrigateConfig, arguments: dict[str, Any]) -> dict:
    try:
        spec = parse_spec(arguments, config)
    except AutomationError as err:
        return {"error": str(err)}

    draft_id = spec.draft_id()
    if draft_id in _drafts:
        _drafts.move_to_end(draft_id)
        return _drafts[draft_id][1]

    problems = validate_flow(build_flow(spec, config))
    result: dict[str, Any] = {
        "draft_id": draft_id,
        "slug": spec.slug,
        "summary": _summary(spec),
        "valid": not problems,
    }
    if problems:
        result["problems"] = problems
    if spec.template == "object_alert":
        result["would_have_fired_last_24h"] = _dry_run(spec)

    _drafts[draft_id] = (spec, result)
    while len(_drafts) > _MAX_DRAFTS:
        _drafts.popitem(last=False)
    return result


async def _deploy(
    client: NodeRedClient, config: FrigateConfig, arguments: dict[str, Any]
) -> dict[str, Any]:
    draft = _drafts.get(str(arguments.get("draft_id") or ""))
    if draft is None:
        return {"error": "Unknown draft_id; call draft_automation first."}
    spec = draft[0]
    flow = build_flow(spec, config)
    problems = validate_flow(flow)
    if problems:
        return {"error": "Draft failed validation", "problems": problems}

    existing = await asyncio.to_thread(client.list_managed_flows)
    if any(f.get("slug") == spec.slug for f in existing):
        return {"error": f"An automation named '{spec.slug}' is already deployed."}

    flow_id = await asyncio.to_thread(client.add_flow, flow)
    return {"success": True, "flow_id": flow_id, "slug": spec.slug}


async def _run(client: NodeRedClient, arguments: dict[str, Any]) -> dict[str, Any]:
    slug = str(arguments.get("slug") or "")
    flows = await asyncio.to_thread(client.list_managed_flows)
    flow = next(
        (f for f in flows if f.get("slug") == slug and f["template"] == "http_tool"),
        None,
    )
    if flow is None:
        return {"error": f"No on-demand automation named '{slug}'."}
    if flow["disabled"]:
        return {"error": f"Automation '{slug}' is disabled in Node-RED."}

    reply = await asyncio.to_thread(
        client.call_http_endpoint,
        f"{HTTP_TOOL_PREFIX}/{slug}",
        arguments.get("input") or {},
    )
    return {"success": True, "slug": slug, "reply": reply}


async def _delete(client: NodeRedClient, arguments: dict[str, Any]) -> dict[str, Any]:
    flow_id = str(arguments.get("flow_id") or "")
    flows = await asyncio.to_thread(client.list_managed_flows)
    if not any(f["id"] == flow_id for f in flows):
        # Never delete a flow that Frigate did not create.
        return {"error": f"No automation with flow id '{flow_id}'."}
    await asyncio.to_thread(client.delete_flow, flow_id)
    return {"success": True, "flow_id": flow_id}


async def execute_automation_tool(
    tool_name: str,
    arguments: dict[str, Any],
    config: FrigateConfig,
    roles: list[str],
) -> dict[str, Any] | list[dict[str, Any]]:
    """Run one tool of the automations group and return its result."""
    if not config.node_red.enabled:
        return {"error": "Node-RED automations are not enabled in the config."}
    if tool_name in _ADMIN_TOOLS and "admin" not in roles:
        return {"error": "Admin privileges required to change automations."}
    if tool_name == "draft_automation":
        return await asyncio.to_thread(draft_automation, config, arguments)

    client = NodeRedClient(config.node_red)
    try:
        if tool_name == "list_automations":
            flows = await asyncio.to_thread(client.list_managed_flows)
            return {"automations": flows}
        if tool_name == "deploy_automation":
            return await _deploy(client, config, arguments)
        if tool_name == "run_automation":
            return await _run(client, arguments)
        if tool_name == "delete_automation":
            return await _delete(client, arguments)
    except NodeRedError as err:
        logger.warning("Automation tool %s failed: %s", tool_name, err)
        return {"error": str(err)}
    return {"error": f"Unknown tool: {tool_name}"}
