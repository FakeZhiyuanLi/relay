"""A small TOML reader for relay.toml on Python 3.9 and 3.10, which have no tomllib.

It supports what relay's config needs: [tables], [[arrays of tables]], dotted table names, bare and quoted
keys, basic and literal strings, integers, floats, booleans, and arrays (also over several lines) of those.
On Python 3.11 and newer, relay.config uses tomllib instead.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple


class TomlError(ValueError):
    pass


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_INT = re.compile(r"[+-]?(0|[1-9](_?\d)*)$")
_FLOAT = re.compile(r"[+-]?(0|[1-9](_?\d)*)(\.\d(_?\d)*)?([eE][+-]?\d+)?$")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def loads(text: str) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    table = root
    p = _Parser(text)
    while True:
        p.skip_ws_comments_newlines()
        if p.eof():
            break
        line = p.line
        if p.peek() == "[":
            if p.peek(2) == "[[":
                p.pos += 2
                keys = p.key_path()
                p.skip_ws()
                p.expect("]]")
                parent = _descend(root, keys[:-1], line)
                arr = parent.setdefault(keys[-1], [])
                if not isinstance(arr, list):
                    raise TomlError(f"line {line}: {'.'.join(keys)} is not an array of tables")
                table = {}
                arr.append(table)
            else:
                p.pos += 1
                keys = p.key_path()
                p.skip_ws()
                p.expect("]")
                parent = _descend(root, keys[:-1], line)
                if keys[-1] in parent and not isinstance(parent[keys[-1]], dict):
                    raise TomlError(f"line {line}: {'.'.join(keys)} is already a value")
                table = parent.setdefault(keys[-1], {})
        else:
            keys = p.key_path()
            p.skip_ws()
            p.expect("=")
            p.skip_ws()
            value = p.value()
            target = _descend(table, keys[:-1], line)
            if keys[-1] in target:
                raise TomlError(f"line {line}: duplicate key {'.'.join(keys)}")
            target[keys[-1]] = value
        p.end_of_line()
    return root


def _descend(table: Dict[str, Any], keys: List[str], line: int) -> Dict[str, Any]:
    for k in keys:
        nxt = table.setdefault(k, {})
        if isinstance(nxt, list):
            if not nxt or not isinstance(nxt[-1], dict):
                raise TomlError(f"line {line}: {k} is not a table")
            nxt = nxt[-1]
        if not isinstance(nxt, dict):
            raise TomlError(f"line {line}: {k} is not a table")
        table = nxt
    return table


class _Parser:
    def __init__(self, text: str) -> None:
        self.s = text.replace("\r\n", "\n")
        self.pos = 0

    @property
    def line(self) -> int:
        return self.s.count("\n", 0, self.pos) + 1

    def eof(self) -> bool:
        return self.pos >= len(self.s)

    def peek(self, n: int = 1) -> str:
        return self.s[self.pos : self.pos + n]

    def expect(self, token: str) -> None:
        if not self.s.startswith(token, self.pos):
            raise TomlError(f"line {self.line}: expected {token!r}")
        self.pos += len(token)

    def skip_ws(self) -> None:
        while not self.eof() and self.s[self.pos] in " \t":
            self.pos += 1

    def skip_comment(self) -> None:
        if self.peek() == "#":
            while not self.eof() and self.s[self.pos] != "\n":
                self.pos += 1

    def skip_ws_comments_newlines(self) -> None:
        while not self.eof():
            c = self.s[self.pos]
            if c in " \t\n":
                self.pos += 1
            elif c == "#":
                self.skip_comment()
            else:
                break

    def end_of_line(self) -> None:
        self.skip_ws()
        self.skip_comment()
        if not self.eof():
            if self.s[self.pos] != "\n":
                raise TomlError(f"line {self.line}: unexpected text after a value")
            self.pos += 1

    def key_path(self) -> List[str]:
        keys = [self.key()]
        while True:
            self.skip_ws()
            if self.peek() == ".":
                self.pos += 1
                self.skip_ws()
                keys.append(self.key())
            else:
                return keys

    def key(self) -> str:
        self.skip_ws()
        c = self.peek()
        if c == '"':
            return self.basic_string()
        if c == "'":
            return self.literal_string()
        m = _BARE_KEY.match(self.s, self.pos)
        if not m:
            raise TomlError(f"line {self.line}: expected a key")
        self.pos = m.end()
        return m.group(0)

    def value(self) -> Any:
        c = self.peek()
        if c == '"':
            if self.peek(3) == '"""':
                raise TomlError(f"line {self.line}: multi-line strings are not supported")
            return self.basic_string()
        if c == "'":
            if self.peek(3) == "'''":
                raise TomlError(f"line {self.line}: multi-line strings are not supported")
            return self.literal_string()
        if c == "[":
            return self.array()
        if c == "{":
            return self.inline_table()
        m = re.compile(r"[^\s,\]\}#]+").match(self.s, self.pos)
        if not m:
            raise TomlError(f"line {self.line}: expected a value")
        token = m.group(0)
        self.pos = m.end()
        return _scalar(token, self.line)

    def basic_string(self) -> str:
        self.expect('"')
        out: List[str] = []
        while True:
            if self.eof() or self.s[self.pos] == "\n":
                raise TomlError(f"line {self.line}: unterminated string")
            c = self.s[self.pos]
            self.pos += 1
            if c == '"':
                return "".join(out)
            if c == "\\":
                e = self.s[self.pos : self.pos + 1]
                self.pos += 1
                if e in _ESCAPES:
                    out.append(_ESCAPES[e])
                elif e in ("u", "U"):
                    n = 4 if e == "u" else 8
                    digits = self.s[self.pos : self.pos + n]
                    if not re.fullmatch(r"[0-9A-Fa-f]{%d}" % n, digits):
                        raise TomlError(f"line {self.line}: bad unicode escape")
                    out.append(chr(int(digits, 16)))
                    self.pos += n
                else:
                    raise TomlError(f"line {self.line}: bad escape \\{e}")
            else:
                out.append(c)

    def literal_string(self) -> str:
        self.expect("'")
        end = self.s.find("'", self.pos)
        nl = self.s.find("\n", self.pos)
        if end < 0 or (0 <= nl < end):
            raise TomlError(f"line {self.line}: unterminated string")
        value = self.s[self.pos : end]
        self.pos = end + 1
        return value

    def array(self) -> List[Any]:
        self.expect("[")
        items: List[Any] = []
        while True:
            self.skip_ws_comments_newlines()
            if self.peek() == "]":
                self.pos += 1
                return items
            items.append(self.value())
            self.skip_ws_comments_newlines()
            if self.peek() == ",":
                self.pos += 1
            elif self.peek() == "]":
                self.pos += 1
                return items
            else:
                raise TomlError(f"line {self.line}: expected , or ] in an array")

    def inline_table(self) -> Dict[str, Any]:
        self.expect("{")
        out: Dict[str, Any] = {}
        self.skip_ws()
        if self.peek() == "}":
            self.pos += 1
            return out
        while True:
            keys = self.key_path()
            self.skip_ws()
            self.expect("=")
            self.skip_ws()
            target = _descend(out, keys[:-1], self.line)
            if keys[-1] in target:
                raise TomlError(f"line {self.line}: duplicate key {'.'.join(keys)}")
            target[keys[-1]] = self.value()
            self.skip_ws()
            if self.peek() == ",":
                self.pos += 1
                self.skip_ws()
            elif self.peek() == "}":
                self.pos += 1
                return out
            else:
                raise TomlError(f"line {self.line}: expected , or }} in an inline table")


def _scalar(token: str, line: int) -> Any:
    if token == "true":
        return True
    if token == "false":
        return False
    if _INT.match(token):
        return int(token.replace("_", ""))
    if _FLOAT.match(token):
        return float(token.replace("_", ""))
    raise TomlError(f"line {line}: cannot read value {token!r}")


def load_path(path: str) -> Tuple[Dict[str, Any], str]:
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    return loads(text), text
