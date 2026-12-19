"""Minimal YAML subset reader and writer for sdlc state files (stdlib only).

Covers what sdlc writes and what people normally hand-edit in config: block
mappings, block sequences of scalars or mappings, flow sequences of scalars,
plain and quoted scalars, block literals (`|`, `|-`), and `#` comments. Dates
and other exotic types stay strings, so a round trip never changes a value's type.
"""
from __future__ import annotations

import json
import re

_INT = re.compile(r"^[-+]?\d+$")
_FLOAT = re.compile(r"^[-+]?(\d+\.\d*|\.\d+|\d+(\.\d*)?[eE][-+]?\d+)$")
_PLAIN_KEY = re.compile(r"^[A-Za-z0-9_.\-/]+$")
_RESERVED = {"true", "false", "null", "~", "yes", "no", "on", "off", ""}


class YamlError(ValueError):
    pass


class _Line:
    __slots__ = ("indent", "text", "no")

    def __init__(self, indent: int, text: str, no: int):
        self.indent, self.text, self.no = indent, text, no


def _strip_comment(s: str) -> str:
    in_s = in_d = False
    i = 0
    while i < len(s):
        ch = s[i]
        if in_d and ch == "\\":
            i += 2
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d and (i == 0 or s[i - 1] in " \t"):
            return s[:i].rstrip()
        i += 1
    return s.rstrip()


def _split_flow(inner: str) -> list[str]:
    parts, buf, in_s, in_d = [], [], False, False
    for ch in inner:
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        if ch == "," and not in_s and not in_d:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _scalar(tok: str):
    tok = tok.strip()
    if tok.startswith("[") and tok.endswith("]"):
        return [_scalar(p) for p in _split_flow(tok[1:-1])]
    if tok == "{}":
        return {}
    if tok.startswith("{"):
        raise YamlError(f"flow mappings are not supported: {tok}")
    if len(tok) >= 2 and tok[0] == tok[-1] == '"':
        return json.loads(tok)
    if len(tok) >= 2 and tok[0] == tok[-1] == "'":
        return tok[1:-1].replace("''", "'")
    low = tok.lower()
    if low in ("", "~", "null"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT.match(tok):
        return int(tok)
    if _FLOAT.match(tok):
        return float(tok)
    return tok


def _split_key(text: str, no: int) -> tuple[str, str]:
    in_s = in_d = False
    for i, ch in enumerate(text):
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == ":" and not in_s and not in_d and (i + 1 == len(text) or text[i + 1] in " \t"):
            key = text[:i].strip()
            if len(key) >= 2 and key[0] == key[-1] and key[0] in "'\"":
                key = _scalar(key)
            return str(key), text[i + 1:].strip()
    raise YamlError(f"line {no}: expected 'key: value', got {text!r}")


class _Parser:
    def __init__(self, text: str):
        self.raw = text.splitlines()
        self.lines: list[_Line] = []
        for no, raw in enumerate(self.raw, 1):
            if "\t" in raw[: len(raw) - len(raw.lstrip())]:
                raise YamlError(f"line {no}: tabs are not allowed for indentation")
            body = _strip_comment(raw)
            if not body.strip() or body.strip() == "---":
                continue
            self.lines.append(_Line(len(body) - len(body.lstrip(" ")), body.strip(), no))

    def parse(self):
        if not self.lines:
            return {}
        value, i = self._block(0, self.lines[0].indent)
        if i != len(self.lines):
            raise YamlError(f"line {self.lines[i].no}: unexpected indentation")
        return value

    def _is_seq(self, ln: _Line) -> bool:
        return ln.text == "-" or ln.text.startswith("- ")

    def _block(self, i: int, indent: int):
        if self._is_seq(self.lines[i]):
            return self._seq(i, indent)
        return self._map(i, indent)

    def _literal(self, start_no: int, indent: int, style: str) -> tuple[str, int]:
        # Collect raw lines after the `key: |` line that are blank or deeper than `indent`.
        out, j = [], start_no
        while j < len(self.raw):
            raw = self.raw[j]
            if raw.strip() and len(raw) - len(raw.lstrip(" ")) <= indent:
                break
            out.append(raw)
            j += 1
        while out and not out[-1].strip():
            out.pop()
        pad = min((len(r) - len(r.lstrip(" ")) for r in out if r.strip()), default=0)
        text = "\n".join(r[pad:] for r in out)
        if style == "|" and text:
            text += "\n"
        return text, j

    def _skip_to_raw(self, i: int, raw_no: int) -> int:
        while i < len(self.lines) and self.lines[i].no <= raw_no:
            i += 1
        return i

    def _value_after_key(self, i: int, ln: _Line, rest: str, indent: int):
        if rest in ("|", "|-", "|+"):
            text, end_no = self._literal(ln.no, indent, rest)
            return text, self._skip_to_raw(i + 1, end_no)
        if rest:
            return _scalar(rest), i + 1
        nxt = self.lines[i + 1] if i + 1 < len(self.lines) else None
        if nxt is not None and nxt.indent > indent:
            return self._block(i + 1, nxt.indent)
        if nxt is not None and nxt.indent == indent and self._is_seq(nxt):
            return self._seq(i + 1, indent)
        return None, i + 1

    def _map(self, i: int, indent: int):
        out: dict = {}
        while i < len(self.lines):
            ln = self.lines[i]
            if ln.indent < indent:
                break
            if ln.indent > indent:
                raise YamlError(f"line {ln.no}: unexpected indentation")
            if self._is_seq(ln):
                break
            key, rest = _split_key(ln.text, ln.no)
            out[key], i = self._value_after_key(i, ln, rest, indent)
        return out, i

    def _seq(self, i: int, indent: int):
        out: list = []
        while i < len(self.lines):
            ln = self.lines[i]
            if ln.indent != indent or not self._is_seq(ln):
                if ln.indent > indent:
                    raise YamlError(f"line {ln.no}: unexpected indentation")
                break
            rest = ln.text[1:].strip()
            if not rest:
                nxt = self.lines[i + 1] if i + 1 < len(self.lines) else None
                if nxt is not None and nxt.indent > indent:
                    val, i = self._block(i + 1, nxt.indent)
                else:
                    val, i = None, i + 1
                out.append(val)
                continue
            is_map = False
            if not rest.startswith(("[", '"', "'")):
                try:
                    _split_key(rest, ln.no)
                    is_map = True
                except YamlError:
                    is_map = False
            if is_map:
                col = indent + (len(ln.text) - len(ln.text[1:].lstrip()))
                self.lines[i] = _Line(col, rest, ln.no)
                val, i = self._map(i, col)
                out.append(val)
            else:
                out.append(_scalar(rest))
                i += 1
        return out, i


def load(text: str):
    """Parse YAML-subset text into Python dicts, lists, and scalars."""
    return _Parser(text).parse()


def _fmt_scalar(v) -> str:
    if v is None:
        return ""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v)
    if (s.lower() in _RESERVED or _INT.match(s) or _FLOAT.match(s) or s != s.strip()
            or "\n" in s or ": " in s or " #" in s or s.endswith(":")
            or s[0] in "-?:,[]{}#&*!|>'\"%@`"):
        return json.dumps(s, ensure_ascii=False)
    return s


