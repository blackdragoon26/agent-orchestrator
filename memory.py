"""Human-editable briefs and append-only lessons for Fleet projects."""

import errno
import fcntl
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


_DEFAULT_ROOT = Path(__file__).resolve().parent / "memory"
_BRIEF_TEMPLATE = "## Goals\n\n## Conventions\n\n## Never\n"
_MAX_LESSON_CHARS = 1000
_ANSI_ESCAPE = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*[@-~]"                     # CSI
    r"|\][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"  # OSC
    r"|[PX^_][^\x1b\x9c]*(?:\x1b\\|\x9c)"       # Other control strings
    r"|[ -/]*[0-~])"                           # Other ESC sequences
)


def _clean_lesson_text(text):
    text = re.sub(r"\r\n|[\t\r\n\u2028\u2029]", " ", text)
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", "", text)


@contextmanager
def _project_opener(project):
    if project in ("", ".", "..") or "/" in project or "\0" in project:
        raise ValueError(f"Invalid project name: {project!r}")

    root = Path(os.environ.get("FLEET_MEMORY_DIR", _DEFAULT_ROOT)).resolve()
    directory = root / project
    for path in (directory, directory / "brief.md", directory / "lessons.md"):
        if path.is_symlink() or root not in path.resolve().parents:
            raise ValueError(f"Unsafe memory path: {path}")

    directory.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP or directory.is_symlink():
            raise ValueError(f"Unsafe memory path: {directory}") from exc
        raise

    try:
        # Serialize brief creation and lesson tail checks across Fleet processes.
        fcntl.flock(fd, fcntl.LOCK_EX)

        def opener(name, flags):
            try:
                return os.open(name, flags | os.O_NOFOLLOW, 0o644, dir_fd=fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValueError(f"Unsafe memory path: {directory / name}") from exc
                raise

        yield opener
    finally:
        os.close(fd)


def _read_brief(opener):
    try:
        with open("brief.md", "x", encoding="utf-8", opener=opener) as brief:
            brief.write(_BRIEF_TEMPLATE)
    except FileExistsError:
        with open("brief.md", encoding="utf-8", opener=opener) as brief:
            return brief.read()
    return _BRIEF_TEMPLATE


def get_brief(project: str) -> str:
    """Read the brief, creating the empty template on first access."""
    with _project_opener(project) as opener:
        return _read_brief(opener)


def append_lesson(project: str, text: str) -> None:
    """Append one timestamped lesson to the project's log."""
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    timestamp = timestamp.removesuffix("+00:00") + "Z"
    message = _clean_lesson_text(_ANSI_ESCAPE.sub("", text))
    if len(message) > _MAX_LESSON_CHARS:
        message = message[: _MAX_LESSON_CHARS - 3] + "..."
    line = f"- {timestamp} {message}\n".encode("utf-8")

    with _project_opener(project) as opener:
        with open("lessons.md", "a+b", opener=opener) as lessons:
            if lessons.seek(0, os.SEEK_END):
                lessons.seek(-1, os.SEEK_END)
                if lessons.read(1) != b"\n":
                    lessons.write(b"\n")
            lessons.write(line)


def _read_project(project):
    with _project_opener(project) as opener:
        # Check lessons through the no-follow opener before creating a brief.
        try:
            with open("lessons.md", encoding="utf-8", opener=opener) as lessons:
                # Strip escapes before splitting because their payloads can span lines.
                log = _ANSI_ESCAPE.sub("", lessons.read())
                log = "\n".join(_clean_lesson_text(line) for line in log.split("\n"))
        except FileNotFoundError:
            log = ""
        return _read_brief(opener), log


def read_all(project: str) -> str:
    """Read the brief followed by all lessons in file order."""
    brief, lessons = _read_project(project)
    if brief and lessons and not brief.endswith("\n"):
        brief += "\n"
    return brief + lessons


def context_for(project: str, max_bytes: int = 4000) -> str:
    """Read the brief and the newest lessons that fit the UTF-8 byte budget."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be nonnegative")

    brief, lessons = _read_project(project)
    brief_bytes = brief.encode("utf-8")
    if len(brief_bytes) >= max_bytes:
        return brief_bytes[:max_bytes].decode("utf-8", errors="ignore")

    separator = "\n" if brief and not brief.endswith("\n") else ""
    remaining = max_bytes - len(brief_bytes) - len(separator)
    selected = []
    for line in reversed(lessons.splitlines(keepends=True)):
        size = len(line.encode("utf-8"))
        if size <= remaining:
            selected.append(line)
            remaining -= size

    if selected:
        return brief + separator + "".join(reversed(selected))
    return brief


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as demo_root:
        os.environ["FLEET_MEMORY_DIR"] = demo_root
        append_lesson("demo", "Keep project lessons short and specific.")
        print(context_for("demo"), end="")
