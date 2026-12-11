#!/bin/sh
# proofgate early judge (PostToolUse on Bash): starts the ready judge when the
# session opens or pushes a pull request, and hands the session the judge's steps
# once they're in. Fail open: any failure exits 0 silently.
command -v python3 >/dev/null 2>&1 || exit 0
dir=$(dirname -- "$0") || exit 0
[ -f "$dir/ready_hook.py" ] || exit 0
input=$(cat) || exit 0
case "$input" in
  *gh*pr*create*|*git*push*) ;;
  *)
    sid=$(printf '%s' "$input" | sed -n 's/.*"session_id"[[:space:]]*:[[:space:]]*"\([A-Za-z0-9_.-]*\)".*/\1/p' | head -n 1)
    [ -n "$sid" ] && [ -n "${CLAUDE_PLUGIN_DATA:-}" ] && [ -f "$CLAUDE_PLUGIN_DATA/ready/pending/$sid" ] || exit 0
    ;;
esac
out=$(printf '%s' "$input" | python3 "$dir/ready_hook.py" --opened 2>/dev/null) || exit 0
[ -n "$out" ] && printf '%s\n' "$out"
exit 0
