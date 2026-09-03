#!/usr/bin/env bash
# Tests for `proxyctl update`, against a real local git remote.
#
# test/run.sh drives the addon and never calls bin/proxyctl, so it cannot see
# this command at all. These cases build a bare repo, clone it twice, and run
# the real CLI against it. No mocks: the bug this fixes is a git behaviour.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PASS=0; FAIL=0

green() { printf '\033[32m%s\033[0m\n' "$1"; }
red()   { printf '\033[31m%s\033[0m\n' "$1"; }
head_() { printf '\n\033[1m%s\033[0m\n' "$1"; }

check() { # check <name> <expected-substring> <actual>
  if [[ "$3" == *"$2"* ]]; then
    green "  PASS  $1"; PASS=$((PASS+1))
  else
    red   "  FAIL  $1"; red "        want: $2"; red "        got:  $3"; FAIL=$((FAIL+1))
  fi
}

nocheck() { # nocheck <name> <forbidden-substring> <actual>
  if [[ "$3" != *"$2"* ]]; then
    green "  PASS  $1"; PASS=$((PASS+1))
  else
    red   "  FAIL  $1"; red "        must not contain: $2"; FAIL=$((FAIL+1))
  fi
}

# ------------------------------------------------------------------ isolation
# HOME is redirected too. regenerate_skill() writes to ~/.claude/skills, and a
# test run must never touch a contributor's real installed skill.
WORK="$(mktemp -d)"
export HOME="$WORK/home"
export GIT_CONFIG_GLOBAL="$WORK/gitconfig"
export GIT_CONFIG_NOSYSTEM=1
mkdir -p "$HOME"
git config --global user.email "test@dev-proxy.local"
git config --global user.name  "dev-proxy test"
git config --global init.defaultBranch main
cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT

ORIGIN="$WORK/origin.git"
SEED="$WORK/seed"     # stands in for whoever pushes to main
APP="$WORK/app"       # stands in for a user's install

git init -q --bare "$ORIGIN"

# The seed carries the working-tree bin/proxyctl, not the committed one, so the
# tests exercise the code under review.
mkdir -p "$SEED"
for d in bin addon rules skill webui; do cp -R "$ROOT/$d" "$SEED/"; done
cp "$ROOT/install.sh" "$ROOT/config.example.json" "$SEED/"
mkdir -p "$SEED/docs" && echo "seed manual" > "$SEED/docs/manual.md"
git -C "$SEED" init -q
git -C "$SEED" add -A
git -C "$SEED" commit -qm "seed"
git -C "$SEED" remote add origin "$ORIGIN"
git -C "$SEED" push -qu origin main

git clone -q "$ORIGIN" "$APP"
PC="$APP/bin/proxyctl"

# push_upstream <file> <content>
push_upstream() {
  printf '%s\n' "$2" > "$SEED/$1"
  git -C "$SEED" add -A
  git -C "$SEED" commit -qm "change $1"
  git -C "$SEED" push -q origin main
}

fail_class() { # read the recorded class from the stamp
  python3 - "$APP/var/update_check.json" <<'PY' 2>/dev/null
import json, sys
try:
    print(json.load(open(sys.argv[1])).get("update_fail", ""))
except Exception:
    print("")
PY
}

local_rules() { cat "$APP/rules/rules.json"; }

# ============================================================== 1. the bug
# `git pull --ff-only` aborts only when an incoming commit touches a file that
# is locally dirty. rules/rules.json is dirty on every real install, so any
# upstream commit that touches it breaks every one of them at once. That is the
# case this suite exists for.
head_ "1. an upstream change to a dirty rules.json no longer blocks the update"
printf '{"capture":{},"rules":[{"id":"my_local_mock","enabled":true}]}\n' > "$APP/rules/rules.json"
push_upstream "rules/rules.json" '{"capture":{"max_body_kb":2048},"rules":[]}'
OUT="$($PC update 2>&1)"
check "update succeeds"                   "dev-proxy is at"               "$OUT"
check "it says the rules were kept"       "kept your local"               "$OUT"
check "the local rule survived"           "my_local_mock"                 "$(local_rules)"
check "it warns that upstream changed it" "also changed rules/rules.json" "$OUT"
check "the upstream copy is saved"        "max_body_kb"                   "$(cat "$APP/var/rules.upstream.json" 2>&1)"
check "the failure class is none"         "none"                          "$(fail_class)"
nocheck "no torn temp file is left"       "rules.json.tmp"                "$(ls "$APP/rules")"

# ============================== 2. a dirty rules.json plus an unrelated change
head_ "2. a dirty rules.json survives an unrelated upstream change"
printf '{"capture":{},"rules":[{"id":"my_local_mock","enabled":true}]}\n' > "$APP/rules/rules.json"
push_upstream "docs/manual.md" "manual v2"
OUT="$($PC update 2>&1)"
check "update succeeds"                "dev-proxy is at" "$OUT"
check "the local rule survived"        "my_local_mock"   "$(local_rules)"
check "the upstream commit landed"     "manual v2"       "$(cat "$APP/docs/manual.md")"
nocheck "it does not warn needlessly"  "also changed"    "$OUT"

