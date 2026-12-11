#!/usr/bin/env bash
# Integration tests. Drives a real proxy against a real local server.
#
# No mocks: mitmproxy's flow objects are more work to fake than to run, and the
# bugs worth catching here (buffering, file races, content-length, TLS) only
# happen for real.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROXYCTL="$ROOT/bin/proxyctl"
PORT=8399          # not the default, so we never touch a real session
SRV_PORT=9399
PASS=0; FAIL=0

green() { printf '\033[32m%s\033[0m\n' "$1"; }
red()   { printf '\033[31m%s\033[0m\n' "$1"; }

check() { # check <name> <expected-substring> <actual>
  if [[ "$3" == *"$2"* ]]; then
    green "  PASS  $1"; PASS=$((PASS+1))
  else
    red   "  FAIL  $1"; red "        want: $2"; red "        got:  $3"; FAIL=$((FAIL+1))
  fi
}

# ------------------------------------------------------------------ isolation
# Use a scratch DEVPROXY_HOME so a contributor's real flows and rules are
# never touched by a test run.
WORK="$(mktemp -d)"
mkdir -p "$WORK/rules" "$WORK/var/bodies" "$WORK/maps"
export DEVPROXY_HOME="$WORK"

cleanup() {
  [[ -n "${SRV_PID:-}" ]] && kill "$SRV_PID" 2>/dev/null
  [[ -n "${MITM_PID:-}" ]] && kill "$MITM_PID" 2>/dev/null
  rm -rf "$WORK"
}
trap cleanup EXIT

rules() { printf '%s' "$1" > "$WORK/rules/rules.json.tmp"; mv "$WORK/rules/rules.json.tmp" "$WORK/rules/rules.json"; }
p()     { curl -s -x "http://127.0.0.1:$PORT" "$@"; }

# ------------------------------------------------------------------ protobuf
# A small schema and one encoded sample. The test server answers with the
# sample on /pb, so the protobuf cases run against real protobuf bytes.
mkdir -p "$WORK/proto" "$WORK/protos"
cat > "$WORK/protos/feed.proto" <<'PROTO'
syntax = "proto3";
package test.api;
enum Kind { KIND_UNKNOWN = 0; VIDEO = 1; }
message Author { string handle = 1; int64 followers = 2; }
message Post {
  string id = 1;
  Kind kind = 2;
  Author author = 3;
  repeated int32 scores = 4;
  map<string, string> meta = 5;
}
message FeedResponse {
  repeated Post posts = 1;
  bool newFeed = 2;      // false in the sample, so it is absent on the wire
  string cursor = 3;
  optional int32 total = 4;
}
PROTO
PB_SAMPLE='{"posts":[{"id":"p1","kind":"VIDEO","author":{"handle":"amy","followers":5000000000},"scores":[1,-2,300],"meta":{"k":"v"}}],"cursor":"c1"}'
python3 - "$ROOT" "$WORK" "$PB_SAMPLE" <<'PY' || { red "cannot build the protobuf test schema"; exit 1; }
import json, pathlib, sys
sys.path.insert(0, sys.argv[1] + "/addon")
import dp_proto
work = pathlib.Path(sys.argv[2])
data = dp_proto.compile_dirs([work / "protos"])
(work / "proto" / "schema.json").write_text(json.dumps(data))
schema = dp_proto.Schema(data)
(work / "sample.pb").write_bytes(schema.encode("test.api.FeedResponse", json.loads(sys.argv[3])))
PY
# pbdec: protobuf on stdin -> compact JSON, decoded as test.api.FeedResponse.
pbdec() {
  python3 -c "
import json, sys
sys.path.insert(0, '$ROOT/addon')
import dp_proto
s = dp_proto.Schema.load('$WORK/proto/schema.json')
try:
    print(json.dumps(s.decode('test.api.FeedResponse', sys.stdin.buffer.read(), strict=True)))
except dp_proto.ProtoError as exc:
    print('DECODE FAILED:', exc)"
}

