#!/usr/bin/env python3
"""Fetch a ready task's reviewed change from the queue and verify it before
writing anything.

GET /v1/tasks/<id>/export with the token only in the "Authorization: Bearer"
header (never in a URL, argv or a log), through urllib with proxies disabled
and redirects never followed (any 3xx is an error). Nothing is written to
--out until the answer is 200, the JSON is well-formed, sha256 of the decoded
patch equals the advertised digest, and — when --repo is given — the patch
reproduces the advertised tree on base_sha. The --repo check uses a temporary
index (GIT_INDEX_FILE in a temp dir), so the repository's working tree, index,
HEAD and refs are never touched.
"""

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

HTTP_TIMEOUT = 30
_TASK_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SHA = re.compile(r"[0-9a-f]{40}")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: urllib's default handler would re-send the
    Authorization header to whatever host the Location names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _load_token(path):
    """Refuse a token file that group or others can touch, before any HTTP."""
    try:
        mode = os.stat(path).st_mode
    except OSError as error:
        sys.stderr.write("queue_export: cannot stat token file: %s\n" % error.strerror)
        return None
    if mode & 0o077:
        sys.stderr.write("queue_export: token file must not be readable or "
                         "writable by group or others\n")
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, UnicodeDecodeError) as error:
        sys.stderr.write("queue_export: cannot read token file: %s\n" % error)
        return None


def _git(repo, env, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, env=env)


def _reproduces_tree(repo, base_sha, tree_id, patch):
    """True when applying patch to base_sha's tree yields tree_id. Uses a
    temporary index so the repository's own working tree, index, HEAD and
    refs are never touched. A base_sha missing from the repo is False."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    with tempfile.TemporaryDirectory() as tmp:
        env["GIT_INDEX_FILE"] = os.path.join(tmp, "index")
        patch_file = os.path.join(tmp, "change.patch")
        with open(patch_file, "wb") as handle:
            handle.write(patch)
        if _git(repo, env, "cat-file", "-e", "%s^{commit}" % base_sha).returncode != 0:
            return False
        if _git(repo, env, "read-tree", base_sha).returncode != 0:
            return False
        if _git(repo, env, "apply", "--cached", patch_file).returncode != 0:
            return False
        written = _git(repo, env, "write-tree")
        if written.returncode != 0:
            return False
        return written.stdout.decode("utf-8", "replace").strip() == tree_id


def _review_kind_line(self_review):
    # Only a real bool describes the review kind; anything else (null, a
    # string, a number) is unknown and is never called cross-model.
    if isinstance(self_review, bool):
        if self_review:
            return "SELF-REVIEW: the reviewer was the same provider as the worker"
        return "cross-model review"
    return "review kind unknown"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Export a ready task's reviewed change from the queue")
    parser.add_argument("--queue", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--id", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--repo", default=None)
    args = parser.parse_args(argv)

    token = _load_token(args.token_file)
    if token is None:
        return 2
    task_id = args.id
    if not _TASK_ID.fullmatch(task_id) or task_id in (".", ".."):
        sys.stderr.write("queue_export: invalid --id\n")
        return 2

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(
        args.queue.rstrip("/") + "/v1/tasks/%s/export" % task_id, method="GET",
        headers={"Authorization": "Bearer " + token})
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            status = resp.status
            raw = resp.read()
    except urllib.error.HTTPError:
        return 1  # any non-200 answer, including every 3xx
    except Exception:
        return 1
    if status != 200:
        return 1
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return 1
    if not isinstance(doc, dict):
        return 1

    patch_b64 = doc.get("patch_b64")
    digest = doc.get("digest")
    tree_id = doc.get("tree_id")
    base_sha = doc.get("base_sha")
    if not (isinstance(patch_b64, str) and isinstance(digest, str)
            and isinstance(tree_id, str) and isinstance(base_sha, str)):
        return 1
    if not (_SHA.fullmatch(base_sha) and _SHA.fullmatch(tree_id)
            and _SHA256_HEX.fullmatch(digest)):
        return 1
    try:
        patch = base64.b64decode(patch_b64, validate=True)
    except (binascii.Error, ValueError):
        return 1
    if base64.b64encode(patch).decode("ascii") != patch_b64:
        return 1
    if hashlib.sha256(patch).hexdigest() != digest:
        return 1

    if args.repo is not None:
        if not _reproduces_tree(args.repo, base_sha, tree_id, patch):
            return 1

    verdict = doc.get("verdict")
    verdict_text = reason = ""
    if isinstance(verdict, dict):
        if isinstance(verdict.get("verdict"), str):
            verdict_text = verdict["verdict"]
        if isinstance(verdict.get("reason"), str):
            reason = verdict["reason"]
    project = doc.get("project")
    project = project if isinstance(project, str) else ""
    worker_provider = doc.get("worker_provider")
    reviewer_provider = doc.get("reviewer_provider")
    worker_provider = worker_provider if isinstance(worker_provider, str) else "unknown"
    reviewer_provider = reviewer_provider if isinstance(reviewer_provider, str) else "unknown"

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "change.patch"), "wb") as handle:
        handle.write(patch)
    apply_md = (
        "# Exported change: task %s\n"
        "\n"
        "- task id: %s\n"
        "- project: %s\n"
        "- base_sha: %s\n"
        "- tree_id: %s\n"
        "- digest: %s\n"
        "- verdict: %s (reason: %s)\n"
        "- worker_provider: %s\n"
        "- reviewer_provider: %s\n"
        "- review: %s\n"
        "\n"
        "## How to apply\n"
        "\n"
        "    git checkout %s\n"
        "    git apply --index change.patch\n"
        "    git write-tree   # must print %s\n"
        % (task_id, task_id, project, base_sha, tree_id, digest,
           verdict_text, reason, worker_provider, reviewer_provider,
           _review_kind_line(doc.get("self_review")), base_sha, tree_id))
    with open(os.path.join(args.out, "APPLY.md"), "w", encoding="utf-8") as handle:
        handle.write(apply_md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
