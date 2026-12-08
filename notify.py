"""Log notifications locally and optionally send them to an ntfy endpoint."""

import base64
import os
import re
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlsplit, urlunsplit


MAX_BODY_BYTES = 4096
LINE_BREAKS_AND_TAB = "\r\n\t\u2028\u2029"
CONTROL_SEQUENCES = re.compile(
    r"(?:\x1b\]|\x9d)(?s:.*?)(?:\x07|\x1b\\|\x9c|\Z)"  # OSC, including a truncated payload
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b[^\x00-\x1f\x7f-\x9f\u2028\u2029]?"
    r"|[\x00-\x1f\x7f-\x9f\u2028\u2029]"
)


def _append_log(message: str) -> None:
    try:
        home = os.environ.get("FLEET_HOME")
        fleet_home = Path(home) if home is not None else Path.home() / ".fleet"
        fleet_home.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with (fleet_home / "notifications.log").open("a", encoding="utf-8", errors="replace") as log:
            log.write(f"{timestamp} {message}\n")
    except Exception:
        pass


def notify(message: str) -> None:
    """Append a timestamped message and attempt optional delivery."""
    try:
        cleaned = CONTROL_SEQUENCES.sub(
            lambda match: " " if match[0] in LINE_BREAKS_AND_TAB else "", message
        )
        _append_log(cleaned)

        url = os.environ.get("FLEET_NTFY_URL")
        if not url:
            return
        endpoint = urlsplit(url)
        if not endpoint.hostname or endpoint.scheme not in ("http", "https"):
            return

        headers = {"Content-Type": "text/plain; charset=utf-8"}
        if endpoint.username is not None:
            user = unquote_to_bytes(endpoint.username)
            password = unquote_to_bytes(endpoint.password or "")
            headers["Authorization"] = "Basic " + base64.b64encode(user + b":" + password).decode("ascii")

        body = cleaned[:MAX_BODY_BYTES].encode("utf-8", errors="replace")
        if len(body) > MAX_BODY_BYTES:
            body = body[:MAX_BODY_BYTES].decode("utf-8", errors="ignore").encode("utf-8")
        connect = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        target = urlunsplit(("", "", endpoint.path or "/", endpoint.query, ""))
        with closing(connect(endpoint.hostname, endpoint.port, timeout=5)) as connection:
            connection.request("POST", target, body=body, headers=headers)
            with connection.getresponse() as response:
                status = response.status
        if status >= 400:
            _append_log(f"delivery failed: {status}")
    except Exception as error:
        _append_log(f"delivery failed: {type(error).__name__}")


if __name__ == "__main__":
    notify("Sample fleet notification")
