from pathlib import Path
import re
from typing import Iterable, Optional, Union


IGNORE_FILE_NAME = ".codefindignore"


def _find_char_class_end(pattern: str, start: int) -> int:
    pos = start + 1
    length = len(pattern)
    if pos < length and pattern[pos] == "!":
        pos += 1
    if pos < length and pattern[pos] == "]":
        pos += 1
    return pattern.find("]", pos)


def _build_char_class(content: str) -> Optional[str]:
    escaped = content.replace("[", r"\[")
    if escaped.startswith("!"):
        negated = escaped[1:]
        if "/" not in negated:
            negated += "/"
        class_expr = f"[^{negated}]"
    elif escaped.startswith("^"):
        class_expr = f"[\\{escaped}]"
    else:
        class_expr = f"[{escaped}]"
    try:
        re.compile(class_expr)
    except re.error:
        return None
    return class_expr


_MAX_DOUBLE_STARS = 3

_LITERAL = 0
_ANY_ONE = 1
_STAR = 2
_DOUBLE_STAR = 3
_GLOBSTAR_SLASH = 4
_CLASS = 5
_GLOBSTAR_CONSUME = 6


class _GlobMatcher:
    # NFA simulation over pattern tokens: O(len(pattern) * len(text)) worst
    # case, so no pattern can cause catastrophic backtracking.
    def __init__(self, tokens: list[tuple[int, object]]):
        self._tokens = tokens

    def _closure(self, states: set[int]) -> set[int]:
        closed = set(states)
        queue = sorted(closed)
        for state in queue:
            if state >= len(self._tokens):
                continue
            kind = self._tokens[state][0]
            if kind in (_STAR, _DOUBLE_STAR):
                skip = state + 1
            elif kind == _GLOBSTAR_SLASH:
                skip = state + 2
            else:
                continue
            if skip not in closed:
                closed.add(skip)
                queue.append(skip)
        return closed

    def match(self, target: str) -> bool:
        tokens = self._tokens
        accept = len(tokens)
        active = self._closure({0})
        for char in target:
            nxt: set[int] = set()
            for state in active:
                if state == accept:
                    continue
                kind, value = tokens[state]
                if kind == _LITERAL:
                    if char == value:
                        nxt.add(state + 1)
                elif kind == _ANY_ONE:
                    if char != "/":
                        nxt.add(state + 1)
                elif kind == _CLASS:
                    if value.match(char):
                        nxt.add(state + 1)
                elif kind == _STAR:
                    if char != "/":
                        nxt.add(state)
                elif kind == _DOUBLE_STAR:
                    nxt.add(state)
                elif kind == _GLOBSTAR_SLASH:
                    nxt.add(state + 1)
                    if char == "/":
                        nxt.add(state + 2)
                elif kind == _GLOBSTAR_CONSUME:
                    nxt.add(state)
                    if char == "/":
                        nxt.add(state + 1)
            if not nxt:
                return False
            active = self._closure(nxt)
        return accept in active


def _compile_glob(pattern: str) -> _GlobMatcher:
    # The literal guard counts the raw pattern so the fallback matches the
    # user's original text, not the ***-collapsed form.
    if len(re.findall(r"\*\*", pattern)) > _MAX_DOUBLE_STARS:
        return _GlobMatcher([(_LITERAL, char) for char in pattern])
    pattern = re.sub(r"\*{3,}", "**", pattern)
    tokens: list[tuple[int, object]] = []
    index = 0
    length = len(pattern)

    while index < length:
        char = pattern[index]
        if char == "*":
            if index + 1 < length and pattern[index + 1] == "*":
                if index + 2 < length and pattern[index + 2] == "/":
                    tokens.append((_GLOBSTAR_SLASH, None))
                    tokens.append((_GLOBSTAR_CONSUME, None))
                    index += 3
                else:
                    tokens.append((_DOUBLE_STAR, None))
                    index += 2
            else:
                tokens.append((_STAR, None))
                index += 1
        elif char == "?":
            tokens.append((_ANY_ONE, None))
            index += 1
        elif char == "[":
            end = _find_char_class_end(pattern, index)
            class_expr = (
                None if end == -1 else _build_char_class(pattern[index + 1 : end])
            )
            if class_expr is None:
                # Invalid or unclosed class: literalize the whole bracket span
                # so interior * and ? cannot leak as live wildcards.
                stop = length if end == -1 else end + 1
                tokens.extend((_LITERAL, ch) for ch in pattern[index:stop])
                index = stop
            else:
                tokens.append((_CLASS, re.compile(class_expr)))
                index = end + 1
        else:
            tokens.append((_LITERAL, char))
            index += 1

    return _GlobMatcher(tokens)


class _IgnoreRule:
    def __init__(self, raw_pattern: str):
        pattern = raw_pattern.replace("\\", "/")
        self.dir_only = pattern.endswith("/")
        pattern = pattern.rstrip("/")
        anchored = pattern.startswith("/")
        if anchored:
            pattern = pattern.lstrip("/")

        self.matcher: Optional[_GlobMatcher]
        if not pattern:
            self.matcher = None
            self.match_full_path = False
            return

        self.match_full_path = anchored or ("/" in pattern)
        self.matcher = _compile_glob(pattern)

    def matches(self, rel_posix_path: str, name: str, is_dir: bool) -> bool:
        if self.matcher is None:
            return False
        if self.dir_only and not is_dir:
            return False
        target = rel_posix_path if self.match_full_path else name
        return self.matcher.match(target)


class IgnoreMatcher:
    def __init__(self, patterns: Iterable[str] = ()):
        self._rules: list[_IgnoreRule] = []
        for raw_line in patterns:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            rule = _IgnoreRule(stripped)
            if rule.matcher is not None:
                self._rules.append(rule)

    def __len__(self) -> int:
        return len(self._rules)

    def is_ignored(self, rel_path: Union[Path, str], is_dir: bool = False) -> bool:
        if not self._rules:
            return False
        if isinstance(rel_path, Path):
            posix_path = rel_path.as_posix()
            name = rel_path.name
        else:
            posix_path = rel_path.replace("\\", "/").strip("/")
            name = posix_path.rsplit("/", 1)[-1]
        if not posix_path:
            return False
        return any(rule.matches(posix_path, name, is_dir) for rule in self._rules)

    @classmethod
    def from_file(
        cls, path: Path, warnings: Optional[list[str]] = None
    ) -> "IgnoreMatcher":
        try:
            if not path.is_file():
                return cls()
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as error:
            if warnings is not None:
                warnings.append(f"Could not read {path.name}: {error}")
            return cls()
        return cls(text.splitlines())


def load_ignore_file(
    root: Path, warnings: Optional[list[str]] = None
) -> IgnoreMatcher:
    return IgnoreMatcher.from_file(root / IGNORE_FILE_NAME, warnings)
