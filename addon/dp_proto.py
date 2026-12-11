"""Protobuf support for dev-proxy: a .proto parser and a wire codec.

Both `bin/proxyctl` and the addon import this module. It uses the standard
library only, because mitmproxy ships its own Python and cannot see `protoc`
or the `protobuf` package.

Three jobs:
  1. compile_dirs() reads .proto files and returns one schema dict. proxyctl
     stores that dict as proto/schema.json.
  2. Schema.decode() turns protobuf bytes into a JSON-ready dict.
  3. Schema.encode() turns such a dict back into protobuf bytes.

The JSON shape is the one a person edits in a mock file:
  - A key is the field name from the .proto file. The lowerCamelCase form of a
    snake_case name also works on encode.
  - A 64-bit integer is a JSON number. A numeric string also works on encode.
  - `bytes` is a base64 string. An enum is its value name.
  - "@unknown" holds base64 wire bytes for fields the schema does not know.
    encode() writes them back, so a decode + encode round trip loses nothing
    when the schema is older than the server.
"""

import base64
import binascii
import difflib
import json
import math
import re
import struct
import time
from pathlib import Path

SCHEMA_VERSION = 1
UNKNOWN_KEY = "@unknown"
MAX_DEPTH = 64

WT_VARINT, WT_64, WT_LEN, WT_GROUP_START, WT_GROUP_END, WT_32 = 0, 1, 2, 3, 4, 5

# scalar type -> wire type
SCALARS = {
    "int32": WT_VARINT, "int64": WT_VARINT, "uint32": WT_VARINT,
    "uint64": WT_VARINT, "sint32": WT_VARINT, "sint64": WT_VARINT,
    "bool": WT_VARINT,
    "fixed64": WT_64, "sfixed64": WT_64, "double": WT_64,
    "fixed32": WT_32, "sfixed32": WT_32, "float": WT_32,
    "string": WT_LEN, "bytes": WT_LEN,
}
_STRUCT = {
    "fixed64": "<Q", "sfixed64": "<q", "double": "<d",
    "fixed32": "<I", "sfixed32": "<i", "float": "<f",
}
_INT_RANGE = {
    "int32": (-2**31, 2**31 - 1), "sint32": (-2**31, 2**31 - 1),
    "sfixed32": (-2**31, 2**31 - 1),
    "uint32": (0, 2**32 - 1), "fixed32": (0, 2**32 - 1),
    "int64": (-2**63, 2**63 - 1), "sint64": (-2**63, 2**63 - 1),
    "sfixed64": (-2**63, 2**63 - 1),
    "uint64": (0, 2**64 - 1), "fixed64": (0, 2**64 - 1),
}

# The well-known types. A schema directory rarely holds google/protobuf/*.proto,
# but messages import them all the time.
_WELL_KNOWN = """
syntax = "proto3";
package google.protobuf;
message Timestamp { int64 seconds = 1; int32 nanos = 2; }
message Duration { int64 seconds = 1; int32 nanos = 2; }
message Empty {}
message FieldMask { repeated string paths = 1; }
message Any { string type_url = 1; bytes value = 2; }
message DoubleValue { double value = 1; }
message FloatValue { float value = 1; }
message Int64Value { int64 value = 1; }
message UInt64Value { uint64 value = 1; }
message Int32Value { int32 value = 1; }
message UInt32Value { uint32 value = 1; }
message BoolValue { bool value = 1; }
message StringValue { string value = 1; }
message BytesValue { bytes value = 1; }
enum NullValue { NULL_VALUE = 0; }
message Struct { map<string, Value> fields = 1; }
message ListValue { repeated Value values = 1; }
message Value {
  oneof kind {
    NullValue null_value = 1;
    double number_value = 2;
    string string_value = 3;
    bool bool_value = 4;
    Struct struct_value = 5;
    ListValue list_value = 6;
  }
}
"""


class ProtoError(Exception):
    """A schema, decode, or encode problem. The message names the fix."""


# ------------------------------------------------------------------ parser

_TOKEN = re.compile(
    r"""
      (?P<skip>\s+|//[^\n]*|/\*.*?\*/)
    | (?P<str>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')
    | (?P<id>\.?[A-Za-z_][\w.]*)
    | (?P<num>[-+]?(?:0[xX][0-9a-fA-F]+|\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+))
    | (?P<sym>.)
    """,
    re.S | re.X,
)


