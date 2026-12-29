"""Gate tunnel startup on MCP initialization and actual tunnel readiness."""

import http.client
import json
import sys
import time

INIT = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "systemd-readiness", "version": "1"},
        },
    }
)


def initialized(body):
    data = json.loads(body)
    result = data.get("result", {})
    return (
        data.get("id") == 1
        and "error" not in data
        and result.get("serverInfo", {}).get("name") == "Open Chat Reviewer"
        and "tools" in result.get("capabilities", {})
    )


def probe(target):
    mcp = target == "mcp"
    conn = http.client.HTTPConnection("127.0.0.1", 18766 if mcp else 18767, timeout=2)
    try:
        if mcp:
            conn.request(
                "POST",
                "/mcp",
                INIT,
                {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            )
        else:
            conn.request("GET", "/readyz")
        response = conn.getresponse()
        if response.status != 200:
            return False
        body = response.read(65536)
        return initialized(body) if mcp else body.strip() == b"ready"
    finally:
        conn.close()


def wait(target, attempts):
    for attempt in range(attempts):
        try:
            if probe(target):
                print(f"{target} ready on attempt {attempt + 1}")
                return True
        except (OSError, http.client.HTTPException, ValueError, AttributeError, TypeError):
            pass
        if attempt + 1 < attempts:
            time.sleep(1)
    print(f"{target} failed readiness after {attempts} attempts", file=sys.stderr)
    return False


if __name__ == "__main__":
    (target,) = sys.argv[1:]
    sys.exit(0 if target in ("mcp", "tunnel") and wait(target, 20) else 1)