# ====================================================== 3. another dirty file
head_ "3. another dirty tracked file is refused, by name"
echo "my local edit" > "$APP/docs/manual.md"
push_upstream "docs/manual.md" "manual v3"
OUT="$($PC update 2>&1)"
check "it refuses"                     "would overwrite them" "$OUT"
check "it names the file"              "docs/manual.md"       "$OUT"
check "it offers the way out"          "--stash"              "$OUT"
check "the class is dirty_tree"        "dirty_tree"           "$(fail_class)"
check "the local edit is untouched"    "my local edit"        "$(cat "$APP/docs/manual.md")"

head_ "3b. status reports the last failure"
OUT="$($PC status 2>&1)"
check "status surfaces it"             "last \`proxyctl update\` failed: dirty_tree" "$OUT"

# =========================================== 4a. --stash, no clash with the pull
head_ "4a. --stash puts an unrelated change back"
git -C "$APP" checkout -q -- docs/manual.md
push_upstream "docs/notes.md" "notes v1"      # a second file to edit locally
$PC update >/dev/null 2>&1
echo "my note edit" > "$APP/docs/notes.md"
push_upstream "docs/manual.md" "manual v3b"   # the pull touches a different file
OUT="$($PC update --stash 2>&1)"
check "update succeeds"                "dev-proxy is at"           "$OUT"
check "it restored the change"         "restored your other local" "$OUT"
check "the edit came back"             "my note edit"              "$(cat "$APP/docs/notes.md")"
git -C "$APP" checkout -q -- docs/notes.md

# ================================= 4b. --stash, the pull touches the same file
head_ "4b. --stash keeps the work and leaves a clean tree when it clashes"
echo "my local edit" > "$APP/docs/manual.md"
push_upstream "docs/manual.md" "manual v3c"
OUT="$($PC update --stash 2>&1)"
check "update still succeeds"          "dev-proxy is at"      "$OUT"
check "it says the work is stashed"    "stay in the stash"    "$OUT"
check "it names the clashing file"     "docs/manual.md"       "$OUT"
check "the merged version is in place" "manual v3c"           "$(cat "$APP/docs/manual.md")"
check "the tree has no conflict"       "clean" \
  "$(git -C "$APP" diff --name-only --diff-filter=U | grep -q . && echo conflicted || echo clean)"
check "the work is recoverable"        "my local edit"        "$(git -C "$APP" stash show -p 2>&1)"
git -C "$APP" stash drop -q

# ============================================== 5. an untracked file is fine
head_ "5. an untracked file does not block an update"
echo "scratch" > "$APP/notes.txt"
push_upstream "docs/manual.md" "manual v4"
OUT="$($PC update 2>&1)"
check "update succeeds"                "dev-proxy is at" "$OUT"
check "the untracked file survives"    "scratch"         "$(cat "$APP/notes.txt")"
rm -f "$APP/notes.txt"

# ============================================================ 6. up to date
head_ "6. an install that is already current says so"
OUT="$($PC update 2>&1)"
check "it reports no work"             "already at"  "$OUT"
check "the class is none"              "none"        "$(fail_class)"

# ============================================================= 7. diverged
head_ "7. a local commit ahead of the remote is reported as diverged"
echo "local work" > "$APP/docs/manual.md"
git -C "$APP" commit -q -am "local commit"
push_upstream "docs/manual.md" "manual v5"
OUT="$($PC update 2>&1)"
check "it refuses"                     "cannot fast-forward" "$OUT"
check "the class is diverged"          "diverged"            "$(fail_class)"
git -C "$APP" reset -q --hard origin/main

# ========================================================== 8. no upstream
head_ "8. a detached HEAD is reported as no_upstream"
git -C "$APP" checkout -q --detach HEAD
OUT="$($PC update 2>&1)"
check "it names the state"             "detached HEAD"  "$OUT"
check "it says what to run"            "git checkout main" "$OUT"
check "the class is no_upstream"       "no_upstream"    "$(fail_class)"
git -C "$APP" checkout -q main

# ============================================================== 9. network
head_ "9. an unreachable remote is reported as network"
git -C "$APP" remote set-url origin "$WORK/does-not-exist.git"
OUT="$($PC update 2>&1)"
check "it says it cannot reach"        "cannot reach origin" "$OUT"
check "the class is network"           "network"             "$(fail_class)"
git -C "$APP" remote set-url origin "$ORIGIN"

# =============================================================== 10. no git
head_ "10. a tarball install is reported as no_git"
cp -R "$APP" "$WORK/nogit"
rm -rf "$WORK/nogit/.git" "$WORK/nogit/var"
OUT="$("$WORK/nogit/bin/proxyctl" update 2>&1)"
check "it says it is not a clone"      "not a git clone" "$OUT"
check "the class is no_git"            "no_git"          "$(python3 -c "
import json
try: print(json.load(open('$WORK/nogit/var/update_check.json')).get('update_fail',''))
except Exception: print('')")"

# =================================================================== report
printf '\n'
if [[ $FAIL -eq 0 ]]; then
  green "$PASS passed, 0 failed"
else
  red   "$PASS passed, $FAIL failed"
fi
[[ $FAIL -eq 0 ]]