# --------------------------------------------------------------- test server
python3 - "$SRV_PORT" "$WORK/sample.pb" <<'PY' &
import gzip, json, sys, http.server
PB = open(sys.argv[2], "rb").read()
BODY = {"ok": True, "data": {"experiments": {"newFeed": False}, "items": [{"id": 1}]}}
class H(http.server.BaseHTTPRequestHandler):
    def go(self):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        if self.path.startswith("/badbytes"):
            # Invalid UTF-8 in a "textual" content type. The recorder must
            # survive this (issue #16).
            b = b'{"msg": "\xd0\x28 not utf-8"}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(b)))
            self.end_headers(); self.wfile.write(b)
            return
        if self.path.startswith("/pb"):
            # /pb answers protobuf. /pbgz answers the same bytes with gzip.
            gz = self.path.startswith("/pbgz")
            b = gzip.compress(PB) if gz else PB
            self.send_response(200)
            self.send_header("content-type", "application/x-protobuf")
            if gz:
                self.send_header("content-encoding", "gzip")
            self.send_header("content-length", str(len(b)))
            self.end_headers(); self.wfile.write(b)
            return
        out = json.loads(json.dumps(BODY))
        out.update(path=self.path, got=raw.decode(errors="replace"),
                   seen=self.headers.get("x-injected", ""))
        b = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b)))
        self.send_header("x-origin", "real")
        self.end_headers(); self.wfile.write(b)
    do_GET = do_POST = go
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
PY
SRV_PID=$!
disown 2>/dev/null || true   # keep bash from printing "Terminated" on cleanup
sleep 1.5

# --------------------------------------------------------------------- proxy
echo '{"capture":{},"rules":[]}' > "$WORK/rules/rules.json"
mitmdump -q -s "$ROOT/addon/claude_addon.py" --listen-port "$PORT" \
  --set connection_strategy=lazy > "$WORK/var/mitm.log" 2>&1 &
MITM_PID=$!
disown 2>/dev/null || true
for _ in $(seq 40); do [[ -f "$WORK/var/ready" ]] && break; sleep 0.25; done
[[ -f "$WORK/var/ready" ]] || { red "proxy addon never became ready"; cat "$WORK/var/mitm.log"; exit 1; }

BASE="http://127.0.0.1:$SRV_PORT"
echo "running tests..."

# 1. passthrough
check "passthrough" '"ok": true' "$(p $BASE/plain)"

# 2. json_patch on an existing path
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/jp"},
  "action":{"type":"json_patch","set":{"data.experiments.newFeed":true}}}]}'
check "json_patch set" '"newFeed": true' "$(p $BASE/jp)"

# 3. json_patch refuses a missing path (the important one)
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/miss"},
  "action":{"type":"json_patch","set":{"data.nope.deep":"x"}}}]}'
OUT="$(p $BASE/miss)"
check "json_patch refuses missing path" '"ok": true' "$OUT"
if [[ "$OUT" == *"nope"* ]]; then
  red "  FAIL  json_patch fabricated a missing path"; FAIL=$((FAIL+1))
else
  green "  PASS  json_patch did not fabricate"; PASS=$((PASS+1))
fi

# 4. create:true opts in
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/create"},
  "action":{"type":"json_patch","create":true,"set":{"data.nope.deep":"x"}}}]}'
check "json_patch create:true" '"deep": "x"' "$(p $BASE/create)"

# 5. status override
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/boom"},
  "action":{"type":"status","code":503,"body":"{\"e\":1}"}}]}'
check "status override" "503" "$(p -o /dev/null -w '%{http_code}' $BASE/boom)"

# 6. delay
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/slow"},
  "action":{"type":"delay","response_ms":1200}}]}'
T="$(p -o /dev/null -w '%{time_total}' $BASE/slow)"
if awk "BEGIN{exit !($T >= 1.2)}"; then
  green "  PASS  delay (${T}s)"; PASS=$((PASS+1))
else
  red "  FAIL  delay too fast: ${T}s"; FAIL=$((FAIL+1))
