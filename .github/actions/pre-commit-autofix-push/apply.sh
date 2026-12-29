#!/usr/bin/env bash
# Checks a patch that an unprivileged job made with the pull request's own hooks, then
# commits and pushes it (action.yml). Runs nothing from the pull request.
#
# Environment: PATCH, PUSH_TOKEN, GH_TOKEN, GH_REPO, BRANCH, HEAD_SHA, COMMIT_MESSAGE,
# DISPATCH, RUN_URL; RUNNER_TEMP and GITHUB_OUTPUT from the runner.
set -euo pipefail
shopt -s extglob

if [ "$(git rev-parse HEAD)" != "$HEAD_SHA" ]; then
  echo "::error title=pre-commit-autofix::the checkout is not the pull request's head $HEAD_SHA"
  exit 1
fi
# A push with an App's token starts workflows, this one included: hooks that never settle
# would otherwise fix their own fix for ever.
bot="41898282+github-actions[bot]@users.noreply.github.com"
if [ "$(git log -1 --format=%ae)" = "$bot" ] && [ "$(git log -1 --format=%s)" = "$COMMIT_MESSAGE" ]; then
  echo "::warning title=pre-commit-autofix::the head is already an autofix commit, and the hooks still rewrite it; not pushing another"
  exit 0
fi

# What autofix.sh stages: tracked files changed, made executable or not, or deleted. No new
# files, symlinks or submodules, and nothing under .github.
git apply --index "$PATCH"
git diff --cached --no-renames --raw -z HEAD >"$RUNNER_TEMP/index.raw"
bad=0
while IFS= read -r -d '' meta && IFS= read -r -d '' path; do
  read -r old new _ _ state <<<"${meta#:}"
  case "$state $old $new" in
    "M 100"@(644|755)" 100"@(644|755) | "D 100"@(644|755)" 000000") why="" ;;
    *) why="not a change or deletion of a regular file" ;;
  esac
  [[ "/$path" != */.github/* ]] || why="under .github"
  if [ -n "$why" ]; then
    echo "::error title=pre-commit-autofix::refusing ${path@Q}: $why"
    bad=1
  fi
done <"$RUNNER_TEMP/index.raw"
[ "$bad" = 0 ] || exit 1
if [ ! -s "$RUNNER_TEMP/index.raw" ]; then
  echo "::error title=pre-commit-autofix::the patch changes nothing"
  exit 1
fi

log="$PATCH.log"
status="$(cat "$PATCH.status")"
export PUSH_URL="https://x-access-token:${PUSH_TOKEN}@github.com/${GH_REPO}.git"
# shellcheck source=../pre-commit-autofix/publish.sh
source "$(dirname "${BASH_SOURCE[0]}")/../pre-commit-autofix/publish.sh"
