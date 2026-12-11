"""dev-proxy addon for mitmproxy.

Two jobs:
  1. Apply rules from rules/rules.json (Charles-style map local, map remote,
     block, delay, rewrite, status override, JSON patch). The file reloads
     automatically when it changes on disk. No proxy restart is necessary.
  2. Write one JSON line per flow to var/flows.jsonl, and write full bodies
     to var/bodies/. An agent reads these files to inspect the traffic.

The addon uses the standard library only. mitmproxy ships its own Python.
"""

import asyncio
import fnmatch
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

from mitmproxy import http

# dp_proto.py sits next to this file. mitmproxy puts the script directory on
# sys.path only while it loads the script, so add it explicitly.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dp_proto  # noqa: E402

ROOT = Path(os.environ.get("DEVPROXY_HOME", Path(__file__).resolve().parent.parent))
RULES_FILE = ROOT / "rules" / "rules.json"
VAR = ROOT / "var"
FLOWS_FILE = VAR / "flows.jsonl"
BODIES = VAR / "bodies"
READY_FILE = VAR / "ready"
SCHEMA_FILE = ROOT / "proto" / "schema.json"
PROTO_CT = "application/x-protobuf"

PREVIEW_CHARS = 600
TEXTUAL = (
    "json", "text", "xml", "javascript", "html", "urlencoded",
    "graphql", "plain", "csv", "yaml",
)

log = logging.getLogger("dev-proxy")

# Write diagnostics to our own file. mitmproxy's terminal log does not carry
# addon warnings reliably, so a rule that fails to apply would leave no note
# anywhere except the flow log tag.
VAR.mkdir(parents=True, exist_ok=True)
_handler = logging.FileHandler(VAR / "addon.log")
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_handler)
log.setLevel(logging.INFO)
log.propagate = True  # keep mitmproxy's own log working too


def _is_textual(content_type: str) -> bool:
    ct = (content_type or "").lower()
    return any(marker in ct for marker in TEXTUAL)


