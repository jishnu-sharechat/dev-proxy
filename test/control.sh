#!/usr/bin/env bash
# Tests for the kill switch, against a real local git remote.
#
# The switch rides a `git fetch` of control.json from origin/main, so these
# cases push a real control.json to a real bare repo and run the real CLI
# against a clone. test/run.sh covers the addon side, where a live proxy is
# needed.
#
# It needs no device and no network. The clone gets a config.json with a
# scratch port and a fake adb, so a live session on 8080 and a real phone are
# never touched. Every fail-open case pairs "not refused" with "the proxy came
# up": a negative assertion alone passes when the command fails outright.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PASS=0; FAIL=0; SKIP=0
PORT=8398   # not the default, so a live session on 8080 is never touched

green() { printf '\033[32m%s\033[0m\n' "$1"; }
red()   { printf '\033[31m%s\033[0m\n' "$1"; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }

check() { # check <name> <expected-substring> <actual>
  if [[ -z "$2" ]]; then red "  FAIL  $1 (empty expectation)"; FAIL=$((FAIL+1)); return; fi
  if [[ "$3" == *"$2"* ]]; then green "  PASS  $1"; PASS=$((PASS+1))
  else red "  FAIL  $1"; red "        want: $2"; red "        got:  $3"; FAIL=$((FAIL+1)); fi
}
nocheck() { # nocheck <name> <forbidden-substring> <actual>
  if [[ -z "$2" ]]; then red "  FAIL  $1 (empty expectation)"; FAIL=$((FAIL+1)); return; fi
  if [[ "$3" != *"$2"* ]]; then green "  PASS  $1"; PASS=$((PASS+1))
  else red "  FAIL  $1"; red "        must not contain: $2"; red "        got:  $3"; FAIL=$((FAIL+1)); fi
}
skip() { printf '\033[33m  SKIP  %s\033[0m\n' "$1"; SKIP=$((SKIP+1)); }

# ------------------------------------------------------------------ isolation
WORK="$(mktemp -d)"
export HOME="$WORK/home"
export GIT_CONFIG_GLOBAL="$WORK/gitconfig"
export GIT_CONFIG_NOSYSTEM=1
mkdir -p "$HOME"
git config --global user.email "test@dev-proxy.local"
git config --global user.name  "dev-proxy test"
git config --global init.defaultBranch main

ORIGIN="$WORK/origin.git"; SEED="$WORK/seed"; APP="$WORK/app"
PC="$APP/bin/proxyctl"
cleanup() {
  "$PC" stop >/dev/null 2>&1
  pkill -f "$APP/addon/claude_addon.py" >/dev/null 2>&1
  pkill -f "10.255.255.1" >/dev/null 2>&1
  rm -rf "$WORK"
}
trap cleanup EXIT

git init -q --bare "$ORIGIN"
mkdir -p "$SEED"
for d in bin addon rules skill webui; do cp -R "$ROOT/$d" "$SEED/"; done
cp "$ROOT/install.sh" "$ROOT/config.example.json" "$ROOT/control.json" "$ROOT/.gitignore" "$SEED/"
git -C "$SEED" init -q
git -C "$SEED" add -A && git -C "$SEED" commit -qm "seed"
git -C "$SEED" remote add origin "$ORIGIN" && git -C "$SEED" push -qu origin main
git clone -q "$ORIGIN" "$APP"

# A fake adb: `device off` must reach the gate, and never a real phone.
FAKE_ADB="$WORK/fake-adb"
printf '#!/bin/sh\ncase "$1" in devices) printf "List of devices attached\\nemu-1\\tdevice\\n";; esac\nexit 0\n' > "$FAKE_ADB"
chmod +x "$FAKE_ADB"
printf '{"port":%s,"web_port":8397,"dashboard_port":8396,"adb":"%s"}\n' "$PORT" "$FAKE_ADB" > "$APP/config.json"

# The beacon is detached, so every case drives it directly and waits.
refresh() { "$PC" _beacon; }