def _tokenize(text):
    out = []
    for m in _TOKEN.finditer(text):
        if m.lastgroup != "skip":
            out.append(m.group())
    return out


class _Parser:
    """Parses one .proto file into the shared `messages` and `enums` dicts.

    It reads what the codec needs (messages, fields, enums, maps, oneofs) and
    skips the rest (options, services, extensions, reserved ranges).
    """

    def __init__(self, text, messages, enums, origin):
        self.toks = _tokenize(text)
        self.pos = 0
        self.messages = messages
        self.enums = enums
        self.origin = origin
        self.syntax = "proto2"
        self.package = ""

    def peek(self):
        return self.toks[self.pos] if self.pos < len(self.toks) else None

    def next(self):
        if self.pos >= len(self.toks):
            raise ProtoError(f"{self.origin}: unexpected end of file")
        tok = self.toks[self.pos]
        self.pos += 1
        return tok

    def expect(self, want):
        tok = self.next()
        if tok != want:
            raise ProtoError(f"{self.origin}: expected {want!r}, found {tok!r}")

    def skip_statement(self):
        """Skip to the `;` that ends this statement. Braces may nest inside."""
        depth = 0
        while True:
            tok = self.next()
            if tok == "{":
                depth += 1
            elif tok == "}":
                depth -= 1
            elif tok == ";" and depth <= 0:
                return

    def skip_block(self):
        """Skip a `{ ... }` block, with the tokens that lead up to it."""
        while self.next() != "{":
            pass
        depth = 1
        while depth:
            tok = self.next()
            if tok == "{":
                depth += 1
            elif tok == "}":
                depth -= 1

    def parse(self):
        while self.peek() is not None:
            tok = self.next()
            if tok == "syntax":
                self.expect("=")
                self.syntax = self.next().strip("\"'")
                self.expect(";")
            elif tok == "package":
                self.package = self.next()
                self.expect(";")
            elif tok in ("import", "option"):
                self.skip_statement()
            elif tok == "message":
                self.message(self.package)
            elif tok == "enum":
                self.enum(self.package)
            elif tok in ("service", "extend"):
                self.skip_block()
            elif tok == ";":
                continue
            else:
                raise ProtoError(f"{self.origin}: unexpected {tok!r} at top level")

    def enum(self, scope):
        name = self.next()
        full = f"{scope}.{name}" if scope else name
        values = {}
        self.expect("{")
        while True:
            tok = self.next()
            if tok == "}":
                break
            if tok in ("option", "reserved"):
                self.skip_statement()
            elif tok == ";":
                continue
            else:
                self.expect("=")
                values[tok] = int(self.next(), 0)
                self.field_options()
                self.expect(";")
        self.enums.setdefault(full, {"values": values})

    def field_options(self):
        """Read an optional `[ ... ]` block. Returns the `packed` value or None."""
        packed = None
        if self.peek() != "[":
            return packed
        self.next()
        depth = 1
        while depth:
            tok = self.next()
            if tok in ("[", "{"):
                depth += 1
            elif tok in ("]", "}"):
                depth -= 1
            elif tok == "packed" and self.peek() == "=":
                self.next()
                packed = self.next() == "true"
        return packed

    def message(self, scope):
        name = self.next()
        full = f"{scope}.{name}" if scope else name
        fields = []
        self.expect("{")
        self.body(full, fields, oneof=None)
        self.messages.setdefault(full, {"syntax": self.syntax, "fields": fields})

    def body(self, full, fields, oneof):
        while True:
            tok = self.next()
            if tok == "}":
                return
            if tok == ";":
                continue
            # `message` and `enum` are legal type names too, so a definition
            # needs the `Name {` shape before the keyword wins.
            nxt = self.peek()
            after = self.toks[self.pos + 1] if self.pos + 1 < len(self.toks) else None
            if tok == "message" and after == "{":
                self.message(full)
                continue
            if tok == "enum" and after == "{":
                self.enum(full)
                continue
            if tok == "oneof" and after == "{":
                group = self.next()
                self.expect("{")
                self.body(full, fields, oneof=group)
                continue
            if tok in ("option", "reserved", "extensions"):
                self.skip_statement()
                continue
            if tok == "extend":
                self.skip_block()
                continue
            if tok == "map" and nxt == "<":
                self.next()
                key_type = self.next()
                self.expect(",")
                value_type = self.next()
                self.expect(">")
                fname = self.next()
                self.expect("=")
                number = int(self.next(), 0)
                self.field_options()
                self.expect(";")
                fields.append({
                    "n": number, "name": fname, "type": "map",
                    "kt": key_type, "vt": value_type, "scope": full,
                })
                continue
            label = None
            if tok in ("optional", "required", "repeated"):
                label = tok
                tok = self.next()
            ftype = tok
            if ftype == "group":
                # proto2 groups are deprecated and rare. Skip the definition;
                # the decoder keeps such data under "@unknown".
                self.skip_block()
                continue
            fname = self.next()
            self.expect("=")
            number = int(self.next(), 0)
            packed = self.field_options()
            self.expect(";")
            field = {"n": number, "name": fname, "type": ftype, "scope": full}
            if label == "repeated":
                field["rep"] = True
                if packed is None:
                    packed = self.syntax == "proto3"
                field["packed"] = packed
            elif oneof:
                field["oneof"] = oneof
                field["presence"] = True
            elif label == "optional" or label == "required" or self.syntax != "proto3":
                field["presence"] = True
            fields.append(field)