def _ext_for(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "json" in ct:
        return "json"
    if "xml" in ct:
        return "xml"
    if "html" in ct:
        return "html"
    if "javascript" in ct:
        return "js"
    if "text" in ct or "urlencoded" in ct:
        return "txt"
    return "bin"


def _dotted_set(obj, path: str, value, create: bool = False):
    """Set a value at a dotted path. Digits index into a list.

    A missing parent raises KeyError unless create is true. Silent creation is
    worse than a loud failure here: a typed path would fabricate a node, the
    app would receive a payload the server never sends, and the test would
    prove nothing. Pass "create": true in the action to opt in.
    """
    parts = path.split(".")
    cur = obj
    for i, part in enumerate(parts[:-1]):
        if isinstance(cur, list):
            cur = cur[int(part)]
            continue
        if not isinstance(cur, dict):
            raise KeyError(f"{'.'.join(parts[:i])} is not an object")
        if part not in cur or not isinstance(cur[part], (dict, list)):
            if not create:
                raise KeyError(
                    f"{'.'.join(parts[:i + 1])} does not exist in the response"
                )
            cur[part] = {}
        cur = cur[part]
    last = parts[-1]
    if isinstance(cur, list):
        cur[int(last)] = value
    elif isinstance(cur, dict):
        if last not in cur and not create:
            raise KeyError(f"{path} does not exist in the response")
        cur[last] = value
    else:
        raise KeyError(f"{path} has no object to set on")


def _dotted_delete(obj, path: str):
    parts = path.split(".")
    cur = obj
    for part in parts[:-1]:
        if isinstance(cur, list):
            cur = cur[int(part)]
        else:
            cur = cur[part]
    last = parts[-1]
    if isinstance(cur, list):
        del cur[int(last)]
    elif last in cur:
        del cur[last]


class Config:
    """Holds rules.json and reloads it when the file changes."""

    def __init__(self):
        self.mtime = 0.0
        self.rules = []
        self.capture = {}
        self.load()

    def load(self):
        try:
            mtime = RULES_FILE.stat().st_mtime
        except OSError:
            self.rules, self.capture, self.mtime = [], {}, 0.0
            return
        if mtime == self.mtime:
            return
        try:
            data = json.loads(RULES_FILE.read_text() or "{}")
        except (json.JSONDecodeError, OSError) as exc:
            log.error("dev-proxy: cannot read rules.json: %s", exc)
            return
        self.mtime = mtime
        self.rules = [r for r in data.get("rules", []) if r.get("enabled", True)]
        self.capture = data.get("capture", {})
        log.info("dev-proxy: loaded %d active rule(s)", len(self.rules))


class ProtoSchema:
    """Holds proto/schema.json and reloads it when the file changes.

    `proxyctl proto load` writes the file. A rule needs it only when the rule
    carries a "proto" key, so a session with no protobuf rule never reads it.
    """

    def __init__(self):
        self.mtime = 0.0
        self.schema = None

    def get(self):
        try:
            mtime = SCHEMA_FILE.stat().st_mtime
        except OSError:
            raise dp_proto.ProtoError(
                "no protobuf schema is loaded. Run `proxyctl proto load <dir>`."
            ) from None
        if mtime != self.mtime or self.schema is None:
            self.schema = dp_proto.Schema.load(SCHEMA_FILE)
            self.mtime = mtime
            log.info("dev-proxy: loaded protobuf schema, %d message(s)",
                     len(self.schema.messages))
        return self.schema


def _match(rule: dict, flow: http.HTTPFlow) -> bool:
    m = rule.get("match") or {}
    req = flow.request
    if "method" in m and req.method.upper() not in [
        x.upper() for x in _as_list(m["method"])
    ]:
        return False
    if "host" in m and not _any_match(m["host"], req.pretty_host):
        return False
    if "path" in m and not _any_match(m["path"], req.path):
        return False
    if "url" in m and not _any_match(m["url"], req.pretty_url):
        return False
    if "req_body" in m:
        try:
            body = req.get_text(strict=False) or ""
        except ValueError:
            body = ""
        if not _any_match(m["req_body"], body):
            return False
    if "req_header" in m:
        for name, pattern in m["req_header"].items():
            if not _any_match(pattern, req.headers.get(name, "")):
                return False
    return True


def _as_list(value):
    return value if isinstance(value, list) else [value]


def _any_match(pattern, text: str) -> bool:
    """Match a regex, or a glob when the pattern contains * and no regex chars."""
    for pat in _as_list(pattern):
        if _one_match(pat, text):
            return True
    return False


def _one_match(pat: str, text: str) -> bool:
    if "*" in pat and not re.search(r"[\\\[\](){}|+?^$]", pat):
        return fnmatch.fnmatch(text, pat)
    try:
        return re.search(pat, text) is not None
    except re.error:
        return pat in text


class DevProxy:
    def __init__(self):
        self.cfg = Config()
        self.proto = ProtoSchema()
        self.counter = self._last_id()
        # True while the id sequence has been reset for a missing flow log and
        # no entry has been written yet. Guards against a burst of requests
        # right after `proxyctl clear` each resetting the counter again, which
        # handed the same id to several flows.
        self._id_reset_done = False
        VAR.mkdir(parents=True, exist_ok=True)
        BODIES.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _last_id() -> int:
        """Continue the id sequence across restarts."""
        highest = 0
        if FLOWS_FILE.exists():
            try:
                for line in FLOWS_FILE.read_text(errors="replace").splitlines():
                    if not line.strip():
                        continue
                    try:
                        fid = int(json.loads(line).get("id", 0))
                    except (json.JSONDecodeError, TypeError, ValueError):
                        continue
                    highest = max(highest, fid)
            except OSError:
                pass
        return highest

    # ---------------------------------------------------------------- hooks

    def running(self):
        """mitmproxy calls this when the proxy is up and this addon is loaded.

        proxyctl waits for this file. Without the wait, mitmdump accepts
        traffic a few seconds before the addon is ready, so the first requests
        bypass every rule and never reach the flow log.
        """
        try:
            READY_FILE.write_text(f"{os.getpid()} {time.time()}\n")
        except OSError:
            pass

    def done(self):
        READY_FILE.unlink(missing_ok=True)

    async def request(self, flow: http.HTTPFlow):
        self.cfg.load()
        if not FLOWS_FILE.exists():
            # `proxyctl clear` removed the log. Restart the id sequence so ids
            # stay short, and so they line up with the body files on disk.
            # Reset once per clear: the file only reappears with the first
            # recorded response, and every request that raced it would reset
            # the counter again and duplicate ids.
            if not self._id_reset_done:
                self.counter = 0
                self._id_reset_done = True
        else:
            self._id_reset_done = False
        self.counter += 1
        flow.metadata["dp_id"] = self.counter
        flow.metadata["dp_rules"] = []
        # Keep what the app actually called. map_remote rewrites the request
        # host/url in place, and the record step must not judge capture
        # exclusions (or display) by the rewritten target.
        flow.metadata["dp_original_host"] = flow.request.pretty_host
        flow.metadata["dp_original_url"] = flow.request.pretty_url

        for rule in self.cfg.rules:
            if not _match(rule, flow):
                continue
            for action in _as_list(rule.get("action") or rule.get("actions") or []):
                await self._apply_request_action(rule, action, flow)
                if flow.response is not None or not flow.live:
                    return

    async def response(self, flow: http.HTTPFlow):
        self.cfg.load()
        if flow.metadata.get("dp_served_local"):
            self._record(flow)
            return
        for rule in self.cfg.rules:
            if not _match(rule, flow):
                continue
            for action in _as_list(rule.get("action") or rule.get("actions") or []):
                await self._apply_response_action(rule, action, flow)
        self._record(flow)

    def error(self, flow: http.HTTPFlow):
        if isinstance(flow, http.HTTPFlow):
            self._record(flow, error=str(flow.error) if flow.error else "error")

    def tls_failed_client(self, data):
        """Log a client TLS handshake failure.

        This is the signal that the app does not trust the mitmproxy CA. Without
        this hook such traffic leaves no trace at all, and the flow log looks
        misleadingly empty.
        """
        conn = getattr(data, "conn", None)
        ctx = getattr(data, "context", None)
        sni = getattr(conn, "sni", None)
        if not sni and ctx is not None:
            sni = getattr(getattr(ctx, "server", None), "address", ["?"])[0]
        reason = getattr(conn, "error", None) or "TLS handshake failed"
        self.counter += 1
        entry = {
            "id": self.counter,
            "ts": round(time.time(), 3),
            "time": time.strftime("%H:%M:%S"),
            "method": "CONNECT",
            "host": sni or "unknown",
            "path": "/",
            "url": f"https://{sni or 'unknown'}",
            "error": f"client TLS failed: {reason}",
            "hint": "the app does not trust the mitmproxy CA, or it pins certificates",
        }
        try:
            with FLOWS_FILE.open("a") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        except OSError:
            pass

    # -------------------------------------------------------------- actions

    async def _apply_request_action(self, rule, action, flow: http.HTTPFlow):
        kind = action.get("type")
        tag = rule.get("id") or rule.get("name") or kind

        if kind == "map_local":
            path = Path(action["file"])
            if not path.is_absolute():
                path = ROOT / path
            if not path.exists():
                log.error("dev-proxy: map_local file missing: %s", path)
                return
            body = path.read_bytes()
            headers = {"content-type": action.get("content_type") or _guess_ct(path)}
            if action.get("proto"):
                # The file stays JSON, so a person can edit it. The app gets
                # protobuf. Only a rule with a "proto" key takes this branch.
                try:
                    schema = self.proto.get()
                    body = schema.encode(
                        schema.resolve(action["proto"]), json.loads(body.decode())
                    )
                except (dp_proto.ProtoError, ValueError) as exc:
                    # Do not fall through to the real server: the mock would
                    # look active while the app shows live data.
                    log.error("dev-proxy: rule %s: cannot encode %s as %s: %s",
                              tag, path, action["proto"], exc)
                    flow.response = http.Response.make(
                        502,
                        f"dev-proxy: cannot encode {path} as {action['proto']}: {exc}\n",
                        {"content-type": "text/plain"},
                    )
                    flow.metadata["dp_served_local"] = str(path)
                    flow.metadata["dp_rules"].append(
                        f"{tag}:map_local_proto!NOT_APPLIED[{exc}]"
                    )
                    return
                ct = action.get("content_type") or ""
                headers["content-type"] = ct if "proto" in ct.lower() else PROTO_CT
            headers.update(action.get("headers") or {})
            delay = action.get("delay_ms")
            if delay:
                await asyncio.sleep(delay / 1000)
            flow.response = http.Response.make(
                int(action.get("status", 200)), body, headers
            )
            flow.metadata["dp_served_local"] = str(path)
            flow.metadata["dp_rules"].append(
                f"{tag}:map_local_proto" if action.get("proto") else f"{tag}:map_local"
            )

        elif kind == "map_remote":
            if action.get("url"):
                flow.request.url = action["url"]
            elif action.get("replace"):
                rep = action["replace"]
                flow.request.url = re.sub(
                    rep["from"], rep["to"], flow.request.pretty_url
                )
            if action.get("host"):
                flow.request.host = action["host"]
            if action.get("port"):
                flow.request.port = int(action["port"])
            if action.get("scheme"):
                flow.request.scheme = action["scheme"]
            if action.get("keep_host_header") is False:
                flow.request.headers["host"] = flow.request.host
            flow.metadata["dp_rules"].append(f"{tag}:map_remote")

        elif kind == "block":
            mode = action.get("mode", "kill")
            flow.metadata["dp_rules"].append(f"{tag}:block:{mode}")
            if mode == "kill":
                self._record(flow, error="blocked (connection killed)")
                flow.kill()
            elif mode == "timeout":
                await asyncio.sleep(float(action.get("seconds", 60)))
                self._record(flow, error="blocked (timeout)")
                flow.kill()
            else:
                code = int(action.get("status", 404 if mode == "404" else 503))
                flow.response = http.Response.make(
                    code,
                    (action.get("body") or "").encode(),
                    {"content-type": action.get("content_type", "application/json")},
                )
                flow.metadata["dp_served_local"] = f"block:{code}"

        elif kind == "delay":
            ms = action.get("request_ms") or action.get("ms") or 0
            if ms:
                await asyncio.sleep(ms / 1000)
                flow.metadata["dp_rules"].append(f"{tag}:delay_req:{ms}ms")

        elif kind == "set_header":
            for name, value in (action.get("request") or {}).items():
                flow.request.headers[name] = str(value)
            for name in action.get("remove_request") or []:
                flow.request.headers.pop(name, None)
            if action.get("request") or action.get("remove_request"):
                flow.metadata["dp_rules"].append(f"{tag}:set_header_req")

        elif kind == "body_replace" and action.get("target", "response") == "request":
            try:
                text = flow.request.get_text(strict=False) or ""
            except ValueError:
                return
            flow.request.set_text(re.sub(action["from"], action["to"], text))
            flow.metadata["dp_rules"].append(f"{tag}:body_replace_req")

        elif kind == "json_patch" and action.get("target") == "request":
            self._patch_json(flow.request, action, flow, tag, "req")

    async def _apply_response_action(self, rule, action, flow: http.HTTPFlow):
        kind = action.get("type")
        tag = rule.get("id") or rule.get("name") or kind
        resp = flow.response
        if resp is None:
            return

        if kind == "delay":
            ms = action.get("response_ms") or 0
            if ms:
                await asyncio.sleep(ms / 1000)
                flow.metadata["dp_rules"].append(f"{tag}:delay_resp:{ms}ms")

        elif kind == "status":
            resp.status_code = int(action["code"])
            if action.get("reason"):
                resp.reason = action["reason"]
            if action.get("body") is not None:
                resp.set_content(str(action["body"]).encode())
                resp.headers["content-type"] = action.get(
                    "content_type", "application/json"
                )
            flow.metadata["dp_rules"].append(f"{tag}:status:{resp.status_code}")

        elif kind == "set_header":
            for name, value in (action.get("response") or {}).items():
                resp.headers[name] = str(value)
            for name in action.get("remove_response") or []:
                resp.headers.pop(name, None)
            if action.get("response") or action.get("remove_response"):
                flow.metadata["dp_rules"].append(f"{tag}:set_header_resp")

        elif kind == "body_replace" and action.get("target", "response") == "response":
            try:
                text = resp.get_text(strict=False) or ""
            except ValueError:
                return
            resp.set_text(re.sub(action["from"], action["to"], text))
            flow.metadata["dp_rules"].append(f"{tag}:body_replace_resp")

        elif kind == "json_patch" and action.get("target", "response") == "response":
            self._patch_json(resp, action, flow, tag, "resp")

    def _patch_json(self, message, action, flow, tag, side):
        ct = message.headers.get("content-type", "").lower()
        if action.get("proto") and "json" not in ct:
            # A server can still answer JSON on an endpoint that normally
            # speaks protobuf (an error body, for one). Patch that as JSON.
            self._patch_proto(message, action, flow, tag, side)
            return
        try:
            text = message.get_text(strict=False)
        except ValueError:
            return
        if not text:
            return
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            log.warning("dev-proxy: json_patch on non-JSON body (%s)", flow.request.path)
            return
        failed = self._apply_patch(data, action, tag)
        message.set_text(json.dumps(data))
        mark = f"{tag}:json_patch_{side}"
        if failed:
            # Make a partly applied patch visible in `proxyctl flows`, not just
            # in the proxy log that nobody reads.
            mark += f"!NOT_APPLIED[{'; '.join(failed)}]"
        flow.metadata["dp_rules"].append(mark)

    def _patch_proto(self, message, action, flow, tag, side):
        """json_patch on a protobuf body: decode, patch, encode.

        The body stays untouched when any step fails, and the tag says why.
        """
        mark = f"{tag}:json_patch_{side}:proto"
        try:
            raw = message.get_content(strict=False) or b""
        except ValueError:
            raw = b""
        if not raw:
            return
        try:
            schema = self.proto.get()
            name = schema.resolve(action["proto"])
            # fill=True puts every declared field in the dict. protobuf drops
            # a default value from the wire, so without it a patch that sets
            # `flag: true` on a false flag would find no such path.
            data = schema.decode(name, raw, fill=True, strict=True)
            failed = self._apply_patch(data, action, tag)
            body = schema.encode(name, data)
        except (dp_proto.ProtoError, ValueError) as exc:
            log.warning("dev-proxy: rule %s: json_patch on protobuf did NOT apply: %s",
                        tag, exc)
            flow.metadata["dp_rules"].append(f"{mark}!NOT_APPLIED[{exc}]")
            return
        message.set_content(body)
        if failed:
            mark += f"!NOT_APPLIED[{'; '.join(failed)}]"
        flow.metadata["dp_rules"].append(mark)

    @staticmethod
    def _apply_patch(data, action, tag):
        """Apply set, delete, and merge. Returns the paths that did not apply."""
        create = bool(action.get("create"))
        failed = []
        for path, value in (action.get("set") or {}).items():
            try:
                _dotted_set(data, path, value, create=create)
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                failed.append(f"{path} ({exc})")
                log.warning(
                    "dev-proxy: rule %s: json_patch set %s did NOT apply: %s. "
                    'Add "create": true if you mean to add a new field.',
                    tag, path, exc,
                )
        for path in action.get("delete") or []:
            try:
                _dotted_delete(data, path)
            except (KeyError, IndexError, TypeError, ValueError):
                pass
        if action.get("merge"):
            if isinstance(data, dict) and isinstance(action["merge"], dict):
                data.update(action["merge"])
        return failed

    # --------------------------------------------------------------- record

    def _record(self, flow: http.HTTPFlow, error: str | None = None):
        if flow.metadata.get("dp_recorded"):
            return
        flow.metadata["dp_recorded"] = True

        cap = self.cfg.capture
        host = flow.metadata.get("dp_original_host") or flow.request.pretty_host
        for pattern in cap.get("exclude_hosts") or []:
            if _one_match(pattern, host):
                return
        include = cap.get("include_hosts") or []
        if include and not any(_one_match(p, host) for p in include):
            return

        fid = flow.metadata.get("dp_id") or 0
        max_body = int(cap.get("max_body_kb", 1024)) * 1024
        save_bodies = cap.get("save_bodies", True)

        req = flow.request
        resp = flow.response
        req_ct = req.headers.get("content-type", "")
        resp_ct = resp.headers.get("content-type", "") if resp else ""

        # Log the URL the app called. When map_remote sent the request
        # somewhere else, surface that target separately as `mapped_to`.
        original_url = flow.metadata.get("dp_original_url") or req.pretty_url
        mapped_to = req.pretty_url if req.pretty_url != original_url else None

        entry = {
            "id": fid,
            "ts": round(req.timestamp_start or time.time(), 3),
            "time": time.strftime(
                "%H:%M:%S", time.localtime(req.timestamp_start or time.time())
            ),
            "method": req.method,
            "status": resp.status_code if resp else None,
            "host": host,
            "path": req.path.split("?")[0],
            "query": dict(req.query) or None,
            "url": original_url,
            "mapped_to": mapped_to,
            "duration_ms": None,
            "req_type": req_ct.split(";")[0] or None,
            "resp_type": resp_ct.split(";")[0] or None,
            "req_size": len(req.raw_content or b""),
            "resp_size": len(resp.raw_content or b"") if resp else 0,
            "rules": flow.metadata.get("dp_rules") or None,
            "mocked": flow.metadata.get("dp_served_local") or None,
            "error": error,
        }
        if resp and resp.timestamp_end and req.timestamp_start:
            entry["duration_ms"] = int((resp.timestamp_end - req.timestamp_start) * 1000)

        entry["req_headers"] = dict(req.headers)
        if resp:
            entry["resp_headers"] = dict(resp.headers)

        entry["req_preview"], entry["req_body_file"] = self._body(
            fid, "req", req, req_ct, max_body, save_bodies
        )
        if resp:
            entry["resp_preview"], entry["resp_body_file"] = self._body(
                fid, "resp", resp, resp_ct, max_body, save_bodies
            )

        entry = {k: v for k, v in entry.items() if v is not None}
        try:
            with FLOWS_FILE.open("a") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        except OSError as exc:
            log.error("dev-proxy: cannot write flow log: %s", exc)

    def _body(self, fid, side, message, content_type, max_body, save_bodies):
        raw = message.raw_content or b""
        if not raw:
            return None, None
        preview = None
        if _is_textual(content_type):
            text = self._safe_text(message)
            preview = text[:PREVIEW_CHARS]
            if len(text) > PREVIEW_CHARS:
                preview += f"... [{len(text)} chars total]"
        else:
            preview = f"<binary {content_type or 'unknown'} {len(raw)} bytes>"

        path = None
        if save_bodies and len(raw) <= max_body:
            ext = _ext_for(content_type)
            target = BODIES / f"{fid:06d}.{side}.{ext}"
            try:
                if _is_textual(content_type):
                    body = self._safe_text(message)
                    if "json" in (content_type or "").lower():
                        try:
                            body = json.dumps(json.loads(body), indent=2)
                        except json.JSONDecodeError:
                            pass
                    target.write_text(body)
                elif "protobuf" in (content_type or "").lower():
                    # Save protobuf without gzip or brotli, so `proxyctl
                    # proto decode` and `proxyctl mock --proto` can read it.
                    try:
                        target.write_bytes(message.get_content(strict=False) or raw)
                    except ValueError:
                        target.write_bytes(raw)
                else:
                    target.write_bytes(raw)
                path = str(target.relative_to(ROOT))
            except (OSError, UnicodeError) as exc:
                log.error("dev-proxy: cannot write body: %s", exc)
        return preview, path

    @staticmethod
    def _safe_text(message) -> str:
        """Body text with no lone surrogates.

        get_text(strict=False) decodes invalid UTF-8 with surrogateescape.
        Those surrogates cannot be encoded back to UTF-8, so one bad byte in
        one body crashed the file write and dropped the whole flow from the
        log (issue #16). Round-trip through UTF-8 with errors="replace" so
        every character in the result is writable.
        """
        try:
            text = message.get_text(strict=False) or ""
        except ValueError:
            return ""
        return text.encode("utf-8", errors="replace").decode("utf-8")


def _guess_ct(path: Path) -> str:
    return {
        ".json": "application/json",
        ".xml": "application/xml",
        ".html": "text/html",
        ".txt": "text/plain",
        ".js": "application/javascript",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".webp": "image/webp",
    }.get(path.suffix.lower(), "application/octet-stream")


addons = [DevProxy()]
