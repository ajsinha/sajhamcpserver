"""
SAJHA MCP Server — JMS selectors: the small, safe subset of SQL-92 a broker connection may push down.
Copyright All rights Reserved 2025-2030, Ashutosh Sinha, Email: ajsinha@gmail.com

A selector filters at the broker (docs/architecture/Streaming Tools.md §16.5). It comes only from a
stream tool's configuration (``stream.source.selector``), written by an administrator or a tool
author and checked when the tool is loaded or saved; it is never a tool argument, so a model never
writes one. :func:`check` parses it against the grammar below and returns the canonical text that is
sent to the broker (rebuilt from the parsed tokens, so nothing that did not parse reaches the broker)
or the problems found.

Grammar (header and property names compared with literals; no arithmetic, no functions)::

    selector   := or
    or         := and ( OR and )*
    and        := not ( AND not )*
    not        := [ NOT ] primary
    primary    := '(' or ')'
                | name cmp literal                     cmp: = <> < > <= >=
                | name [ NOT ] IN '(' literal, ... ')'  (string literals)
                | name [ NOT ] LIKE 'pattern' [ ESCAPE 'c' ]
                | name [ NOT ] BETWEEN number AND number
                | name IS [ NOT ] NULL
    name       := a JMS header (JMSType, JMSPriority, ...) or a property: letters, digits, _ and $, and .
    literal    := 'text' ('' for a quote) | integer | decimal | TRUE | FALSE

Limits: :data:`MAX_LENGTH` characters, :data:`MAX_TERMS` comparisons, :data:`MAX_DEPTH` nesting.
"""

from __future__ import annotations

import re
from typing import List, Tuple

MAX_LENGTH = 1000
MAX_TERMS = 50
MAX_DEPTH = 10

RESERVED = {'AND', 'OR', 'NOT', 'IN', 'LIKE', 'ESCAPE', 'BETWEEN', 'IS', 'NULL', 'TRUE', 'FALSE'}
_TOKEN = re.compile(r"""\s*(?:
    (?P<str>'(?:[^']|'')*')
  | (?P<num>[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?)
  | (?P<op><>|<=|>=|=|<|>)
  | (?P<punct>[(),])
  | (?P<name>[A-Za-z_$][A-Za-z0-9_$.]*)
)""", re.VERBOSE)


class SelectorError(ValueError):
    pass


def _tokens(text: str) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    pos, n = 0, len(text)
    while pos < n:
        if text[pos:].strip() == '':
            break
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise SelectorError(f'unexpected text at character {pos + 1}: {text[pos:pos + 12]!r}')
        kind = m.lastgroup or ''
        val = m.group(kind)
        if kind == 'name' and val.upper() in RESERVED:
            kind, val = 'kw', val.upper()
        out.append((kind, val))
        pos = m.end()
    return out


class _Parser:
    def __init__(self, toks: List[Tuple[str, str]]):
        self.t = toks
        self.i = 0
        self.terms = 0

    def peek(self, k: int = 0) -> Tuple[str, str]:
        j = self.i + k
        return self.t[j] if j < len(self.t) else ('end', '')

    def take(self) -> Tuple[str, str]:
        tok = self.peek()
        self.i += 1
        return tok

    def kw(self, word: str) -> bool:
        if self.peek() == ('kw', word):
            self.i += 1
            return True
        return False

    def expect(self, kind: str, val: str = '') -> str:
        k, v = self.take()
        if k != kind or (val and v != val):
            want = val or kind
            raise SelectorError(f'expected {want}, found {v or "the end"}')
        return v

    def parse(self) -> str:
        if not self.t:
            raise SelectorError('the selector is empty')
        out = self.or_(0)
        if self.peek()[0] != 'end':
            raise SelectorError(f'unexpected {self.peek()[1]!r} after a complete condition')
        return out

    def or_(self, depth: int) -> str:
        parts = [self.and_(depth)]
        while self.kw('OR'):
            parts.append(self.and_(depth))
        return ' OR '.join(parts)

    def and_(self, depth: int) -> str:
        parts = [self.not_(depth)]
        while self.kw('AND'):
            parts.append(self.not_(depth))
        return ' AND '.join(parts)

    def not_(self, depth: int) -> str:
        if self.kw('NOT'):
            return 'NOT ' + self.primary(depth)
        return self.primary(depth)

    def primary(self, depth: int) -> str:
        if self.peek() == ('punct', '('):
            if depth + 1 > MAX_DEPTH:
                raise SelectorError(f'nested more than {MAX_DEPTH} deep')
            self.take()
            inner = self.or_(depth + 1)
            self.expect('punct', ')')
            return f'({inner})'
        k, name = self.take()
        if k != 'name':
            raise SelectorError(f'expected a header or property name, found {name or "the end"}')
        self.terms += 1
        if self.terms > MAX_TERMS:
            raise SelectorError(f'more than {MAX_TERMS} comparisons')
        k, v = self.peek()
        if k == 'op':
            self.take()
            return f'{name} {v} {self.literal()}'
        if self.kw('IS'):
            neg = self.kw('NOT')
            self.expect('kw', 'NULL')
            return f'{name} IS {"NOT " if neg else ""}NULL'
        neg = 'NOT ' if self.kw('NOT') else ''
        if self.kw('IN'):
            self.expect('punct', '(')
            items = [self.string()]
            while self.peek() == ('punct', ','):
                self.take()
                items.append(self.string())
            self.expect('punct', ')')
            if len(items) > MAX_TERMS:
                raise SelectorError(f'IN lists more than {MAX_TERMS} values')
            return f'{name} {neg}IN ({", ".join(items)})'
        if self.kw('LIKE'):
            pat = self.string()
            esc = ''
            if self.kw('ESCAPE'):
                e = self.string()
                if len(e) != 3:
                    raise SelectorError('ESCAPE takes one character')
                esc = f' ESCAPE {e}'
            return f'{name} {neg}LIKE {pat}{esc}'
        if self.kw('BETWEEN'):
            lo = self.number()
            self.expect('kw', 'AND')
            hi = self.number()
            return f'{name} {neg}BETWEEN {lo} AND {hi}'
        raise SelectorError(f'after {name}: expected a comparison (=, <>, <, >, <=, >=), IN, LIKE, BETWEEN or IS')

    def literal(self) -> str:
        k, v = self.peek()
        if k == 'str':
            return self.string()
        if k == 'num':
            return self.number()
        if k == 'kw' and v in ('TRUE', 'FALSE'):
            self.take()
            return v
        raise SelectorError(f'expected a literal (\'text\', a number, TRUE or FALSE), found {v or "the end"}')

    def string(self) -> str:
        return self.expect('str')

    def number(self) -> str:
        return self.expect('num')


def check(text: str) -> Tuple[str, List[str]]:
    """(canonical selector, problems). The canonical text is what goes to the broker."""
    if not isinstance(text, str):
        return '', ['a selector is text']
    s = text.strip()
    if len(s) > MAX_LENGTH:
        return '', [f'longer than {MAX_LENGTH} characters']
    if any(ord(c) < 32 for c in s):
        return '', ['control characters (such as a line break) are not allowed']
    try:
        return _Parser(_tokens(s)).parse(), []
    except SelectorError as e:
        return '', [str(e)]
