"""Configuration for the Node-RED automations used by chat."""

from pydantic import Field

from frigate.util.env import EnvString

from .base import FrigateBaseModel

__all__ = ["NodeRedConfig"]


class NodeRedConfig(FrigateBaseModel):
    enabled: bool = Field(
        default=False,
        title="Enable Node-RED automations",
        description="Let chat draft, deploy, and run Node-RED flows (automations).",
    )
    url: str = Field(
        default="http://127.0.0.1:1880",
        title="Node-RED URL",
        description="Base URL of the Node-RED editor and admin API.",
    )
    http_node_root: str = Field(
        default="",
        title="HTTP node root",
        description="The httpNodeRoot setting of Node-RED, used to call flows that chat exposes as tools.",
    )
    token: EnvString | None = Field(
        default=None,
        title="Admin API token",
        description="Bearer token for the Node-RED admin API; can be provided via environment variables or secrets.",
    )
    mqtt_broker_id: str | None = Field(
        default=None,
        title="MQTT broker node ID",
        description="ID of an existing mqtt-broker config node in Node-RED. When unset, flows get a broker node built from the Frigate MQTT settings.",
    )
    timeout: int = Field(
        default=10,
        ge=1,
        le=120,
        title="Request timeout",
        description="Timeout in seconds for requests to Node-RED.",
    )