fi

# 7. block kills the connection
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/dead"},
  "action":{"type":"block","mode":"kill"}}]}'
p -o /dev/null "$BASE/dead" 2>/dev/null
check "block kill" "52" "$?"

# 8. map_local
echo '{"mocked":true}' > "$WORK/maps/m.json"
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/local"},
  "action":{"type":"map_local","file":"maps/m.json","status":201}}]}'
check "map_local body"   '"mocked":true' "$(p $BASE/local)"
check "map_local status" "201" "$(p -o /dev/null -w '%{http_code}' $BASE/local)"

# 9. set_header, both directions
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/hdr"},
  "action":{"type":"set_header","request":{"X-Injected":"yes"},
            "response":{"X-Added":"1"},"remove_response":["x-origin"]}}]}'
check "set_header request"  '"seen": "yes"' "$(p $BASE/hdr)"
H="$(p -D - -o /dev/null $BASE/hdr)"
check "set_header response" "X-Added: 1" "$H"
if [[ "$H" == *"x-origin"* ]]; then
  red "  FAIL  remove_response did not drop the header"; FAIL=$((FAIL+1))
else
  green "  PASS  remove_response"; PASS=$((PASS+1))
fi

# 10. request body rewrite keeps content-length correct
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/grow"},
  "action":{"type":"body_replace","target":"request","from":"x","to":"xxxxxxxxxx"}}]}'
check "body_replace + content-length" 'xxxxxxxxxx' \
  "$(p -X POST -H 'content-type: application/json' -d '{"k":"x"}' $BASE/grow)"

# 11. map_remote
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"^/old"},
  "action":{"type":"map_remote","replace":{"from":"/old","to":"/new"}}}]}'
check "map_remote" '"path": "/newpath"' "$(p $BASE/oldpath)"

# 12. multiple actions on one rule
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/multi"},
  "actions":[{"type":"json_patch","set":{"ok":"multi"}},
             {"type":"set_header","response":{"X-Multi":"1"}}]}]}'
check "multi-action" '"ok": "multi"' "$(p $BASE/multi)"

# 13. hot reload — no restart between these two
rules '{"capture":{},"rules":[]}'
check "hot reload off" '"newFeed": false' "$(p $BASE/jp)"
rules '{"capture":{},"rules":[{"id":"t","match":{"path":"/jp"},
  "action":{"type":"json_patch","set":{"data.experiments.newFeed":true}}}]}'
check "hot reload on"  '"newFeed": true'  "$(p $BASE/jp)"

# 14. the flow log is written and parseable
sleep 1
check "flow log written" "127.0.0.1" "$(tail -1 "$WORK/var/flows.jsonl")"
check "flow log is valid jsonl" "ok" \
  "$(python3 -c "
import json,pathlib
[json.loads(l) for l in pathlib.Path('$WORK/var/flows.jsonl').read_text().splitlines() if l.strip()]
print('ok')" 2>&1)"

# 15. a refused patch is visible in the flow tag
check "NOT_APPLIED is recorded" "NOT_APPLIED" \
  "$(grep -o 'NOT_APPLIED' "$WORK/var/flows.jsonl" | head -1)"

# 16. map_remote to an excluded host still records the flow (issue #15)
rules '{"capture":{"exclude_hosts":["^127\\.0\\.0\\.1$"]},
  "rules":[{"id":"mr","match":{"host":"testhost\\.devproxy"},
  "action":{"type":"map_remote","host":"127.0.0.1","port":'$SRV_PORT',"scheme":"http"}}]}'
check "map_remote reaches the target" '"path": "/mapped"' "$(p http://testhost.devproxy/mapped)"
sleep 1
LOGLINE="$(grep '/mapped' "$WORK/var/flows.jsonl" | tail -1)"
check "flow kept the original host"  '"host": "testhost.devproxy"' "$LOGLINE"
check "flow records mapped_to"       '"mapped_to": "http://127.0.0.1:'$SRV_PORT'/mapped"' "$LOGLINE"
rules '{"capture":{},"rules":[]}'

