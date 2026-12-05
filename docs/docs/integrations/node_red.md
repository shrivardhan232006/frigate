---
id: node_red
title: Node-RED automations from chat
---

Chat can create simple Node-RED flows for you. Describe what you want, for example "send a message to `home/alerts` when a person is on the porch between 22:00 and 06:00", and chat drafts a flow, checks it, and deploys it after you approve.

## Configuration

```yaml
node_red:
  enabled: true
  url: http://node-red:1880
  # Bearer token for the Node-RED admin API, if adminAuth is set
  token: "{FRIGATE_NODE_RED_TOKEN}"
  # Optional: reuse an mqtt-broker config node that already exists in Node-RED.
  # When unset, each flow gets a broker node built from the Frigate MQTT settings.
  mqtt_broker_id: 1a2b3c4d5e6f7a8b
```

## How it works

Chat never writes Node-RED JSON. It fills one of these templates:

- `object_alert`: listens to `frigate/reviews` and acts on new review items that match cameras, labels, zones, severity, and a daily time window.
- `http_tool`: an on-demand flow behind an `http in` node at `/frigate-automations/<name>`. Chat can run it later with the `run_automation` tool.

Each template can publish an MQTT message or call a webhook. Flows use only these node types: `mqtt in`, `mqtt out`, `mqtt-broker`, `switch`, `change`, `http in`, `http response`, and `http request`. Function and exec nodes are never used.

Before deploying, chat shows how many times an `object_alert` flow would have fired in the last 24 hours. Deploying, running, and deleting an automation need the admin role and your approval in chat.

Each automation is its own Node-RED tab, labeled `Frigate: <name>`. Frigate lists and deletes only the tabs it created, so your other flows are never changed.

The time window uses the UTC offset of the Frigate host when the flow is deployed. After a daylight saving time change, redeploy the flow.
