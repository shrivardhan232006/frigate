"""Small client for the Node-RED admin API (v1 flow endpoints)."""

import json
import logging
from typing import Any

import requests

from frigate.config.node_red import NodeRedConfig

logger = logging.getLogger(__name__)

# Marker that starts the `info` text of every tab Frigate deploys, so Frigate
# lists and deletes only its own flows and never touches the user's others.
MANAGED_MARKER = "frigate-automation:"


class NodeRedError(Exception):
    """Raised when Node-RED rejects a request or cannot be reached."""


def build_info(meta: dict[str, Any]) -> str:
    """Build the tab `info` text that marks a flow as managed by Frigate."""
    return MANAGED_MARKER + json.dumps(meta, sort_keys=True)


def parse_info(info: str | None) -> dict[str, Any] | None:
    """Return the metadata of a managed tab, or None for other tabs."""
    if not info or not info.startswith(MANAGED_MARKER):
        return None
    try:
        meta = json.loads(info[len(MANAGED_MARKER) :].splitlines()[0])
    except (json.JSONDecodeError, IndexError):
        return None
    return meta if isinstance(meta, dict) else None


class NodeRedClient:
    """Calls the Node-RED admin API to add, list, and delete flows."""

    def __init__(self, config: NodeRedConfig) -> None:
        self.base_url = config.url.rstrip("/")
        self.http_node_root = config.http_node_root.strip("/")
        self.timeout = config.timeout
        self.headers = {"Node-RED-API-Version": "v1"}
        if config.token:
            self.headers["Authorization"] = f"Bearer {config.token}"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        try:
            response = requests.request(
                method,
                f"{self.base_url}{path}",
                headers=self.headers,
                timeout=self.timeout,
                **kwargs,
            )
        except requests.RequestException as err:
            raise NodeRedError(f"Node-RED is not reachable: {err}") from err

        if response.status_code >= 400:
            raise NodeRedError(
                f"Node-RED returned HTTP {response.status_code} for {method} {path}"
            )
        return response

    def list_managed_flows(self) -> list[dict[str, Any]]:
        """Return the tabs that Frigate deployed, with their metadata."""
        nodes = self._request("GET", "/flows").json()
        flows = []
        for node in nodes:
            if node.get("type") != "tab":
                continue
            meta = parse_info(node.get("info"))
            if meta is None:
                continue
            flows.append(
                {
                    "id": node["id"],
                    "label": node.get("label", ""),
                    "disabled": bool(node.get("disabled", False)),
                    **meta,
                }
            )
        return flows

    def add_flow(self, flow: dict[str, Any]) -> str:
        """Add a flow as a new tab and return its id; other tabs are untouched."""
        return self._request("POST", "/flow", json=flow).json()["id"]

    def delete_flow(self, flow_id: str) -> None:
        """Delete a tab and all of its nodes."""
        self._request("DELETE", f"/flow/{flow_id}")

    def call_http_endpoint(self, path: str, payload: dict[str, Any]) -> Any:
        """POST to an http-in node of a deployed flow and return its reply."""
        root = f"/{self.http_node_root}" if self.http_node_root else ""
        try:
            response = requests.post(
                f"{self.base_url}{root}/{path.lstrip('/')}",
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as err:
            raise NodeRedError(f"Node-RED is not reachable: {err}") from err

        if response.status_code >= 400:
            raise NodeRedError(f"Automation returned HTTP {response.status_code}")

        try:
            return response.json()
        except ValueError:
            return response.text