# 17. a body with invalid UTF-8 must not drop the flow (issue #16)
check "bad-bytes body passes through" "not utf-8" "$(p $BASE/badbytes | LC_ALL=C tr -c '[:print:]' '?')"
sleep 1
check "bad-bytes flow is recorded" '"path": "/badbytes"' \
  "$(grep '/badbytes' "$WORK/var/flows.jsonl" | tail -1)"
check "bad-bytes body file saved" "badbytes" \
  "$(python3 -c "
import json,pathlib
line=[l for l in pathlib.Path('$WORK/var/flows.jsonl').read_text().splitlines() if '/badbytes' in l][-1]
f=json.loads(line)
p=pathlib.Path('$WORK')/f['resp_body_file']
print('badbytes' if p.exists() else 'missing:'+str(p))" 2>&1)"

# 18. ids stay unique through a burst right after a clear (issue #17)
rm -f "$WORK/var/flows.jsonl"
for i in $(seq 1 10); do p -o /dev/null "$BASE/burst?i=$i" & done
wait
sleep 1
check "ids unique after clear + burst" "unique" \
  "$(python3 -c "
import json,pathlib
ids=[json.loads(l)['id'] for l in pathlib.Path('$WORK/var/flows.jsonl').read_text().splitlines() if l.strip()]
burst=[json.loads(l)['id'] for l in pathlib.Path('$WORK/var/flows.jsonl').read_text().splitlines() if 'burst' in l]
print('unique' if len(ids)==len(set(ids)) and len(burst)==10 and min(burst)==1 else f'dupes or missing: {sorted(ids)}')" 2>&1)"

# 19. protobuf passes through untouched when no rule names it
rules '{"capture":{},"rules":[]}'
check "protobuf passthrough" '"cursor": "c1"' "$(p $BASE/pb | pbdec)"

# 20. map_local with "proto": the file is JSON, the app receives protobuf
echo '{"posts":[{"id":"mock1","kind":"VIDEO","author":{"handle":"zed","followers":7},"scores":[],"meta":{}}],"newFeed":true,"cursor":"","total":null}' > "$WORK/maps/feed.json"
rules '{"capture":{},"rules":[{"id":"pm","match":{"path":"/pblocal"},
  "action":{"type":"map_local","file":"maps/feed.json","proto":"test.api.FeedResponse"}}]}'
OUT="$(p $BASE/pblocal | pbdec)"
check "map_local proto: body is protobuf" '"id": "mock1"' "$OUT"
check "map_local proto: bool survives"    '"newFeed": true' "$OUT"
check "map_local proto: content-type" "application/x-protobuf" "$(p -D - -o /dev/null $BASE/pblocal)"

# 21. the same JSON file with no "proto" key is still served as JSON
rules '{"capture":{},"rules":[{"id":"jm","match":{"path":"/pblocal"},
  "action":{"type":"map_local","file":"maps/feed.json"}}]}'
check "map_local stays JSON by default" '"id":"mock1"' "$(p $BASE/pblocal)"
check "map_local JSON content-type" "application/json" "$(p -D - -o /dev/null $BASE/pblocal)"

# 22. an edit to the JSON file applies on the next request, no restart
rules '{"capture":{},"rules":[{"id":"pm","match":{"path":"/pblocal"},
  "action":{"type":"map_local","file":"maps/feed.json","proto":"FeedResponse"}}]}'
echo '{"posts":[],"cursor":"edited"}' > "$WORK/maps/feed.json"
check "map_local proto: live edit, short message name" '"cursor": "edited"' "$(p $BASE/pblocal | pbdec)"

