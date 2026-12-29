# shellcheck shell=bash
# Commits what is staged, pushes it to the pull request's branch, dispatches DISPATCH and
# writes the comment's body. Sourced by autofix.sh and ../pre-commit-autofix-push/apply.sh,
# with `status` (0 when the hooks passed after their fixes) and `log` (their last output) set.
# PUSH_URL is where to push; empty means `origin`, with the checkout's credentials.
# shellcheck disable=SC2154 # the sourcing script sets status and log

mapfile -t files < <(git diff --cached --name-only)
git -c user.name="github-actions[bot]" \
  -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
  commit --quiet --no-verify -m "$COMMIT_MESSAGE" \
  -m "The hooks in .pre-commit-config.yaml, and the workflow's fixers, rewrote these files on the pull request's head. Pushed by the pre-commit-autofix action ($RUN_URL)."
sha="$(git rev-parse HEAD)"

# Fully qualified, from a detached head. A push that is not a fast-forward is refused,
# which is right: the branch moved while the hooks ran, and the run for its new head
# fixes that one.
if ! git push --quiet "${PUSH_URL:-origin}" "HEAD:refs/heads/$BRANCH"; then
  echo "::notice title=pre-commit-autofix::$BRANCH moved while the hooks ran, or the push was refused (does the checkout keep its credentials, and does the job have contents: write?); nothing was pushed"
  exit 0
fi
echo "sha=$sha" >>"$GITHUB_OUTPUT"
echo "Pushed $sha to $BRANCH."

dispatched=()
failed=()
while IFS= read -r line; do
  [ -n "${line// /}" ] || continue
  read -ra args <<<"$line"
  if gh workflow run "${args[@]}" --repo "$GH_REPO" --ref "$BRANCH"; then
    dispatched+=("${args[0]}")
  else
    echo "::warning title=pre-commit-autofix::could not dispatch ${args[0]} on $BRANCH"
    failed+=("${args[0]}")
  fi
done <<<"$DISPATCH"

short="${sha:0:7}"
{
  echo "### pre-commit fixes pushed"
  echo
  echo "The pre-commit hooks and fixers rewrote ${#files[@]} file(s) on this branch, and $short commits what they changed:"
  echo
  for f in "${files[@]}"; do
    echo "- \`$f\`"
  done
  echo
  echo "**Pull before you push again** (\`git pull --rebase\`), or your next push will be refused."
  echo "To have your own commits run the hooks first, run \`prek install\` once in your clone."
  echo
  if [ "$status" -ne 0 ]; then
    echo "Some hooks still fail after their fixes, and what they report needs a person:"
    echo
    echo "<details><summary>The last hook run</summary>"
    echo
    echo '````text'
    tail -n 80 "$log"
    echo '````'
    echo
    echo "</details>"
    echo
  fi
  if [ "${#dispatched[@]}" -gt 0 ]; then
    list="$(printf '%s, ' "${dispatched[@]}")"
    echo "A push made with \`GITHUB_TOKEN\` starts no workflow, so this run dispatched ${list%, } on $short."
  fi
  if [ "${#failed[@]}" -gt 0 ]; then
    list="$(printf '%s, ' "${failed[@]}")"
    echo "It could not dispatch ${list%, }: run them from the Actions tab on this branch, or push an empty commit."
  fi
  echo
  echo "_From [this run]($RUN_URL)._"
} >"$RUNNER_TEMP/pre-commit-autofix.md"
