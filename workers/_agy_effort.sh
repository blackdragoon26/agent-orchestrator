# Effort flag check for the Antigravity (agy) adapters, sourced after _scrub.sh.
# agy does take --effort, but its Gemini models (Neon, Carbon, Hydrogen) already
# carry their effort inside the model name, so handing one of them the flag is
# wrong -- exactly what fleet_ai_config's catalog records as
# supports_effort_flag=False for them. ORCH_EFFORT_FLAG=0 forces the flag off
# and ORCH_EFFORT_FLAG=1 forces it on, for a model the catalog does not know.

agy_takes_effort_flag() {
    local model="$1"
    case "${ORCH_EFFORT_FLAG:-}" in
        0) return 1 ;;
        1) return 0 ;;
    esac
    case "$model" in
        # No model named: agy falls back to its own Gemini default, which takes
        # no flag, so neither do we.
        "") return 1 ;;
        *[Gg]emini*|*[Nn]eon*|*[Cc]arbon*|*[Hh]ydrogen*) return 1 ;;
    esac
    return 0
}