def _resolve_type(name, scope, messages, enums):
    """Find a type name the way protoc does: innermost scope first."""
    if name.startswith("."):
        full = name[1:]
        if full in messages:
            return "message", full
        if full in enums:
            return "enum", full
        return None
    parts = scope.split(".") if scope else []
    for i in range(len(parts), -1, -1):
        full = ".".join(parts[:i] + [name])
        if full in messages:
            return "message", full
        if full in enums:
            return "enum", full
    return None


def _link(messages, enums):
    """Replace each type name with a scalar, or a resolved message or enum."""
    warnings = []
    for mname, msg in messages.items():
        for f in msg["fields"]:
            scope = f.pop("scope", mname)
            slots = (("vt", "vref"),) if f["type"] == "map" else (("type", "ref"),)
            for type_key, ref_key in slots:
                tname = f[type_key]
                if tname in SCALARS:
                    continue
                found = _resolve_type(tname, scope, messages, enums)
                if found is None:
                    warnings.append(f"{mname}.{f['name']}: unknown type {tname}")
                    f[type_key] = "unresolved"
                    f[ref_key] = tname
                else:
                    f[type_key], f[ref_key] = found
            if f.get("rep") and f["type"] in ("string", "bytes", "message", "unresolved"):
                f["packed"] = False
    return warnings


def compile_sources(sources):
    """Build a schema dict from (origin, text) pairs."""
    messages, enums, warnings = {}, {}, []
    _Parser(_WELL_KNOWN, messages, enums, "<well-known types>").parse()
    files = 0
    for origin, text in sources:
        try:
            _Parser(text, messages, enums, origin).parse()
            files += 1
        except (ProtoError, ValueError, IndexError) as exc:
            # One bad file must not hide every other message. Keep the
            # failure visible: proxyctl prints these warnings.
            warnings.append(f"skipped {origin}: {exc}")
    warnings += _link(messages, enums)
    return {
        "version": SCHEMA_VERSION,
        "loaded_at": int(time.time()),
        "files": files,
        "messages": messages,
        "enums": enums,
        "warnings": warnings,
    }


def compile_dirs(paths):
    """Build a schema dict from every .proto file under the given paths."""
    sources = []
    for raw in paths:
        root = Path(raw).expanduser().resolve()
        if root.is_file():
            found = [root]
        elif root.is_dir():
            found = sorted(root.rglob("*.proto"))
        else:
            raise ProtoError(f"no such file or directory: {root}")
        for p in found:
            sources.append((str(p), p.read_text(errors="replace")))
    if not sources:
        raise ProtoError("no .proto file found under: " + ", ".join(map(str, paths)))
    schema = compile_sources(sources)
    schema["sources"] = [str(Path(p).expanduser().resolve()) for p in paths]
    return schema


# -------------------------------------------------------------- wire format

def _read_varint(buf, pos):
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ProtoError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result & 0xFFFFFFFFFFFFFFFF, pos
        shift += 7
        if shift > 63:
            raise ProtoError("varint is too long")


def _varint(value):
    value &= 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _tag(number, wire_type):
    return _varint((number << 3) | wire_type)


