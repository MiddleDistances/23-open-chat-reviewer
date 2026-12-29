"""Recover an active tunnel whose polling has stalled after startup."""

import http.client
import subprocess
import time

UNIT = "open-chat-reviewer-tunnel.service"
METRIC = "commands_poll_last_successful_timestamp_seconds"


def poll_age(metrics: str, now: float) -> float:
    samples = []
    for line in metrics.splitlines():
        if line.startswith((METRIC + "{", METRIC + " ")):
            samples.append(float(line.rsplit(None, 1)[1]))
    if not samples:
        raise ValueError("Missing tunnel poll timestamp")
    return now - max(samples)


def stalled() -> bool:
    conn = http.client.HTTPConnection("127.0.0.1", 18767, timeout=5)
    try:
        conn.request("GET", "/readyz")
        ready = conn.getresponse()
        if ready.status != 200 or ready.read(128).strip() != b"ready":
            return True
        conn.request("GET", "/metrics")
        metrics = conn.getresponse()
        if metrics.status != 200:
            raise ValueError("Cannot inspect tunnel metrics")
        return poll_age(metrics.read(2097152).decode(), time.time()) > 240
    except (OSError, http.client.HTTPException):
        return True
    finally:
        conn.close()


def eligible() -> bool:
    result = subprocess.check_output(
        ["systemctl", "--user", "show", UNIT, "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic"],
        text=True,
    )
    fields = dict(line.split("=", 1) for line in result.splitlines())
    started = int(fields["ActiveEnterTimestampMonotonic"]) / 1_000_000
    return fields["ActiveState"] == "active" and time.monotonic() - started >= 600


def check() -> None:
    if eligible() and stalled():
        time.sleep(15)
        if eligible() and stalled():
            print("Tunnel failed two health checks, requesting restart")
            subprocess.run(["systemctl", "--user", "try-restart", "--no-block", UNIT], check=True)


if __name__ == "__main__":
    check()
