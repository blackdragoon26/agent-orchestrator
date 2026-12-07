"""Log notifications locally and optionally send them to an ntfy endpoint."""

import os
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


def notify(message: str) -> None:
    """Append a timestamped message and attempt optional delivery."""
    fleet_home = Path(os.environ.get("FLEET_HOME", Path.home() / ".fleet"))
    fleet_home.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with (fleet_home / "notifications.log").open("a", encoding="utf-8") as log:
        log.write(f"{timestamp} {message}\n")

    url = os.environ.get("FLEET_NTFY_URL")
    if not url:
        return

    try:
        endpoint = urlsplit(url)
        if not endpoint.hostname or endpoint.scheme not in ("http", "https"):
            return
        connect = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        target = urlunsplit(("", "", endpoint.path or "/", endpoint.query, ""))
        with closing(connect(endpoint.hostname, endpoint.port, timeout=5)) as connection:
            connection.request(
                "POST",
                target,
                body=message.encode("utf-8"),
                headers={"Content-Type": "text/plain; charset=utf-8"},
            )
            connection.getresponse()
    except (OSError, ValueError, HTTPException):
        # The local log is available even when delivery fails.
        pass


if __name__ == "__main__":
    notify("Sample fleet notification")
