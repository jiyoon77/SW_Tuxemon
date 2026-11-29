# SPDX-License-Identifier: GPL-3.0
"""Stdio test server that holds one response until another request arrives."""

import json
import sys
from typing import Any


def send(message: dict[str, Any]) -> None:
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def serve(hold_method: str) -> None:
    held_response = None
    initialized = False
    for line in sys.stdin:
        request = json.loads(line)
        method = request["method"]
        if method == "notifications/initialized":
            initialized = True
        if "id" not in request:
            continue

        response = {"id": request["id"]}
        if method == "initialize":
            response["result"] = {
                "protocolVersion": request["params"]["protocolVersion"],
                "capabilities": {"tools": {}, "logging": {}},
                "serverInfo": {"name": "Cancellation test", "version": "1"},
            }
        elif method == "tools/list":
            response["result"] = {
                "tools": [
                    {
                        "name": "get_battle_log",
                        "inputSchema": {"type": "object"},
                    }
                ]
            }
        elif method == "tools/call":
            assert initialized
            params = request["params"]
            assert params["name"] == "get_battle_log"
            snapshot = params["_meta"]["tuxemon.org/battle-snapshot"]
            response["result"] = {
                "content": [],
                "structuredContent": {"turn": snapshot["turn"], "events": []},
            }
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}

        if method == hold_method:
            hold_method = ""
            held_response = response
            send(
                {
                    "method": "notifications/message",
                    "params": {"level": "info", "data": method},
                }
            )
            continue

        if held_response is not None and method == "tools/call":
            # A's reply goes over the same stdio stream ahead of B's reply.
            send(held_response)
            held_response = None
        send(response)


if __name__ == "__main__":
    serve(sys.argv[1])
