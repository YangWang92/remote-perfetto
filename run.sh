#!/usr/bin/env bash
# Start the local Perfetto instance manager.
#   ./run.sh                             # traces from ./traces on :9001
#   PORT=9002 TRACES=/some/dir ./run.sh
#
# Settings specific to your machine belong in local.env (git-ignored), so they
# stay out of the repository:
#   TRACES=/data/profiles
#   PORT=9001
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$HERE/local.env" ]; then
  # shellcheck source=/dev/null
  . "$HERE/local.env"
fi
exec python3 "$HERE/perfetto_server.py" \
  --port "${PORT:-9001}" \
  --host "${HOST:-0.0.0.0}" \
  --traces-root "${TRACES:-$HERE/traces}" \
  "$@"
