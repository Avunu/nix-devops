#!/usr/bin/env bash
# Runs the prek hooks, and commits and pushes what they rewrote (action.yml).
#
# Environment: GH_TOKEN, GH_REPO, EVENT_NAME, BRANCH, HEAD_SHA, HEAD_REPO, PR,
# COMMIT_MESSAGE, FIXERS, PREK, PATCH, DISPATCH, PASSES, RUN_URL; RUNNER_TEMP and GITHUB_OUTPUT from
# the runner.
# With PATCH set it pushes nothing: it writes the fixes there and `empty` to GITHUB_OUTPUT.
# Otherwise it writes `sha` (empty when nothing was pushed) to GITHUB_OUTPUT, and the comment's body
# to $RUNNER_TEMP/pre-commit-autofix.md.
#
# Exits 0 unless the setup is wrong: a hook that still fails is the lint job's to report.
set -euo pipefail

if [ "$EVENT_NAME" != pull_request ] && [ "$EVENT_NAME" != pull_request_target ]; then
  echo "::error title=pre-commit-autofix::runs on a pull request, not on $EVENT_NAME"
  exit 1
fi
if [ "$HEAD_REPO" != "$GH_REPO" ]; then
  echo "::notice title=pre-commit-autofix::$HEAD_REPO is a fork, which this token cannot push to; the lint job's diff shows the fixes"
  exit 0
fi
if [ "$(git rev-parse HEAD)" != "$HEAD_SHA" ]; then
  echo "::error title=pre-commit-autofix::the checkout is $(git rev-parse HEAD), not the pull request's head $HEAD_SHA: check out with ref: \${{ github.event.pull_request.head.sha }}"
  exit 1
fi

# The caller's own fixers first (`nix fmt`), so the hooks see their output. One that
# fails has fixed what it could; the check that runs it reports the rest.
while IFS= read -r fixer; do
  [ -n "${fixer// /}" ] || continue
  echo "::group::$fixer"
  bash -c "$fixer" || echo "::warning title=pre-commit-autofix::$fixer failed"
  echo "::endgroup::"
done <<<"${FIXERS:-}"

log="$RUNNER_TEMP/pre-commit-autofix.log"
status=1
for ((pass = 1; pass <= PASSES; pass++)); do
  before="$(git diff | sha256sum)"
  # bash -c: the caller's command is a command line, not one word.
  if bash -c "${PREK:-prek} run --all-files --color=never" >"$log" 2>&1; then
    status=0
    break
  fi
  if [ "$(git diff | sha256sum)" = "$before" ]; then
    break
  fi
done
cat "$log"

if git diff --quiet; then
  echo "empty=true" >>"$GITHUB_OUTPUT"
  if [ "$status" -eq 0 ]; then
    echo "The hooks pass on $HEAD_SHA; nothing to fix."
  else
    echo "::notice title=pre-commit-autofix::the hooks that fail on $HEAD_SHA cannot fix what they report; the lint job lists it"
  fi
  exit 0
fi

# Only the files that were rewritten: a stray file a hook leaves is not a fix.
git add --update
# Nor a submodule's commit: a hook that moved a checkout has not fixed this repository, and
# neither half pushes a pointer.
# -z: without it git quotes an unusual path, and the reset would name no such entry.
gitlinks=()
while IFS= read -r -d '' meta && IFS= read -r -d '' path; do
  read -r old new _ <<<"${meta#:}"
  if [ "$old" = 160000 ] || [ "$new" = 160000 ]; then gitlinks+=("$path"); fi
done < <(git diff --cached --no-renames --raw -z)
if [ "${#gitlinks[@]}" -gt 0 ]; then
  echo "::warning title=pre-commit-autofix::not pushing the submodule changes: ${gitlinks[*]}"
  git reset --quiet -- "${gitlinks[@]}"
fi
if git diff --cached --quiet; then
  echo "empty=true" >>"$GITHUB_OUTPUT"
  exit 0
fi

# The unprivileged half of a split run: hand the fixes to pre-commit-autofix-push, with the
# last hook run beside them for its comment.
if [ -n "${PATCH:-}" ]; then
  mkdir -p "$(dirname "$PATCH")"
  git diff --cached --binary --no-renames >"$PATCH"
  tail -n 80 "$log" >"$PATCH.log"
  echo "$status" >"$PATCH.status"
  echo "empty=false" >>"$GITHUB_OUTPUT"
  exit 0
fi

# shellcheck source=publish.sh
source "$(dirname "${BASH_SOURCE[0]}")/publish.sh"