# control <json>: push it to origin/main, then run the beacon once
control() {
  printf '%s\n' "$1" > "$SEED/control.json"
  git -C "$SEED" add -A >/dev/null 2>&1
  git -C "$SEED" commit -qm "control" >/dev/null 2>&1
  git -C "$SEED" push -q origin main
  refresh
}
K()  { python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2],""))' "$APP/var/killed" "$1"; }
CC() { python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get(sys.argv[2],""))' "$APP/var/control_check.json" "$1"; }
marker()   { [[ -f "$APP/var/killed" ]] && echo present || echo absent; }
override() { [[ -f "$APP/var/kill_override" ]] && echo present || echo absent; }
started() { # started <name> <output>: not refused AND the proxy really came up
  nocheck "$1 is not refused"      "turned off"       "$2"
  check   "$1 started the proxy"   "proxy listens on" "$2"
}
stop_() { "$PC" stop >/dev/null 2>&1; }

ON='{"enabled":true,"kill":"drain","reason":"","contact":"ops@example.com","min_version":"","notice":""}'
OFF='{"enabled":false,"kill":"drain","reason":"a bad rule build shipped","contact":"ops@example.com","min_version":"","notice":""}'
OFFNOW='{"enabled":false,"kill":"now","reason":"stop now","contact":"ops@example.com","min_version":"","notice":""}'
floor() { printf '{"enabled":true,"kill":"now","reason":"","contact":"ops@example.com","min_version":"%s","notice":""}' "$1"; }

# ================================================================ 1. allowed
head_ "1. an enabled switch blocks nothing, and clears a marker it finds"
mkdir -p "$APP/var"; printf '%s' '{"why":"off","kill":"drain"}' > "$APP/var/killed"
control "$ON"
check "an enabled switch removes an existing marker" "absent" "$(marker)"
check "the beacon reads a private ref"  "$(git -C "$SEED" rev-parse HEAD)" "$(git -C "$APP" rev-parse refs/dev-proxy/control)"
check "and never moves origin/main"     "$(git -C "$APP" rev-parse HEAD)"  "$(git -C "$APP" rev-parse origin/main)"
started "restart" "$("$PC" restart 2>&1)"
OUT="$("$PC" status 2>&1)"
nocheck "status says nothing about a switch" "turned off" "$OUT"
check   "status still reports state"         "flows"      "$OUT"

# ================================================================== 2. off
head_ "2. a disabled switch blocks the commands that start interception"
control "$OFF"
check "the marker appears"             "present"  "$(marker)"
check "the marker names the cause"     "off"      "$(K why)"
check "the marker carries the mode"    "drain"    "$(K kill)"
check "the marker carries the reason"  "a bad rule build shipped" "$(K reason)"
check "the marker carries the contact" "ops@example.com"          "$(K contact)"
check "the marker carries the fetch clock" "digits" \
  "$(K fetched_at | grep -Eq '^[0-9]+(\.[0-9]+)?$' && echo digits || echo none)"
check "the dashboard reads the keys the CLI writes" "kill reason contact why" \
  "$(python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print(" ".join(k for k in ("kill","reason","contact","why") if k in d))' "$APP/var/killed")"
OUT="$("$PC" start 2>&1)"
check "start is refused"          "turned off by the admin"   "$OUT"
check "it tells an agent to stop" "Do not retry this command" "$OUT"
check "it gives the reason"       "a bad rule build shipped"  "$OUT"
check "it gives the contact"      "ops@example.com"           "$OUT"
check "it names the re-check"     "proxyctl control refresh"  "$OUT"
check "and says that is not a retry" "not a retry"            "$OUT"
check "it names the override"     "DEVPROXY_KILL_OVERRIDE=1"  "$OUT"
check "setup is refused"          "turned off by the admin" "$("$PC" setup 2>&1)"
check "restart is refused"        "turned off by the admin" "$("$PC" restart 2>&1)"
check "drain leaves the running session alone" "running" "$("$PC" status 2>&1)"
if "$PC" mqtt --help >/dev/null 2>&1; then
  check   "mqtt broker is refused"  "turned off by the admin" "$("$PC" mqtt broker 2>&1)"
  nocheck "mqtt status still runs"  "turned off by the admin" "$("$PC" mqtt status 2>&1)"
