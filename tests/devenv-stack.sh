# The stack of a real devenv shell, driven through its `devenv`
# (checks/lib-devenv-run.nix has the shells). Run inside the shell:
#
#   bash tests/devenv-stack.sh {stack,refused,lost,later,optedOut}
#
# bash with errexit, pipefail and nounset; every wait has a deadline.
set -euo pipefail

scenario=$1

fail() {
  echo "FAIL $*" >&2
  for log in "$DEVENV_RUNTIME"/processes/daemon.log "$DEVENV_RUNTIME"/processes/logs/*; do
    [ -s "$log" ] && { echo "--- $log" >&2; tail -n 30 "$log" >&2; }
  done
  exit 1
}
ok() { echo "ok   $*"; }

# until SECONDS COMMAND…
until_() {
  local deadline=$((SECONDS + $1))
  shift
  until "$@"; do
    [ "$SECONDS" -lt "$deadline" ] || return 1
    sleep 0.1
  done
}

phase() { devenv processes status "$1" --json | grep -o '"phase": "[a-z_]*"' | cut -d'"' -f4; }
is() { [ "$(phase "$1")" = "$2" ]; }

# The processes of the stack, by the sleep each is: 7001 db, 7002 console.
alive() {
  local dir
  for dir in /proc/[0-9]*; do
    if tr '\0' ' ' < "$dir/cmdline" 2>/dev/null | grep -q "sleep 700$1\|$2"; then return 0; fi
  done
  return 1
}
nothing_left() { ! alive '[12]' 'http.server 18080' && ! alive x 'daemon-processes'; }

manager() { cat "$DEVENV_RUNTIME/processes/native-manager.pid"; }

case "$scenario" in
  stack)
    # What is upstream's wrapper's still answers.
    devenv version | grep -q '^devenv: [0-9]' || fail "devenv version"
    { devenv help || true; } > help.out 2>&1
    grep -q '^processes ' help.out || fail "help lost what the shim adds"
    if devenv nonsense > nonsense.out 2>&1; then fail "devenv nonsense passed"; fi
    grep -q '^processes ' nonsense.out || fail "an unknown command's usage lost what the shim adds"
    if devenv version | grep -q '^processes '; then fail "devenv version prints the shim's help"; fi
    ok "devenv version, and its help"

    if devenv down 2> err; then fail "down, with nothing running, passed"; fi
    grep -q 'not running' err || fail "down says: $(cat err)"
    ok "down with nothing running says so"

    # A flag devenv does not know is refused, never read as a process: the
    # failure a moved devenv gave (`no such process: -D`) with process-compose.
    if devenv up --nonsense 2> err; then fail "up --nonsense passed"; fi
    grep -q 'unrecognized arguments' err || fail "up --nonsense says: $(cat err)"
    if devenv up nobody 2> err; then fail "up nobody passed"; fi
    grep -q 'no such process: nobody (there are: ' err || fail "up nobody says: $(cat err)"
    nothing_left || fail "a refused start left something running"
    ok "an unknown flag and an unknown process are refused"

    # Detached, by the spelling the callers used with process-compose, and its flag.
    devenv up -D -t=false < /dev/null
    is db ready || fail "up -D returned before its essential process was ready: $(phase db)"
    ok "up -D returns once the essential process is ready"
    devenv processes wait --timeout 60 || fail "wait"
    is web ready || fail "web is $(phase web)"
    is console not_started || fail "console, start.enable = false, is $(phase console)"
    grep -qx 'setup shell env' order || fail "the task did not run, or had no shell environment"
    [ "$(sed -n 1p order)" = 'setup shell env' ] || fail "db started before its task: $(cat order)"
    ! grep -q 'web before db' order || fail "web started before db was ready"
    ok "the task, then db, then web once db is ready; the one that is off is not started"

    first=$(manager)
    devenv up --detach < /dev/null 2> err
    grep -q "Already running (PID $first)" err || fail "a second up says: $(cat err)"
    [ "$(manager)" = "$first" ] || fail "a second up started a second manager"
    [ "$(grep -c '^db ' order)" = 1 ] || fail "a second up started db again"
    ok "a second up joins the first"

    devenv processes logs db > log
    grep -qx 'db out' log && grep -qx 'db err' log || fail "logs db: $(cat log)"
    devenv processes list > list
    grep -Eq '^web +up +ready +0$' list || fail "list: $(cat list)"
    ok "logs and list"

    before=$(grep '^web ' order | tail -n 1)
    devenv processes restart web
    devenv processes wait --timeout 60
    after=$(grep '^web ' order | tail -n 1)
    [ "$before" != "$after" ] || fail "restart web kept the process ($before)"
    devenv processes stop web
    is web stopped || fail "stop web left it $(phase web)"
    is db ready || fail "stop web took db with it"
    devenv processes start web
    until_ 30 is web ready || fail "start web left it $(phase web)"
    devenv up -d console < /dev/null 2> /dev/null
    until_ 30 is console ready || fail "up -d console left it $(phase console)"
    ok "restart, stop and start one; start one that is off"

    devenv down
    nothing_left || fail "down left something running"
    [ ! -e "$DEVENV_RUNTIME/processes/daemon-config.json" ] || fail "the environment is still on disk"
    ok "down stops everything"

    # Some of it, from cold: what `web` needs, and no more.
    rm -f order db-ready
    devenv up -d web < /dev/null 2> /dev/null
    until_ 30 is web ready || fail "up -d web left it $(phase web)"
    is db ready || fail "up -d web did not start db"
    devenv down
    ok "up -d NAME starts it and what it needs"

    # In the foreground: every log, and Ctrl-C stops the stack.
    rm -f db-ready
    devenv up < /dev/null > fg.log 2>&1 &
    pid=$!
    until_ 60 grep -q 'web .*(ready)' fg.log || fail "foreground up: $(cat fg.log)"
    grep -Eq '^db +\| db out' fg.log || fail "no log in the foreground: $(cat fg.log)"
    # A second one only follows: its Ctrl-C leaves the stack alone.
    devenv up < /dev/null > fg2.log 2>&1 &
    second=$!
    until_ 30 grep -q 'db out' fg2.log || fail "a second foreground up: $(cat fg2.log)"
    kill -INT "$second"
    wait "$second" || fail "the second up exited $?"
    is web ready || fail "leaving a followed stack stopped it"
    kill -INT "$pid"
    wait "$pid" || fail "foreground up exited $? on Ctrl-C: $(cat fg.log)"
    nothing_left || fail "Ctrl-C left something running"
    ok "the foreground: logs, Ctrl-C, and following one that runs"

    # The manager killed: said, not hung on; and the next start is clean.
    rm -f db-ready
    devenv up < /dev/null > fg.log 2>&1 &
    pid=$!
    until_ 60 grep -q 'web .*(ready)' fg.log || fail "foreground up: $(cat fg.log)"
    kill -KILL "$(manager)"
    if wait "$pid"; then fail "a killed manager passed for a stop"; fi
    grep -q 'process manager died' fg.log || fail "a killed manager says: $(tail -n 3 fg.log)"
    if devenv processes list 2> /dev/null; then fail "a dead manager was listed"; fi
    rm -f db-ready
    devenv up -d < /dev/null 2> /dev/null || fail "no start after a killed manager"
    devenv processes wait --timeout 60 || fail "wait after a killed manager"
    devenv down
    nothing_left || fail "something is left after a killed manager"
    ok "a killed manager is noticed, and the next start works"
    ;;

  refused)
    touch refuse
    rc=0
    devenv up -d < /dev/null 2> err || rc=$?
    [ "$rc" = 7 ] || fail "a failed check exited $rc: $(cat err)"
    grep -q 'the port is taken' err || fail "a failed check says: $(cat err)"
    grep -qF "before in $DEVENV_ROOT" err || fail "the check ran elsewhere: $(cat err)"
    nothing_left && [ ! -e order ] || fail "something started after a failed check"
    rm refuse
    devenv up -d < /dev/null 2> /dev/null
    touch refuse
    devenv up -d < /dev/null 2> /dev/null || fail "the check ran again for a stack that is up"
    devenv down
    nothing_left || fail "down left something running"
    ok "stack.before stops a cold start, and only that"
    ;;

  lost)
    for how in 'up -d' 'up'; do
      rm -f order db-ready
      rc=0
      # shellcheck disable=SC2086
      devenv $how < /dev/null > out 2>&1 || rc=$?
      [ "$rc" = 1 ] || fail "$how exited $rc: $(cat out)"
      grep -q 'the port went' out || fail "$how does not say why: $(cat out)"
      [ ! -e order ] || ! grep -q '^db ' order || fail "db started without its port"
      nothing_left || fail "$how left something running"
      ok "$how: an essential process that ends takes the stack down, and says why"
    done
    ;;

  later)
    # Whoever started or follows the stack, it goes when `ports` does, and db
    # closes first: it was told to stop once.
    fresh() { rm -f order db-ready lose; }
    unwatched() { ! alive x 'watch-essential'; }
    closed() { nothing_left && [ "$(grep -c '^db closed$' order)" = 1 ]; }

    fresh
    devenv up -d < /dev/null 2> /dev/null
    devenv processes wait --timeout 60 || fail "wait"
    # Stopped or restarted on purpose is not lost.
    devenv processes restart ports
    until_ 30 is ports ready || fail "restart ports left it $(phase ports)"
    devenv processes stop ports
    sleep 3
    is web ready || fail "stopping an essential process by hand took the stack down"
    devenv processes start ports
    until_ 30 is ports ready || fail "start ports left it $(phase ports)"
    ! unwatched || fail "nothing watches a detached stack"
    ok "an essential process stopped or restarted by hand leaves the stack up"

    touch lose
    until_ 30 nothing_left || fail "up -d: the stack outlived its essential process: $(devenv processes list)"
    closed || fail "up -d: db did not close: $(cat order)"
    grep -q 'the port went' "$DEVENV_RUNTIME/processes/daemon.log" || fail "up -d: daemon.log does not say why"
    until_ 10 unwatched || fail "up -d: the watcher outlived the stack"
    ok "up -d: an essential process that ends later takes the stack down, and daemon.log says why"

    # Two that follow it, one of them its owner.
    fresh
    devenv up < /dev/null > fg.log 2>&1 &
    pid=$!
    until_ 60 grep -q 'web .*(ready)' fg.log || fail "foreground up: $(cat fg.log)"
    devenv up < /dev/null > fg2.log 2>&1 &
    second=$!
    until_ 30 grep -q 'web .*(ready)' fg2.log || fail "a second foreground up: $(cat fg2.log)"
    touch lose
    if wait "$pid"; then fail "up: a lost stack exited 0"; fi
    if wait "$second"; then fail "a second up: a lost stack exited 0"; fi
    grep -q 'the port went' fg.log || fail "up does not say why: $(cat fg.log)"
    closed || fail "two followers: db did not close: $(cat order)"
    ok "up, followed twice: the same, and every process still closes"

    # `devenv down` elsewhere is a stop, not a loss.
    fresh
    devenv up < /dev/null > fg.log 2>&1 &
    pid=$!
    until_ 60 grep -q 'web .*(ready)' fg.log || fail "foreground up: $(cat fg.log)"
    devenv down & down=$!
    devenv down || fail "down exited $?"
    wait "$down" || fail "down beside another exited $?"
    wait "$pid" || fail "up exited $? on down: $(tail -n 5 fg.log)"
    grep -q 'The stack was stopped' fg.log || fail "up says on down: $(tail -n 5 fg.log)"
    ! grep -q 'ended (' fg.log || fail "up took down for a loss: $(tail -n 5 fg.log)"
    closed || fail "down twice: db did not close: $(cat order)"
    ok "down, twice at once: up says the stack was stopped, and every process closes"
    ;;

  optedOut)
    ! grep -rq devenv-stack "$(command -v devenv)" || fail "the shim is on a process-compose shell"
    [ -n "${PC_SOCKET_PATH:-}" ] || fail "no process-compose socket"
    ok "a project can keep process-compose, and then has upstream's devenv"
    ;;
esac