def iter_fields(buf):
    """Yield (field number, wire type, value, raw bytes) for each field.

    The value is an int for a varint and bytes for every other wire type.
    `raw` is the whole field with its tag, so a caller can keep an unknown
    field byte for byte.
    """
    pos = 0
    size = len(buf)
    while pos < size:
        start = pos
        key, pos = _read_varint(buf, pos)
        number, wire_type = key >> 3, key & 7
        if number == 0:
            raise ProtoError("field number 0 is not valid")
        if wire_type == WT_VARINT:
            value, pos = _read_varint(buf, pos)
        elif wire_type == WT_64:
            value, pos = buf[pos:pos + 8], pos + 8
        elif wire_type == WT_32:
            value, pos = buf[pos:pos + 4], pos + 4
        elif wire_type == WT_LEN:
            length, pos = _read_varint(buf, pos)
            value, pos = buf[pos:pos + length], pos + length
        elif wire_type == WT_GROUP_START:
            pos = _skip_group(buf, pos, number)
            value = buf[start:pos]
        else:
            raise ProtoError(f"wire type {wire_type} is not valid")
        if pos > size:
            raise ProtoError("truncated field")
        yield number, wire_type, value, bytes(buf[start:pos])


def _skip_group(buf, pos, number):
    depth = 1
    while depth:
        key, pos = _read_varint(buf, pos)
        wire_type = key & 7
        if wire_type == WT_VARINT:
            _, pos = _read_varint(buf, pos)
        elif wire_type == WT_64:
            pos += 8
        elif wire_type == WT_32:
            pos += 4
        elif wire_type == WT_LEN:
            length, pos = _read_varint(buf, pos)
            pos += length
        elif wire_type == WT_GROUP_START:
            depth += 1
        elif wire_type == WT_GROUP_END:
            depth -= 1
        else:
            raise ProtoError(f"wire type {wire_type} is not valid")
        if pos > len(buf):
            raise ProtoError("truncated group")
    return pos


def _signed(value, bits):
    value &= (1 << bits) - 1
    return value - (1 << bits) if value >> (bits - 1) else value


def _float_out(value):
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    return value


def decode_raw(buf, depth=0):
    """Decode with no schema. Keys are field numbers; types are best guesses."""
    out = {}
    for number, wire_type, value, _raw in iter_fields(buf):
        if wire_type == WT_VARINT:
            item = value
        elif wire_type == WT_64:
            item = {"fixed64": struct.unpack("<Q", value)[0],
                    "double": _float_out(struct.unpack("<d", value)[0])}
        elif wire_type == WT_32:
            item = {"fixed32": struct.unpack("<I", value)[0],
                    "float": _float_out(struct.unpack("<f", value)[0])}
        elif wire_type == WT_LEN:
            item = _guess_len(bytes(value), depth)
        else:
            item = {"group": base64.b64encode(value).decode()}
        key = str(number)
        if key not in out:
            out[key] = item
        elif isinstance(out[key], list):
            out[key].append(item)
        else:
            out[key] = [out[key], item]
    return out


def _guess_len(value, depth):
    if not value:
        return ""
    try:
        text = value.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is not None and all(c.isprintable() or c in "\n\r\t" for c in text):
        return text
    if depth < MAX_DEPTH:
        try:
            nested = decode_raw(value, depth + 1)
            if nested:
                return nested
        except ProtoError:
            pass
    return {"bytes": base64.b64encode(value).decode()}


# ------------------------------------------------------------------ schema