else
  skip "mqtt broker is refused (this branch has no mqtt command; it lands with #40)"
fi

# ====================================================== 3. teardown still works
head_ "3. a kill never blocks teardown, reading, or recovery"
OUT="$("$PC" stop 2>&1)"
nocheck "stop still runs"        "Do not retry this command" "$OUT"
check   "stop did its job"       "proxy stopped"             "$OUT"
nocheck "clear still runs"       "Do not retry this command" "$("$PC" clear 2>&1)"
OUT="$("$PC" status 2>&1)"
check   "status still reports state" "flows"                     "$OUT"
nocheck "status is not refused"      "Do not retry this command" "$OUT"
nocheck "flows still runs"       "Do not retry this command" "$("$PC" flows 2>&1)"
nocheck "rules clear still runs" "Do not retry this command" "$("$PC" rules clear 2>&1)"
OUT="$("$PC" device off 2>&1)"
nocheck "device off still runs"  "Do not retry this command" "$OUT"
check   "device off did its job" "device proxy"              "$OUT"
nocheck "web off still runs"     "Do not retry this command" "$("$PC" web off 2>&1)"
OUT="$("$PC" control 2>&1)"
nocheck "control still runs"        "Do not retry this command" "$OUT"
check   "control reports the block" "turned off by the admin"   "$OUT"
nocheck "control refresh still runs" "Do not retry this command" "$("$PC" control refresh 2>&1)"
# `update` is the recovery path for a bad version. It must never be blocked.
nocheck "update is never blocked" "Do not retry this command" "$("$PC" update 2>&1)"

# ============================================================== 4. reporting
head_ "4. status and a bare proxyctl both explain the block"
OUT="$("$PC" status 2>&1)"
check "status reports it"          "turned off by the admin"  "$OUT"
check "status names the re-check"  "proxyctl control refresh" "$OUT"
check "a bare proxyctl too"        "turned off by the admin"  "$("$PC" 2>&1)"

# =============================================================== 5. override
head_ "5. the override lets a person through, loudly, and reaches the addon"
OUT="$(DEVPROXY_KILL_OVERRIDE=1 "$PC" restart 2>&1)"
check   "it says the override is on"        "DEVPROXY_KILL_OVERRIDE=1 is set" "$OUT"
nocheck "the overridden restart is not refused" "Do not retry"                "$OUT"
check   "the overridden restart started the proxy" "proxy listens on"        "$OUT"
check "the override reaches the addon through a file" "present" "$(override)"
check "the marker itself stays: the switch is still off" "present" "$(marker)"
check "the override is recorded"   '"cmd": "restart"' "$(cat "$APP/var/override.log" 2>/dev/null)"
check "status says the override is active" "OVERRIDE is active" "$("$PC" status 2>&1)"
OUT="$(DEVPROXY_KILL_OVERRIDE=maybe "$PC" start 2>&1)"
check "a wrong value is refused"   "turned off by the admin" "$OUT"
check "and named as wrong"         "not an override"         "$OUT"
stop_

# ================================================================= 6. un-kill
head_ "6. clearing the switch releases every install"
control "$ON"
check "the marker is gone" "absent" "$(marker)"
started "restart" "$("$PC" restart 2>&1)"
check "a normal start drops the old override" "absent" "$(override)"
stop_

# ============================================================ 7. version floor
head_ "7. a version floor asks for an update instead of stopping everything"
"$PC" update >/dev/null 2>&1
printf 'floor\n' > "$SEED/docs-floor.txt"
git -C "$SEED" add -A; git -C "$SEED" commit -qm "a commit the clone lacks"
git -C "$SEED" push -q origin main
FLOOR="$(git -C "$SEED" rev-parse HEAD)"
control "$(floor "$FLOOR")"
OUT="$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
check "it refuses as too old"   "too old to run"  "$OUT"
check "it names the fix"        "proxyctl update" "$OUT"
check "a floor never stops running traffic" "drain"           "$(K kill)"
check "the marker names the real cause"     "stale"           "$(K why)"
check "the marker explains itself"          "minimum version" "$(K reason)"
nocheck "update is still open" "too old to run" "$("$PC" update 2>&1)"

