#!/bin/bash
# Step 35: delete the old directories of the agents' cache that the owner kept in a list (item 638 of
# docs/ideas/IDEA-20261102-standing-improvements.md). Root is needed: part of ~tradedesk/.cache/tradedesk-agents belongs
# to the agents' user tdagent (step 32), and tradedesk cannot delete another user's files.
# 1. Make the list (read only, as tradedesk or tdagent), read it, delete the lines you want to keep:
#      uv run python scripts/disk_report.py --stale-cache --out ~/.cache/prune-list.txt
# 2. On the server as nick:
#      sudo bash ~tradedesk/tradedesk-mcp/scripts/server/35-prune-agents-cache.sh /home/tradedesk/.cache/prune-list.txt
# Accepted: absolute paths of real directories whose realpath lies directly under /home/tradedesk/.cache/tradedesk-agents/
# (not the root itself, not a symlink, nothing elsewhere); one bad line refuses the whole list. The root itself must be
# that literal path with no symlink at it or above it, owned by tradedesk or tdagent, or nothing is done. It shows the list and
# the total, asks y, deletes (rm -rf --one-file-system: GNU rm never follows symlinks inside), prints what was freed.
# Not for the agents: in no ALLOWED list, never run by them.
set -euo pipefail
ROOT=/home/tradedesk/.cache/tradedesk-agents  # the literal root; under sudo nothing replaces it
OWNERS="tradedesk tdagent"                     # who may own the root (step 32: the agents run as tdagent)
if [[ -n "${PRUNE_CACHE_ROOT_FOR_TESTS:-}" ]]; then  # tests only: a temporary root, never with sudo
  [[ $EUID -ne 0 ]] || { echo "PRUNE_CACHE_ROOT_FOR_TESTS is for tests only, not with sudo" >&2; exit 2; }
  ROOT="$PRUNE_CACHE_ROOT_FOR_TESTS"
  OWNERS="$(id -un)"
else
  [[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
fi
(($# == 1)) || { echo "usage: $0 LIST_FILE (absolute directory paths, one per line)" >&2; exit 2; }
LIST="$1"
[[ -f "$LIST" && -r "$LIST" ]] || { echo "no list file: $LIST" >&2; exit 2; }
# The root must be exactly itself: ~tradedesk/.cache belongs to tradedesk and this runs as root, so a symlink at the
# root or at any parent (realpath differs from the literal) would move every "direct child" elsewhere. Same checks in
# the test mode, so the tests exercise them.
[[ "$ROOT" == /* && ! -L "$ROOT" ]] || { echo "bad cache root: $ROOT is not absolute or is a symlink" >&2; exit 2; }
root_real="$(realpath -e -- "$ROOT")" || { echo "no cache root: $ROOT" >&2; exit 2; }
[[ "$root_real" == "$ROOT" && "$root_real" != / && -d "$root_real" ]] || {
  echo "bad cache root: $ROOT resolves to $root_real (a symlink at it or above it)" >&2
  exit 2
}
root_owner="$(stat -c %U -- "$root_real")"
[[ " $OWNERS " == *" $root_owner "* ]] || { echo "bad cache root: owned by $root_owner, not by $OWNERS" >&2; exit 2; }

# check PATH: prints the resolved directory or the reason it is refused (exit 1)
check() {
  local p="$1" real
  while [[ "$p" == */ && "$p" != / ]]; do p="${p%/}"; done
  [[ "$p" == /* ]] || { echo "not absolute"; return 1; }
  [[ ! -L "$p" ]] || { echo "a symlink"; return 1; }
  real="$(realpath -e -- "$p" 2>/dev/null)" || { echo "missing"; return 1; }
  [[ "$real" != "$root_real" ]] || { echo "the cache root itself"; return 1; }
  [[ "$(dirname -- "$real")" == "$root_real" ]] || { echo "not directly under $root_real"; return 1; }
  [[ -d "$real" && ! -L "$real" ]] || { echo "not a directory"; return 1; }
  echo "$real"
}

targets=()
bad=0
declare -A seen=()
while IFS= read -r line || [[ -n "$line" ]]; do
  [[ -z "${line//[[:space:]]/}" || "$line" == \#* ]] && continue
  if ! res="$(check "$line")"; then
    echo "refused ($res): $line" >&2
    bad=1
    continue
  fi
  [[ -z "${seen[$res]:-}" ]] || continue
  seen[$res]=1
  targets+=("$res")
done <"$LIST"
((bad == 0)) || { echo "nothing deleted: fix the list" >&2; exit 3; }
((${#targets[@]})) || { echo "the list is empty, nothing to do"; exit 0; }

total=0
echo "to delete (${#targets[@]}):"
for t in "${targets[@]}"; do
  b="$(du -s -x -B1 -- "$t" | cut -f1)"
  total=$((total + b))
  printf '  %10s  %s\n' "$(numfmt --to=iec -- "$b")" "$t"
done
echo "total: $(numfmt --to=iec -- "$total")"
read -r -p "delete these ${#targets[@]} directories? [y/N] " ans || ans=""
[[ "$ans" == y ]] || { echo "nothing deleted"; exit 0; }

avail_before="$(df -B1 --output=avail -- "$root_real" | tail -n 1 | tr -d ' ')"
# Delete by name from inside the checked root: a root path swapped for a symlink after this cd cannot redirect rm
# (and check, which resolves the absolute path, then refuses it).
cd -P -- "$root_real" && [[ "$(pwd -P)" == "$root_real" ]] || { echo "cannot enter the cache root $root_real" >&2; exit 2; }
for t in "${targets[@]}"; do
  res="$(check "$t")" || { echo "skipped, changed since the check ($res): $t" >&2; continue; }
  rm -rf --one-file-system -- "./${res##*/}"
done
avail_after="$(df -B1 --output=avail -- "$root_real" | tail -n 1 | tr -d ' ')"
echo "freed: $(numfmt --to=iec -- $((avail_after - avail_before))) on the disk (listed total $(numfmt --to=iec -- "$total"))"