class Schema:
    """A compiled schema with decode and encode."""

    def __init__(self, data):
        if data.get("version") != SCHEMA_VERSION:
            raise ProtoError(
                "proto/schema.json has an old format. Run `proxyctl proto load` again."
            )
        self.data = data
        self.messages = data.get("messages") or {}
        self.enums = data.get("enums") or {}
        self._index = {}
        self._enum_names = {}

    @classmethod
    def load(cls, path):
        try:
            return cls(json.loads(Path(path).read_text()))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProtoError(f"cannot read {path}: {exc}") from exc

    # ---- names

    def resolve(self, name):
        """Full message name for an exact name or a unique short name."""
        if name in self.messages:
            return name
        # Try the whole name, then each shorter dotted tail. A Kotlin import
        # carries the java_package, which differs from the proto package, so
        # `tech.example.api.FeedResponse` must still find `proto.api.FeedResponse`.
        parts = name.strip(".").split(".")
        for i in range(len(parts)):
            tail = ".".join(parts[i:])
            hits = [m for m in self.messages if m == tail or m.endswith("." + tail)]
            if len(hits) == 1:
                return hits[0]
            if hits:
                raise ProtoError(
                    f"message name {name!r} is ambiguous. Use one full name: "
                    + ", ".join(sorted(hits)[:8])
                )
        short = {m.rsplit(".", 1)[-1]: m for m in self.messages}
        near = difflib.get_close_matches(name.rsplit(".", 1)[-1], list(short), n=3)
        hint = (" Did you mean: " + ", ".join(short[n] for n in near) + "?") if near else ""
        raise ProtoError(
            f"no message named {name!r} in the loaded schema.{hint} "
            "Search with `proxyctl proto find <text>`."
        )

    def _msg(self, name):
        idx = self._index.get(name)
        if idx is None:
            msg = self.messages.get(name)
            if msg is None:
                raise ProtoError(f"no message named {name!r} in the loaded schema")
            by_num, by_name = {}, {}
            for f in msg["fields"]:
                by_num[f["n"]] = f
                by_name[f["name"]] = f
            for f in msg["fields"]:
                by_name.setdefault(_camel(f["name"]), f)
            idx = self._index[name] = (msg["fields"], by_num, by_name)
        return idx

    def _enum_name(self, ref, number):
        names = self._enum_names.get(ref)
        if names is None:
            names = {}
            for vname, vnum in (self.enums.get(ref) or {}).get("values", {}).items():
                names.setdefault(vnum, vname)
            self._enum_names[ref] = names
        return names.get(number, number)

    # ---- decode

    def decode(self, name, data, fill=False, strict=False, _depth=0):
        """Protobuf bytes -> dict.

        fill: also emit every field the message declares but the bytes do not
          carry: a default for a plain scalar, [] or {} for a repeated field or
          a map, null for a field with presence. A mock file made this way
          shows every field a person can edit.
        strict: raise when the bytes do not look like this message: no field
          matches, or a string field holds bytes that are not UTF-8. Wrong
          bytes can "decode" without an error, and a caller must not take
          that for success.
        """
        if _depth > MAX_DEPTH:
            raise ProtoError("message nesting is too deep")
        fields, by_num, _ = self._msg(name)
        values = {}
        unknown = bytearray()
        for number, wire_type, value, raw in iter_fields(data):
            f = by_num.get(number)
            if f is None or not _accepts(f, wire_type):
                unknown += raw
                continue
            ftype = f["type"]
            if ftype == "map":
                key, val = self._map_entry(f, value, fill, _depth)
                values.setdefault(number, {})[key] = val
            elif f.get("rep"):
                bucket = values.setdefault(number, [])
                if wire_type == WT_LEN and ftype not in (
                    "string", "bytes", "message", "unresolved"
                ):
                    bucket.extend(self._packed(f, value))
                elif ftype == "message":
                    bucket.append(self.decode(f["ref"], value, fill, False, _depth + 1))
                else:
                    bucket.append(self._scalar(f, ftype, value))
            elif ftype == "message":
                # A message field that appears twice merges. Concatenated
                # bytes decode to exactly that merge.
                values[number] = values.get(number, b"") + bytes(value)
            else:
                values[number] = self._scalar(f, ftype, value)

        if strict and data and (not values or self.fit(name, data) is None):
            raise ProtoError(
                f"the body does not decode as {name}. "
                "Find the right message with `proxyctl proto guess <flow id>`."
            )
        out = {}
        for f in fields:
            number = f["n"]
            if number in values:
                val = values[number]
                if f["type"] == "message" and not f.get("rep"):
                    val = self.decode(f["ref"], val, fill, False, _depth + 1)
                out[f["name"]] = val
            elif fill:
                out[f["name"]] = self._default(f)
        if unknown:
            out[UNKNOWN_KEY] = base64.b64encode(bytes(unknown)).decode()
        return out

    def _default(self, f):
        ftype = f["type"]
        if ftype == "map":
            return {}
        if f.get("rep"):
            return []
        if f.get("presence") or ftype in ("message", "unresolved"):
            return None
        if ftype == "enum":
            return self._enum_name(f["ref"], 0)
        if ftype in ("string", "bytes"):
            return ""
        if ftype == "bool":
            return False
        if ftype in ("float", "double"):
            return 0.0
        return 0

    def _scalar(self, f, ftype, value):
        if ftype == "string":
            return bytes(value).decode("utf-8", errors="replace")
        if ftype in ("bytes", "unresolved"):
            return base64.b64encode(bytes(value)).decode()
        if ftype == "bool":
            return value != 0
        if ftype == "enum":
            return self._enum_name(f["ref"], _signed(value, 32))
        if ftype == "int32":
            return _signed(value, 32)
        if ftype == "int64":
            return _signed(value, 64)
        if ftype == "uint32":
            return value & 0xFFFFFFFF
        if ftype == "uint64":
            return value
        if ftype == "sint32":
            value &= 0xFFFFFFFF
            return (value >> 1) ^ -(value & 1)
        if ftype == "sint64":
            return (value >> 1) ^ -(value & 1)
        fmt = _STRUCT[ftype]
        if len(value) != struct.calcsize(fmt):
            raise ProtoError(f"truncated {ftype} in field {f['name']}")
        number = struct.unpack(fmt, value)[0]
        return _float_out(number) if ftype in ("float", "double") else number

    def _packed(self, f, payload):
        ftype = f["type"]
        out = []
        if ftype in _STRUCT:
            size = struct.calcsize(_STRUCT[ftype])
            if len(payload) % size:
                raise ProtoError(f"truncated packed field {f['name']}")
            for i in range(0, len(payload), size):
                out.append(self._scalar(f, ftype, payload[i:i + size]))
        else:
            pos = 0
            while pos < len(payload):
                value, pos = _read_varint(payload, pos)
                out.append(self._scalar(f, ftype, value))
        return out

    def _map_entry(self, f, payload, fill, depth):
        key_field = {"name": f["name"] + ".key", "type": f["kt"]}
        val_field = {"name": f["name"] + ".value", "type": f["vt"], "ref": f.get("vref")}
        key = self._default(key_field)
        val = None
        for number, wire_type, value, _raw in iter_fields(payload):
            if number == 1 and wire_type == SCALARS.get(f["kt"]):
                key = self._scalar(key_field, f["kt"], value)
            elif number == 2 and _accepts(val_field, wire_type):
                if f["vt"] == "message":
                    val = self.decode(f["vref"], value, fill, False, depth + 1)
                else:
                    val = self._scalar(val_field, f["vt"], value)
        if val is None:
            if f["vt"] == "message":
                val = self.decode(f["vref"], b"", fill, False, depth + 1)
            else:
                val = self._default(val_field)
        if isinstance(key, bool):
            key = "true" if key else "false"
        return str(key), val

    # ---- encode

    def encode(self, name, obj, _path=""):
        """dict -> protobuf bytes. Raises ProtoError that names the bad key."""
        if not isinstance(obj, dict):
            raise ProtoError(
                f"{_path or '<root>'}: {name} must be a JSON object, "
                f"found {_kind(obj)}"
            )
        _, _, by_name = self._msg(name)
        chunks = []
        tail = b""
        oneofs = {}
        for key, val in obj.items():
            here = f"{_path}.{key}" if _path else str(key)
            if key == UNKNOWN_KEY:
                try:
                    tail = base64.b64decode(val, validate=True)
                except (binascii.Error, TypeError, ValueError):
                    raise ProtoError(f"{here}: not valid base64") from None
                continue
            f = by_name.get(key)
            if f is None:
                near = difflib.get_close_matches(str(key), list(by_name), n=3)
                hint = f" Did you mean: {', '.join(near)}?" if near else ""
                raise ProtoError(f"{here}: {name} has no field {key!r}.{hint}")
            if val is None:
                continue
            group = f.get("oneof")
            if group:
                if group in oneofs:
                    raise ProtoError(
                        f"{here}: oneof {group!r} already has a value in "
                        f"{oneofs[group]!r}. Set only one of them; make the "
                        "others null."
                    )
                oneofs[group] = key
            chunks.append((f["n"], self._enc_field(f, val, here)))
        chunks.sort(key=lambda c: c[0])
        return b"".join(c[1] for c in chunks) + tail

    def _enc_field(self, f, val, here):
        number, ftype = f["n"], f["type"]
        if ftype == "map":
            if not isinstance(val, dict):
                raise ProtoError(f"{here}: a map must be a JSON object, found {_kind(val)}")
            key_field = {"n": 1, "name": "key", "type": f["kt"], "presence": True}
            val_field = {"n": 2, "name": "value", "type": f["vt"],
                         "ref": f.get("vref"), "presence": True}
            out = []
            for k, v in val.items():
                entry = self._enc_single(key_field, _map_key(f["kt"], k, here), f"{here}.{k}")
                if v is not None:
                    entry += self._enc_single(val_field, v, f"{here}.{k}")
                out.append(_tag(number, WT_LEN) + _varint(len(entry)) + entry)
            return b"".join(out)
        if f.get("rep"):
            if not isinstance(val, list):
                raise ProtoError(f"{here}: a repeated field must be a JSON array, found {_kind(val)}")
            if f.get("packed") and ftype not in ("string", "bytes", "message"):
                payload = b"".join(
                    self._enc_value(f, ftype, item, f"{here}.{i}")
                    for i, item in enumerate(val)
                )
                if not payload:
                    return b""
                return _tag(number, WT_LEN) + _varint(len(payload)) + payload
            item_field = dict(f, presence=True)
            return b"".join(
                self._enc_single(item_field, item, f"{here}.{i}")
                for i, item in enumerate(val)
            )
        return self._enc_single(f, val, here)

    def _enc_single(self, f, val, here):
        ftype = f["type"]
        if ftype == "message":
            body = self.encode(f["ref"], val, here)
            return _tag(f["n"], WT_LEN) + _varint(len(body)) + body
        if ftype == "unresolved":
            raise ProtoError(
                f"{here}: the schema has no definition for type {f.get('ref')}. "
                "Load the directory that holds it with `proxyctl proto load`."
            )
        payload = self._enc_value(f, ftype, val, here)
        if not f.get("presence") and _is_default(ftype, val, payload):
            return b""  # proto3 does not put a default value on the wire
        if ftype in ("string", "bytes"):
            return _tag(f["n"], WT_LEN) + _varint(len(payload)) + payload
        wire_type = WT_VARINT if ftype == "enum" else SCALARS[ftype]
        return _tag(f["n"], wire_type) + payload

    def _enc_value(self, f, ftype, val, here):
        if ftype == "string":
            if not isinstance(val, str):
                raise ProtoError(f"{here}: expected a string, found {_kind(val)}")
            return val.encode("utf-8", errors="replace")
        if ftype == "bytes":
            if not isinstance(val, str):
                raise ProtoError(f"{here}: expected a base64 string, found {_kind(val)}")
            try:
                return base64.b64decode(val, validate=True)
            except (binascii.Error, ValueError):
                raise ProtoError(f"{here}: not valid base64") from None
        if ftype == "bool":
            if not isinstance(val, bool):
                raise ProtoError(f"{here}: expected true or false, found {_kind(val)}")
            return _varint(1 if val else 0)
        if ftype == "enum":
            if isinstance(val, str):
                values = (self.enums.get(f["ref"]) or {}).get("values", {})
                if val not in values:
                    near = difflib.get_close_matches(val, list(values), n=3)
                    hint = f" Did you mean: {', '.join(near)}?" if near else ""
                    raise ProtoError(
                        f"{here}: enum {f['ref']} has no value {val!r}.{hint}"
                    )
                val = values[val]
            return _varint(_as_int("int32", val, here))
        if ftype in ("float", "double"):
            return struct.pack(_STRUCT[ftype], _as_float(val, here))
        number = _as_int(ftype, val, here)
        if ftype in _STRUCT:
            return struct.pack(_STRUCT[ftype], number)
        if ftype == "sint32":
            return _varint(((number << 1) ^ (number >> 31)) & 0xFFFFFFFF)
        if ftype == "sint64":
            return _varint((number << 1) ^ (number >> 63))
        return _varint(number)

    # ---- guess

    def fit(self, name, data, _depth=0):
        """How well bytes match a message: (known fields, unknown fields).

        None means a hard mismatch: a field number carries the wrong wire
        type, or a string is not UTF-8, or the bytes are not protobuf.
        """
        _, by_num, _ = self._msg(name)
        known = unknown = 0
        try:
            for number, wire_type, value, _raw in iter_fields(data):
                f = by_num.get(number)
                if f is None:
                    unknown += 1
                    continue
                if not _accepts(f, wire_type):
                    return None
                known += 1
                ftype = f["type"]
                if ftype == "string":
                    try:
                        bytes(value).decode("utf-8")
                    except UnicodeDecodeError:
                        return None
                elif ftype == "message" and _depth < 6:
                    sub = self.fit(f["ref"], value, _depth + 1)
                    if sub is None:
                        return None
                    known += sub[0]
                    unknown += sub[1]
        except ProtoError:
            return None
        return known, unknown

    def guess(self, data, prefer="", limit=10):
        """Rank every message by how well it matches the bytes."""
        ranked = []
        for name in self.messages:
            if name.startswith("google.protobuf."):
                continue
            score = self.fit(name, data)
            if score is None or score[0] == 0:
                continue
            known, unknown = score
            bonus = 0 if prefer and prefer.lower() in name.lower() else 1
            # Matched fields count for a message, unknown fields against it.
            # Do not sort on the unknown count alone: a tiny message that
            # matches one field with nothing unknown would beat the right
            # message whenever the schema is a little older than the server.
            ranked.append((unknown - known, unknown, bonus, name, known))
        ranked.sort()
        return [(name, known, unknown) for _s, unknown, _b, name, known in ranked[:limit]]

    def describe(self, name):
        """One line per field, for `proxyctl proto show`."""
        fields, _, _ = self._msg(name)
        rows = []
        for f in sorted(fields, key=lambda x: x["n"]):
            if f["type"] == "map":
                kind = f"map<{f['kt']}, {f.get('vref') or f['vt']}>"
            else:
                kind = f.get("ref") or f["type"]
                if f.get("rep"):
                    kind = f"repeated {kind}"
            extra = f"  (oneof {f['oneof']})" if f.get("oneof") else ""
            rows.append((f["n"], f["name"], kind + extra))
        return rows


