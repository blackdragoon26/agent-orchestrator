"""Tasks from commits that are on no remote.

A runner gets code by fetching origin, so a base that exists only in the
submitter's checkout is missing there. The submitter packs what origin lacks,
the pack travels with the task, and the runner unpacks it into its own clone
when a fetch did not bring the base. No ref is written on either side and
nothing is pushed. Standard library only.
"""
import base64
import binascii
import os
import subprocess

#: The largest pack one task may carry. The queue's request limit is 8 MiB and
#: base64 adds a third.
MAX_PACK = 4 * 1024 * 1024


class PackError(ValueError):
    """The commits cannot travel with the task; the text says why."""


def _git(repo, args, stdin=b"", timeout=120):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_") or k == "GIT_SSH_COMMAND"}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        # A session of its own has no terminal, so ssh cannot stop to ask.
        return subprocess.run(["git", "-C", str(repo)] + list(args), input=stdin,
                              capture_output=True, env=env, timeout=timeout,
                              start_new_session=True)
    except (OSError, subprocess.SubprocessError) as error:
        raise PackError("git %s failed: %s" % (args[0], type(error).__name__)) from None


def _lines(proc):
    return proc.stdout.decode("utf-8", "surrogateescape").splitlines()


def _origin_tips(repo):
    """Commits known here that origin's branches hold now. A branch deleted or
    rewritten on origin keeps its old local ``origin/x``, so origin itself is
    asked; when it does not answer, the last fetch has to do."""
    def tracked():
        lines = _lines(_git(repo, ["for-each-ref",
                                   "--format=%(objectname) %(refname:lstrip=3)",
                                   "refs/remotes/origin"]))
        return {name: sha for sha, name in (line.split(" ", 1) for line in lines)}

    def present(shas):
        out = _git(repo, ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                   stdin="".join(sha + "\n" for sha in shas).encode())
        return {line.split()[0] for line in _lines(out) if line.endswith(" commit")}

    try:
        live = _git(repo, ["ls-remote", "--heads", "origin"], timeout=10)
    except PackError:
        live = None
    if live is None or live.returncode != 0:
        return sorted(set(tracked().values()))
    heads = {name: sha for sha, name in
             (line.split("\trefs/heads/", 1) for line in _lines(live))}
    here = present(heads.values())
    if here != set(heads.values()):
        # Moved or rewritten since the last fetch: only the new tip tells which.
        try:
            _git(repo, ["fetch", "--quiet", "origin"], timeout=60)
        except PackError:
            pass
        here = present(heads.values())
    known = tracked()
    return sorted({sha if sha in here else known[name]
                   for name, sha in heads.items() if sha in here or name in known})


def unpushed(repo, sha):
    """The objects of ``sha`` that origin lacks, as base64 text, or None when a
    branch of origin holds the commit. Origin is never written to."""
    tips = _origin_tips(repo)
    if not tips:
        # Without one the pack would be the whole history.
        raise PackError("no branch of origin is known here")
    revs = "".join([sha + "\n"] + ["^%s\n" % tip for tip in tips]).encode("ascii")
    proc = _git(repo, ["rev-list", "-n1", "--stdin"], stdin=revs)
    if proc.returncode != 0:
        raise PackError("cannot compare the commit with origin")
    if not proc.stdout.strip():
        return None
    proc = _git(repo, ["pack-objects", "--revs", "--thin", "--stdout", "-q"],
                stdin=revs)
    if proc.returncode != 0:
        raise PackError("cannot pack the commits that are not on origin")
    if len(proc.stdout) > MAX_PACK:
        raise PackError("the commits that are not on origin are %.1f MB, the limit "
                        "is %d MB" % (len(proc.stdout) / 1048576, MAX_PACK // 1048576))
    return base64.b64encode(proc.stdout).decode("ascii")


def decode(text):
    """The pack bytes of one ``commits_b64`` value, or PackError."""
    if not isinstance(text, str) or len(text) > MAX_PACK * 4 // 3 + 4:
        raise PackError("commits_b64 must be base64 text of at most %d MB"
                        % (MAX_PACK // 1048576))
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise PackError("commits_b64 is not valid base64") from None
    if not data.startswith(b"PACK"):
        raise PackError("commits_b64 is not a git pack")
    return data


def complete(repo, sha):
    """True when ``sha`` and everything it needs is here. The commit alone may
    be left from a pack whose other half never arrived."""
    return _git(repo, ["rev-list", "--objects", "--quiet", sha,
                       "--not", "--remotes=origin"]).returncode == 0


def unpack(repo, sha, text):
    """Add a task's commits to ``repo`` and check that ``sha`` is complete."""
    proc = _git(repo, ["index-pack", "--stdin", "--fix-thin"], stdin=decode(text))
    if proc.returncode != 0:
        raise PackError("the task's commits do not fit this clone")
    if not complete(repo, sha):
        raise PackError("the task's commits are incomplete here")
