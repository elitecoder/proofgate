#!/bin/sh
# proofgate merge gate (PreToolUse on Bash): judges a pull request when the
# session runs `gh pr merge` on it. Fail open: any failure exits 0 silently.
command -v python3 >/dev/null 2>&1 || exit 0
dir=$(dirname -- "$0") || exit 0
[ -f "$dir/ready_hook.py" ] || exit 0
input=$(cat) || exit 0
case "$input" in
  *gh*merge*) ;;
  *) exit 0 ;;
esac
out=$(printf '%s' "$input" | python3 "$dir/ready_hook.py" --merge-gate 2>/dev/null) || exit 0
[ -n "$out" ] && printf '%s\n' "$out"
exit 0
