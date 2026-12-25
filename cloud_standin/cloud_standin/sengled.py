"""Sengled Wi-Fi bulb bootstrap endpoints.

A bulb provisioned with this server as its "cloud" asks here where its MQTT
broker is.  The broker itself (TLS 1.2, anonymous, ALPN ``x-amzn-mqtt-ca``) is
separate; see DOCS.md.
"""

from __future__ import annotations

from typing import Any

ACCESS_CLOUD_REPLY = {
    "messageCode": "200",
    "info": "OK",
    "description": "正常",
    "success": True,
}


def bootstrap_reply(path: str, broker_host: str, broker_port: int) -> dict[str, Any] | None:
    """Return the JSON reply for *path*, or None when it is not a bulb request.

    Some firmware mangles the request line, so match on substrings, with
    ``bimqtt`` winning when both appear.
    """
    if "bimqtt" in path:
        # "protocal" is the firmware's spelling.
        return {"protocal": "mqtt", "host": broker_host, "port": broker_port}
    if "accessCloud" in path:
        return ACCESS_CLOUD_REPLY
    return None
