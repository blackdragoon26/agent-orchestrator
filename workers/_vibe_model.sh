# Model check for the Vibe adapters, sourced after _scrub.sh.
# run_vibe runs the vibe CLI through run_worker in a subshell (not via the
# adapter's own exec), so the shell is still alive after vibe exits and can
# verify from Vibe's own session record that THIS run really used the requested
# model (ORCH_MODEL, the role's setting, else ORCH_VIBE_MODEL). A wrong-model run
# exits 86 and the orchestrator discards its output. Only meta.json files under
# logs/session/unified are read; the rest of VIBE_HOME holds credentials and is
# never touched.

run_vibe() {
    local launched code
    launched="${EPOCHREALTIME:-$(date +%s)}"
    (
        run_worker "$@"
    )
    code=$?
    local want="${ORCH_MODEL:-${ORCH_VIBE_MODEL:-}}"
    if [ -n "$want" ]; then
        python3 -I - "$code" "$launched" "$PWD" "$want" <<'PY'
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

code = int(sys.argv[1])
launched = float(sys.argv[2])
checkout = os.path.realpath(sys.argv[3])
want = sys.argv[4]
home = os.environ.get("VIBE_HOME") or os.path.join(os.path.expanduser("~"), ".vibe")
root = Path(home) / "logs" / "session" / "unified"


def start_epoch(value):
    """Epoch of an ISO 8601 timestamp, or None when it is not one."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


try:
    names = os.listdir(root)
except OSError:
    names = []
best = None            # (start_time, dir, session_id, model) of this run's record
for name in sorted(names):
    try:
        with open(root / name / "meta.json", encoding="utf-8") as handle:
            meta = json.load(handle)
    except (OSError, ValueError):
        continue
    env = meta.get("environment")
    wd = env.get("working_directory") if isinstance(env, dict) else None
    if not isinstance(wd, str) or os.path.realpath(wd) != checkout:
        continue
    started = start_epoch(meta.get("start_time"))
    if started is None or started < launched - 5.0:
        continue
    if best is not None and (started, name) <= (best[0], best[1]):
        continue
    config = meta.get("config")
    config = config if isinstance(config, dict) else {}
    model = config.get("active_model")
    if model is None:
        model = config.get("model_name")
    session_id = meta.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        session_id = name
    best = (started, name, session_id, model)

if best is None:
    if code == 0:
        print(f"MODEL MISMATCH: requested {want}, no Vibe session record for {checkout} under {root}",
              file=sys.stderr)
        sys.exit(86)
    sys.exit(code)
if best[3] != want:
    print(f"MODEL MISMATCH: requested {want}, session {best[2]} ran {best[3]}", file=sys.stderr)
    sys.exit(86)
sys.exit(code)
PY
        exit $?
    fi
    exit "$code"
}