# 23. a key the message does not have fails loudly: 502, and a tag
echo '{"posts":[],"cursr":"typo"}' > "$WORK/maps/feed.json"
check "map_local proto: bad key answers 502" "502" "$(p -o /dev/null -w '%{http_code}' $BASE/pblocal)"
check "map_local proto: bad key names the fix" "Did you mean: cursor" "$(p $BASE/pblocal)"
sleep 1
check "map_local proto: bad key is tagged" "map_local_proto!NOT_APPLIED" \
  "$(grep '/pblocal' "$WORK/var/flows.jsonl" | tail -1)"

# 24. json_patch with "proto" on a real protobuf response. newFeed is false,
#     so it is absent on the wire; the patch must still find it.
rules '{"capture":{},"rules":[{"id":"pp","match":{"path":"^/pb"},
  "action":{"type":"json_patch","proto":"test.api.FeedResponse",
            "set":{"newFeed":true,"posts.0.author.handle":"patched","posts.0.kind":"KIND_UNKNOWN"}}}]}'
OUT="$(p $BASE/pb | pbdec)"
check "json_patch proto: sets an absent bool" '"newFeed": true' "$OUT"
check "json_patch proto: sets a nested string" '"handle": "patched"' "$OUT"
check "json_patch proto: keeps the rest" '"followers": 5000000000' "$OUT"
check "json_patch proto: gzip response" '"handle": "patched"' "$(p --compressed $BASE/pbgz | pbdec)"

# 25. json_patch with "proto" refuses a path the message does not have
rules '{"capture":{},"rules":[{"id":"pp","match":{"path":"^/pb"},
  "action":{"type":"json_patch","proto":"test.api.FeedResponse","set":{"posts.0.nope":"x"}}}]}'
check "json_patch proto: missing path leaves the body" "$(pbdec < "$WORK/sample.pb")" "$(p $BASE/pb | pbdec)"
rules '{"capture":{},"rules":[{"id":"pp","match":{"path":"^/pb"},
  "action":{"type":"json_patch","proto":"test.api.FeedResponse","create":true,"set":{"posts.0.nope":"x"}}}]}'
check "json_patch proto: create cannot invent a field" "$(pbdec < "$WORK/sample.pb")" "$(p $BASE/pb | pbdec)"
rules '{"capture":{},"rules":[{"id":"pp","match":{"path":"^/pb"},
  "action":{"type":"json_patch","proto":"test.api.Author","set":{"handle":"x"}}}]}'
check "json_patch proto: wrong message leaves the body" '"cursor": "c1"' "$(p $BASE/pb | pbdec)"
rules '{"capture":{},"rules":[{"id":"pp","match":{"path":"^/pb"},
  "action":{"type":"json_patch","proto":"test.api.NoSuchMessage","set":{"cursor":"x"}}}]}'
check "json_patch proto: unknown message leaves the body" '"cursor": "c1"' "$(p $BASE/pb | pbdec)"
sleep 1
check "json_patch proto: refusals are tagged" "4" \
  "$(grep '"/pb"' "$WORK/var/flows.jsonl" | grep -c 'json_patch_resp:proto!NOT_APPLIED')"

# 26. a json_patch with no "proto" key does not touch a protobuf body
rules '{"capture":{},"rules":[{"id":"jp","match":{"path":"^/pb"},
  "action":{"type":"json_patch","set":{"cursor":"x"}}}]}'
check "json_patch without proto leaves protobuf alone" '"cursor": "c1"' "$(p $BASE/pb | pbdec)"

# 27. a gzip protobuf body is saved decoded, so the CLI can read it
rules '{"capture":{},"rules":[]}'
p -o /dev/null --compressed $BASE/pbgz
sleep 1
check "protobuf body file is saved without gzip" '"cursor": "c1"' \
  "$(python3 -c "
import json,pathlib
line=[l for l in pathlib.Path('$WORK/var/flows.jsonl').read_text().splitlines() if '/pbgz' in l][-1]
print(pathlib.Path('$WORK', json.loads(line)['resp_body_file']))" | xargs cat | pbdec)"

echo
if [[ $FAIL -eq 0 ]]; then
  green "all $PASS checks passed"
else
  red "$FAIL failed, $PASS passed"; exit 1
fi
