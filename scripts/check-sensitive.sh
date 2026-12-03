#!/usr/bin/env bash
# Fail when the working tree, any commit's tree or any commit message holds personal data.
# Built-in patterns catch the classes; your own words (names, hosts, private tool names) go in
# a local file outside the repository, one extended regex per line:
#   ${TWINS_SENSITIVE_FILE:-$HOME/.config/twins/sensitive-patterns.txt}
# Exit codes: 0 no hits, 1 hits found, 2 could not run.
set -u -o pipefail
export LC_ALL=C

fail() {
  echo "check-sensitive: could not run: $*" >&2
  exit 2
}

repo=$(cd "$(dirname "$0")/.." && pwd) || fail "repository folder not found"
patterns=$(mktemp) || fail "mktemp"
content=$(mktemp) || fail "mktemp"
trap 'rm -f "$patterns" "$content"' EXIT

local_file=${TWINS_SENSITIVE_FILE:-$HOME/.config/twins/sensitive-patterns.txt}
if [ -e "$local_file" ] && [ ! -r "$local_file" ]; then
  fail "cannot read $local_file"
fi
{
  echo '/(Users|home)/[A-Za-z0-9._-]+'
  echo '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'
  echo '(ghp|gho|ghs|github_pat)_[A-Za-z0-9_]{20,}'
  echo 'sk-[A-Za-z0-9_-]{20,}'
  echo 'xox[abprs]-[A-Za-z0-9-]{10,}'
  echo 'https?://(127\.0\.0\.1|localhost):[0-9]+/[0-9a-f]{16,}'
  echo '-----BEGIN [A-Z ]*PRIVATE KEY-----'
  for value in "$HOME" "$(id -un)" "$(git -C "$repo" config user.name 2>/dev/null)" \
               "$(git -C "$repo" config user.email 2>/dev/null)"; do
    if [ -n "$value" ]; then
      printf '%s\n' "$value" | sed 's/[][\.*^$(){}?+|/]/\\&/g'
    fi
  done
  if [ -f "$local_file" ]; then
    grep -v -e '^#' -e '^[[:space:]]*$' "$local_file"
  fi
} > "$patterns"

grep -iE -f "$patterns" </dev/null >/dev/null
[ $? -eq 2 ] && fail "a pattern is not a valid extended regex (see $local_file)"

# Only these substrings are removed from a line; the rest of the line is still checked.
allowed='example\.invalid|noreply@|@AGENTS\.md'

scan() {
  # $1: file to read, $2: label. Prints hits; returns 0 on a hit, 1 on none.
  local found status
  [ -r "$1" ] || fail "cannot read $2"
  found=$(sed -E "s/${allowed}//g" "$1" | grep -IinE -f "$patterns")
  status=$?
  [ "$status" -ge 2 ] && fail "grep failed on $2 (status $status)"
  [ "$status" -ne 0 ] && return 1
  printf '%s\n' "$found" | awk -v label="$2" '{ print label ":" $0 }'
  return 0
}

hits=0
while IFS= read -r -d '' file; do
  scan "$file" "${file#"$repo"/}" && hits=1
done < <(find "$repo" \( -name .git -o -name __pycache__ \) -prune -o -type f \
           ! -path "$repo/scripts/check-sensitive.sh" -print0)

if git -C "$repo" rev-parse --verify -q HEAD >/dev/null; then
  commits=$(git -C "$repo" rev-list --all) || fail "git rev-list"
  for commit in $commits; do
    while IFS= read -r -d '' path; do
      [ "$path" = scripts/check-sensitive.sh ] && continue
      git -C "$repo" show "$commit:$path" > "$content" || fail "cannot read $path in $commit"
      scan "$content" "$commit:$path" && hits=1
    done < <(git -C "$repo" ls-tree -r -z --name-only "$commit")
  done
  git -C "$repo" log --all --format='%H %B' > "$content" || fail "git log"
  scan "$content" "commit messages" && hits=1
fi

if [ "$hits" -eq 0 ]; then
  echo "check-sensitive: 0 hits ($(wc -l < "$patterns" | tr -d ' ') patterns)"
fi
exit "$hits"