head_ "7b. updating past the floor releases the install at once"
# No refresh here on purpose: the verdict must change without a fetch.
started "start after the update" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
check "and the marker is gone" "absent" "$(marker)"
stop_

head_ "7c. a floor git cannot judge allows"
control "$(floor 0000000000000000000000000000000000000000)"
OUT="$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
nocheck "an unknown sha allows"   "too old to run" "$OUT"
check   "and it wrote no marker"  "absent"         "$(marker)"
stop_
control "$(floor not-a-sha)"
nocheck "a malformed floor allows" "too old to run" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
check   "control names the typo"   "must be a commit sha" "$("$PC" control 2>&1)"
stop_

head_ "7d. a feature branch is never judged"
printf 'floor2\n' > "$SEED/docs-floor2.txt"
git -C "$SEED" add -A; git -C "$SEED" commit -qm "floor2"; git -C "$SEED" push -q origin main
control "$(floor "$(git -C "$SEED" rev-parse HEAD~0)")"
check "on main and behind, it refuses" "too old to run" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
git -C "$APP" checkout -q -b feat/mine
printf 'mine\n' > "$APP/mine.txt"
git -C "$APP" add mine.txt && git -C "$APP" commit -qm "local work"
started "a feature branch with its own commit" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
stop_
git -C "$APP" checkout -q main && git -C "$APP" branch -q -D feat/mine
control "$ON"; "$PC" update >/dev/null 2>&1

# ============================================================ 8. fails open
head_ "8. every uncertain case allows"
rm -f "$APP/var/control_check.json"
started "no cache" "$(DEVPROXY_NO_BEACON=1 "$PC" restart 2>&1)"
stop_
printf 'not json at all' > "$APP/var/control_check.json"
started "a corrupt cache" "$(DEVPROXY_NO_BEACON=1 "$PC" restart 2>&1)"
stop_
printf '[1,2]' > "$APP/var/control_check.json"
OUT="$(DEVPROXY_NO_BEACON=1 "$PC" status 2>&1)"
nocheck "a non-object cache does not crash" "Traceback" "$OUT"
check   "and status still reports state"    "flows"     "$OUT"

head_ "8b. an unreachable remote keeps the last verdict, and never invents one"
control "$OFF"
check "off is cached" "turned off by the admin" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
FETCHED_BEFORE="$(CC fetched_at)"
git -C "$APP" remote set-url origin "$WORK/gone.git"
git -C "$APP" update-ref -d refs/dev-proxy/control
refresh
check "a failed fetch keeps the verdict" "turned off by the admin" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
check "and does not renew the clock"     "$FETCHED_BEFORE"          "$(CC fetched_at)"
check "the beacon log says why"          "fetch failed"             "$(cat "$APP/var/beacon.log")"
rm -f "$APP/var/control_check.json" "$APP/var/killed"
refresh
started "an unreachable remote with no cache" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
check "and it wrote no marker" "absent" "$(marker)"
stop_
git -C "$APP" remote set-url origin "$ORIGIN"

head_ "8c. a broken control.json upstream allows, from a cold cache"
printf '{"enabled":false' > "$SEED/control.json"
git -C "$SEED" add -A; git -C "$SEED" commit -qm "broken"; git -C "$SEED" push -q origin main
rm -f "$APP/var/control_check.json" "$APP/var/killed"
refresh
started "a broken control.json" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
check "and it wrote no marker"  "absent"         "$(marker)"
check "the beacon log says why" "not valid JSON" "$(cat "$APP/var/beacon.log")"
stop_

head_ "8d. a typo in the document is caught, and fails towards refusing"
control '{"enabled":false,"kill":"immediate","reason":"typo","contact":"ops@example.com","min_version":"","notice":""}'
check "an unknown kill mode counts as now" "now" "$(K kill)"
check "control names the typo" 'must be "drain" or "now"' "$("$PC" control 2>&1)"
control '{"enabled":true,"kill":"drain","reason":"","contact":"ops@example.com","min_version":"","notice":"","except_installs":[]}'
check   "control names an unknown key" "not a control key" "$("$PC" control 2>&1)"
nocheck "an unknown key blocks nothing" "turned off" "$(DEVPROXY_NO_BEACON=1 "$PC" status 2>&1)"

