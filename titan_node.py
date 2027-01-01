#!/usr/bin/env python3
"""Opt-in resource reporter for a TITAN node; it does not launch games."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import titan_core


def build_report(node_id: str) -> dict:
    resources = titan_core.host_resources()
    return {
        "node_id": node_id,
        "hostname": socket.gethostname(),
        "cpu_cores": resources["cpu_cores"] or 0,
        "cpu_load_1m": resources["cpu_load_1m"],
        "ram_total_mb": resources["ram_total_mb"] or 0,
        "ram_available_mb": resources["ram_available_mb"] or 0,
        "gpus": titan_core.detect_gpus(),
    }


def is_loopback_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme != "http":
        return False
    try:
        return parsed.hostname == "localhost" or ipaddress.ip_address(
            parsed.hostname or ""
        ).is_loopback
    except ValueError:
        return False


def send_heartbeat(core_url: str, node_id: str, token: str) -> dict:
    parsed = urlparse(core_url)
    if parsed.scheme != "https" and not is_loopback_url(core_url):
        raise ValueError("Remote TITAN Core URLs must use HTTPS.")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("TITAN_CORE_URL must be an absolute HTTP(S) URL.")
    url = core_url.rstrip("/") + "/api/nodes/heartbeat"
    payload = json.dumps(build_report(node_id)).encode("utf-8")
    request = Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read())
    except HTTPError as error:
        raise RuntimeError(f"Node heartbeat rejected with HTTP {error.code}.") from error
    except URLError as error:
        raise RuntimeError(f"Could not reach TITAN Core: {error.reason}") from error
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Opt-in reporting of this machine's detected resources to TITAN Core"
    )
    parser.add_argument("--core-url", default=os.environ.get("TITAN_CORE_URL"))
    parser.add_argument("--node-id", default=os.environ.get("TITAN_NODE_ID"))
    parser.add_argument("--interval", type=int, default=20)
    args = parser.parse_args()
    token = os.environ.get("TITAN_NODE_TOKEN", "")
    if not args.core_url:
        parser.error("Set --core-url or TITAN_CORE_URL to explicitly select a Core.")
    if not args.node_id or not titan_core.ID_PATTERN.fullmatch(args.node_id):
        parser.error("Set a TITAN_NODE_ID containing only letters, digits, _ or -.")
    if len(token) < 32:
        parser.error("TITAN_NODE_TOKEN must contain at least 32 characters.")
    if args.interval < 5:
        parser.error("--interval must be at least 5 seconds.")
    print(f"Reporting detected resources for node {args.node_id}; no games are launched.")
    while True:
        result = send_heartbeat(args.core_url, args.node_id, token)
        print(f"Heartbeat accepted: {result['last_seen']}")
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
