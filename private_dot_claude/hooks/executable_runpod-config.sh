#!/bin/bash
# Write ~/.runpod/config.toml from RUNPOD_API_KEY in a cloud session. The
# environment's setup script cannot do it, since it runs without the
# environment's variables. A config that is already there is left as it is. It
# prints nothing, because a SessionStart hook's stdout is the session's
# context.
set -euo pipefail

[ "${CLAUDE_CODE_REMOTE:-}" = "true" ] && [ -n "${RUNPOD_API_KEY:-}" ] || exit 0
[ ! -e "$HOME/.runpod/config.toml" ] || exit 0

umask 077
mkdir -p "$HOME/.runpod"
printf 'apikey = "%s"\n' "$RUNPOD_API_KEY" >"$HOME/.runpod/config.toml"