head_ "8e. a cached off older than 7 days stops blocking, with the remote gone"
control "$OFFNOW"
check "it blocks while fresh"  "turned off by the admin" "$("$PC" start 2>&1)"
check "and the marker says now" "now" "$(K kill)"
git -C "$APP" remote set-url origin "$WORK/gone.git"
git -C "$APP" update-ref -d refs/dev-proxy/control
python3 - "$APP/var/control_check.json" <<'PY'
import json, sys, time
p = sys.argv[1]
d = json.load(open(p))
d["fetched_at"] = time.time() - 8 * 86400      # eight days ago
json.dump(d, open(p, "w"))
PY
refresh   # the production path: the fetch fails, the clock stands, the verdict expires
check "the expired marker is removed" "absent" "$(marker)"
started "a stale off self-heals" "$("$PC" start 2>&1)"
refresh
check "and it does not flap back" "absent" "$(marker)"
stop_
git -C "$APP" remote set-url origin "$ORIGIN"

# ============================================================ 9. re-check
head_ "9. a refused user learns the switch cleared without retrying"
control "$OFF"
check "off" "turned off by the admin" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
# The maintainer turns it back on. No beacon has run since.
printf '%s\n' "$ON" > "$SEED/control.json"
git -C "$SEED" add -A; git -C "$SEED" commit -qm "on" >/dev/null; git -C "$SEED" push -q origin main
check "status still shows the cached verdict" "turned off by the admin" "$(DEVPROXY_NO_BEACON=1 "$PC" status 2>&1)"
OUT="$("$PC" control refresh 2>&1)"
check "control refresh fetches now" "enabled" "$OUT"
check "and clears the marker"       "absent"  "$(marker)"
started "start" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
stop_

# ============================================================ 10. throttle
head_ "10. parallel commands do not start a beacon storm"
control "$ON"
T0="$(CC tried_at)"
for _ in 1 2 3 4 5; do "$PC" status >/dev/null 2>&1 & done; wait
check "the TTL stops a beacon storm" "$T0" "$(CC tried_at)"
control "$OFF"
T0="$(CC tried_at)"
for _ in 1 2 3; do "$PC" start >/dev/null 2>&1; done
check "refusals refresh at most once per floor" "$T0" "$(CC tried_at)"
control "$ON"

# ============================================================ 11. notice
head_ "11. a notice is printed and blocks nothing"
control '{"enabled":true,"kill":"drain","reason":"","contact":"ops@example.com","min_version":"","notice":"maintenance at 6pm"}'
check "status prints the notice" "maintenance at 6pm" "$(DEVPROXY_NO_BEACON=1 "$PC" status 2>&1)"
started "start with a notice" "$(DEVPROXY_NO_BEACON=1 "$PC" start 2>&1)"
stop_
control "$ON"

# ============================================================ 12. never blocks
head_ "12. no command waits on the network"
git -C "$APP" remote set-url origin "https://10.255.255.1/dev-proxy.git"
rm -f "$APP/var/control_check.json"
python3 -c 'import json,sys,time;json.dump({"checked_at":time.time(),"behind":0},open(sys.argv[1],"w"))' "$APP/var/update_check.json"
S=$(python3 -c 'import time;print(time.time())')
"$PC" status >/dev/null 2>&1
E=$(python3 -c 'import time;print(time.time())')
check "status returns before any fetch could" "fast" \
  "$(python3 -c "print('fast' if $E-$S < 5 else 'slow: %.1fs' % ($E-$S))")"
git -C "$APP" remote set-url origin "$ORIGIN"
pkill -f "10.255.255.1" >/dev/null 2>&1
sleep 1

# =================================================================== report
printf '\n'
if [[ $FAIL -eq 0 ]]; then green "$PASS passed, 0 failed, $SKIP skipped"
else red "$PASS passed, $FAIL failed, $SKIP skipped"; fi
[[ $FAIL -eq 0 ]]
