# Secrets audit: where worker output and configuration is persisted

Scope: this repo only (fleet.py, workers/, status_page.py, control_server.py, memory.py,
events.py, budget.py, config/). FLEET_HOME defaults to ~/.fleet. The threat model is a
misled model worker echoing or writing a credential, not a local attacker.

## Stores under FLEET_HOME

- attempts/<id>/start.json: launch receipt written by write_receipt in fleet.py. Holds
  attempt id, task id, kind, adapter command, checkout path, provider, timestamp.
  Leak: a worker that prints its environment or command line into a field that ends up
  in the receipt; a checkout path that embeds a token. Fix: run redact() over the
  receipt dict before write_receipt.
- attempts/<id>/exit.json: exit code, timestamp, stdout_tail and stderr_tail (last
  6000 chars of worker or reviewer output). Leak: a CLI prints the key it is using on
  an auth or limit error; the tail lands in the receipt and is shown by status commands.
  Fix: redact stdout_tail and stderr_tail before writing exit.json.
- attempts/<id>/review_input.json: task text, acceptance command, paths, base sha, and
  after a run acceptance_result.output_tail (last 1500 chars of acceptance output).
  Leak: acceptance output can echo worker output that contains a token. Fix: redact
  output_tail when it is stored.
- attempts/<id>/candidate.patch: the worker's diff. This is code: scan it with
  redact.py --scan, never rewrite it with redact(), because masking a line would
  corrupt the patch. Test fixtures inside patches are expected scanner hits; review
  them by hand.
- live/: _stream_run tees every line of worker and reviewer stdout/stderr into
  live/<provider>/<ts>.<task>.<kind>.log, kept 48 hours (LIVE_KEEP). Leak: same as
  exit.json but the full stream, including anything the CLI prints mid-run. Fix:
  redact each line before it is written to the live log, or scan live/ regularly.
- burn.log: ~/burn.log receives everything `fleet.py burn` prints (claims, verdicts,
  bench notices) when started with the nohup line in USAGE.md. Leak: verdict reasons
  can quote review output tails, e.g. "unparseable review output: ...". Fix: redact
  reason strings before printing, and scan ~/burn.log after a burn pass.
- events.jsonl: append-only JSON lines written by events.emit. Leak: any string field
  passed to emit that carries worker output. Fix: redact string fields at the emit
  call sites in fleet.py.
- memory lessons.md: append_lesson writes one timestamped line per lesson; lessons
  include review and escalation reasons. Leak: a reason that quotes worker output
  containing a token, which is then fed back into every future worker prompt via
  memory.context_for. Fix: redact the lesson text in _lesson before append_lesson.
- budget.db: usage and limits ledger (worker, kind, seconds, ts). No free-text fields,
  so no direct secret leak; it sits next to the other stores and is created with
  default permissions. Fix: no redaction needed; consider mode 0600 for consistency
  with events.jsonl.
- fleet.db: tasks/attempts/patches tables. attempts.verdict stores the reviewer's
  JSON verdict, whose "reason" can quote worker output. Fix: redact the reason before
  the verdict is stored.
- export/: cmd_export writes change.patch and APPLY.md for the human to apply.
  change.patch is code: scan it, never rewrite it (same rule as candidate.patch).
  APPLY.md is prose plus paths. Fix: run redact.py --scan over the export directory.
- status_page.py HTML (and control_server.py): status_page.py renders task text,
  attempt verdict and digest from fleet.db into a static HTML file; control_server.py
  serves the same rows over HTTP on 127.0.0.1:8790 with the access token in the query
  string (log_request is overridden so the target is never logged). Leak: verdict
  reasons rendered into the page. Fix: redact verdict text at write time so the page
  never sees a secret; the pages only HTML-escape.

## Adapter environment

workers/_scrub.sh unsets SSH_AUTH_SOCK, SSH_AGENT_PID, SSH_ASKPASS, GH_TOKEN,
GITHUB_TOKEN, GH_ENTERPRISE_TOKEN, GITHUB_ENTERPRISE_TOKEN, GITLAB_TOKEN,
AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_SESSION_TOKEN, NPM_TOKEN,
NODE_AUTH_TOKEN, PYPI_TOKEN, TWINE_PASSWORD, HF_TOKEN, DOCKER_AUTH_CONFIG,
FLEET_TOKEN, FLEET_NTFY_URL, ANTHROPIC_API_KEY and CLAUDE_CODE_OAUTH_TOKEN, drops every
GIT_* name, and sets GIT_TERMINAL_PROMPT=0 before exec'ing the CLI. The residual risk
is any credential variable the list does not name (a provider-specific variable added
later, or a token passed on the adapter command line): the unsandboxed CLI inherits it,
and a misled worker can read and print or write it. Fix: keep the scrub list in one
place, check new variables against it, and rely on redact() for anything that slips
through.

## Where fleet.py should call redact()

A later task wires this in. Recommended call sites, all before anything is persisted
or printed:

1. _stream_run: redact each line before writing it to the live log, and redact the
   captured stdout/stderr before returning them.
2. _run_attempt: redact stdout_tail/stderr_tail in the exit.json receipt.
3. _review: redact acceptance output_tail in review_input.json and the verdict reason
   before it is stored in fleet.db and written to exit.json.
4. _lesson: redact the lesson text before memory.append_lesson.
5. events.emit call sites: redact string fields.
6. cmd_export: redact the APPLY.md text; leave change.patch raw and scan it instead.

## Running the scanner

    python3 redact.py --scan "$FLEET_HOME" ~/burn.log

walks FLEET_HOME recursively (read-only, each file read as text with errors='replace'),
prints `<path>: <n> finding(s) (<kinds>)` for every file with findings, never the
secret itself, and exits 1 if anything was found, else 0. Run it over FLEET_HOME and
~/burn.log after a burn pass, and over any export/ directory before reading APPLY.md.
candidate.patch and change.patch are code and must be scanned, never rewritten by
redact(), since masking would corrupt the diff; test fixtures inside patches are
expected scanner hits.