# ------------------------------------------------------------------ helpers

def _camel(name):
    return re.sub(r"_([a-zA-Z0-9])", lambda m: m.group(1).upper(), name)


def _kind(val):
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "a boolean"
    if isinstance(val, (int, float)):
        return f"the number {val}"
    if isinstance(val, str):
        shown = val if len(val) <= 30 else val[:27] + "..."
        return f"the string {shown!r}"
    return "an array" if isinstance(val, list) else "an object"


def _accepts(f, wire_type):
    ftype = f["type"]
    if ftype in ("map", "message", "string", "bytes", "unresolved"):
        return wire_type == WT_LEN
    expected = WT_VARINT if ftype == "enum" else SCALARS[ftype]
    if wire_type == expected:
        return True
    # A repeated scalar may arrive packed or not, whatever the schema says.
    return bool(f.get("rep")) and wire_type == WT_LEN


def _as_int(ftype, val, here):
    if isinstance(val, bool):
        raise ProtoError(f"{here}: expected an integer ({ftype}), found a boolean")
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    if isinstance(val, str):
        try:
            val = int(val)
        except ValueError:
            raise ProtoError(
                f"{here}: expected an integer ({ftype}), found {_kind(val)}"
            ) from None
    if not isinstance(val, int):
        raise ProtoError(f"{here}: expected an integer ({ftype}), found {_kind(val)}")
    low, high = _INT_RANGE[ftype]
    if not low <= val <= high:
        raise ProtoError(f"{here}: {val} is out of range for {ftype}")
    return val


