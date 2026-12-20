#!/usr/bin/env bash
# Writes the "Changes since the last release" summary that the release approver reads: every
# file changed under .github/ and actions/ since the previous tag, then their diff. The file
# list is never cut; a diff over DIFF_LIMIT bytes is cut at a line break with a warning.
set -euo pipefail
export LC_ALL=C

DIFF_LIMIT=200000
# GitHub drops a step summary over 1 MiB, so a file list that cannot fit fails the job.
STAT_LIMIT=500000
paths=(.github actions)

prev=$(git describe --tags --abbrev=0 --match 'v*.*.*' "$GITHUB_SHA^" 2>/dev/null) || exit 0
compare="https://github.com/$GITHUB_REPOSITORY/compare/$prev...$GITHUB_SHA"

echo "## Changes since $prev"
echo
echo "$(git rev-list --count "$prev..$GITHUB_SHA") commits: [full diff]($compare)"
echo
echo '### Changed under `.github/` and `actions/`'
echo
if git diff --quiet "$prev" "$GITHUB_SHA" -- "${paths[@]}"; then
  echo "None."
  exit 0
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git diff --stat=1000 --stat-graph-width=20 "$prev" "$GITHUB_SHA" -- "${paths[@]}" >"$tmp/stat"
git diff "$prev" "$GITHUB_SHA" -- "${paths[@]}" >"$tmp/diff"

if (($(wc -c <"$tmp/stat") > STAT_LIMIT)); then
  echo "**The file list is too long to show. Review the [full diff]($compare) instead.**"
  echo "::error::the list of changed files under .github/ and actions/ is over $STAT_LIMIT bytes" >&2
  exit 1
fi

diff_bytes=$(wc -c <"$tmp/diff")
cut=false
if ((diff_bytes > DIFF_LIMIT)); then
  cut=true
  # Drop the partial last line so the shown diff ends at a line break.
  head -c "$DIFF_LIMIT" "$tmp/diff" | sed '$d' >"$tmp/shown"
else
  cp "$tmp/diff" "$tmp/shown"
fi

# A fence closes only on a run of at least as many tildes, so use one longer than any run in
# the text it wraps.
longest=$(cat "$tmp/stat" "$tmp/shown" | { grep -o '~~*' || true; } | awk '{ if (length > m) m = length } END { print m + 0 }')
fence=$(printf '~%.0s' $(seq 1 $((longest < 3 ? 3 : longest + 1))))

warning="**Warning: the diff below is cut at $DIFF_LIMIT of $diff_bytes bytes. Review the rest in the [full diff]($compare) before approving.**"

echo "${fence}text"
cat "$tmp/stat"
echo "$fence"
echo
if $cut; then
  echo "$warning"
  echo
  echo "::warning::the .github/ and actions/ diff in the summary is cut at $DIFF_LIMIT of $diff_bytes bytes" >&2
fi
echo "${fence}diff"
cat "$tmp/shown"
echo "$fence"
if $cut; then
  echo
  echo "$warning"
fi