def _fmt_key(k) -> str:
    k = str(k)
    return k if _PLAIN_KEY.match(k) and k.lower() not in _RESERVED else json.dumps(k)


def _is_scalar(v) -> bool:
    return v is None or isinstance(v, (str, int, float, bool))


def _dump(obj, indent: int, out: list[str]) -> None:
    pad = " " * indent
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = _fmt_key(k)
            if isinstance(v, str) and "\n" in v:
                style = "|" if v.endswith("\n") else "|-"
                out.append(f"{pad}{key}: {style}")
                for line in v.rstrip("\n").split("\n"):
                    out.append(f"{pad}  {line}" if line else "")
            elif _is_scalar(v):
                val = _fmt_scalar(v)
                out.append(f"{pad}{key}:" + (f" {val}" if val else ""))
            elif isinstance(v, list) and not v:
                out.append(f"{pad}{key}: []")
            elif isinstance(v, dict) and not v:
                out.append(f"{pad}{key}: {{}}")
            elif isinstance(v, list) and all(_is_scalar(x) and "\n" not in str(x) for x in v) \
                    and len(", ".join(_fmt_scalar(x) for x in v)) + len(pad) + len(key) < 88:
                out.append(f"{pad}{key}: [" + ", ".join(_fmt_scalar(x) or '""' for x in v) + "]")
            else:
                out.append(f"{pad}{key}:")
                _dump(v, indent + 2, out)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, dict) and v:
                sub: list[str] = []
                _dump(v, indent + 2, sub)
                first = sub[0]
                out.append(f"{pad}- {first[indent + 2:]}")
                out.extend(sub[1:])
            elif isinstance(v, str) and "\n" in v:
                out.append(f"{pad}- {json.dumps(v, ensure_ascii=False)}")
            elif _is_scalar(v):
                out.append(f"{pad}- {_fmt_scalar(v) or chr(34) * 2}")
            else:
                out.append(f"{pad}-")
                _dump(v, indent + 2, out)
    else:
        out.append(pad + _fmt_scalar(obj))


def dump(obj) -> str:
    """Serialize dicts, lists, and scalars into YAML-subset text that `load` reads back."""
    out: list[str] = []
    _dump(obj, 0, out)
    return "\n".join(out) + "\n"