def _as_float(val, here):
    if isinstance(val, bool):
        raise ProtoError(f"{here}: expected a number, found a boolean")
    if isinstance(val, (int, float)):
        return float(val)
    if val in ("NaN", "Infinity", "-Infinity"):
        return float(val.replace("Infinity", "inf"))
    raise ProtoError(f"{here}: expected a number, found {_kind(val)}")


def _is_default(ftype, val, payload):
    if ftype in ("string", "bytes"):
        return not payload
    if ftype in ("float", "double"):
        return not any(payload)
    if ftype == "bool":
        return val is False
    return payload in (b"\x00", b"\x00" * 4, b"\x00" * 8)


def _map_key(key_type, key, here):
    if key_type == "string":
        return key
    if key_type == "bool":
        if key in ("true", "false"):
            return key == "true"
        raise ProtoError(f"{here}: a bool map key must be \"true\" or \"false\"")
    return key  # _as_int accepts a numeric string


def unwrap(raw):
    """Undo gzip when a saved body still carries it.

    Older dev-proxy versions saved a protobuf body exactly as it came over
    the wire, content-encoding included.
    """
    if raw[:2] == b"\x1f\x8b":
        import gzip
        try:
            return gzip.decompress(raw)
        except (OSError, EOFError):
            return raw
    return raw
