"""Lossless reply segmentation for the native WeChat transport."""

from collections import deque
import re
import unicodedata


_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_MESSAGE_COST = 8


def _units(text: str) -> int:
    if len(text) == 1 and ord(text) < 0xD800:
        return 1
    return len(text.encode("utf-16-le")) // 2


def _boundaries(text: str):
    """Keep CRLF, combining marks and common multi-codepoint emoji together."""
    yield 0
    i = 0
    while i < len(text):
        first = text[i]
        i += 1
        if first in "\r\n":
            if first == "\r" and text.startswith("\n", i):
                i += 1
            yield i
            continue
        if (0x1F1E6 <= ord(first) <= 0x1F1FF and i < len(text)
                and 0x1F1E6 <= ord(text[i]) <= 0x1F1FF):
            i += 1
        while i < len(text):
            c = text[i]
            if (unicodedata.category(c).startswith("M")
                    or 0x1F3FB <= ord(c) <= 0x1F3FF
                    or 0xE0020 <= ord(c) <= 0xE007F):
                i += 1
            elif c == "\u200d":
                i += 1
                if i < len(text) and text[i] not in "\r\n":
                    i += 1
            else:
                break
        yield i


def _break_costs(text: str, limit: int) -> bytearray:
    """Cost of a break after each character, in addition to the message cost."""
    costs = bytearray(2 if c in "。！？.!?；;" else 4 if c.isspace() else 7
                      for c in text)
    opener = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        end = offset + len(line)
        match = _FENCE.fullmatch(line.rstrip("\r\n"))
        if not opener:
            costs[end - 1] = 1 if line.strip() else 0
            if match and not (match[1][0] == "`" and "`" in match[2]):
                opener = match[1]
                start = offset
                if start:
                    costs[start - 1] = 0
        if opener:
            closed = (offset > start and match and match[1].startswith(opener)
                      and not match[2].strip())
            # Prefer whole lines. WeChat displays plain text, so never insert
            # artificial closing or reopening fences into the user's reply.
            costs[offset:end] = b"\x0c" * len(line)
            costs[end - 1] = 1
            if closed or end == len(text):
                # If a block fits exactly, let the trailing newline travel
                # with the next paragraph rather than split the closing fence.
                edge = end - (len(line) - len(line.rstrip("\r\n")))
                if _units(text[start:edge]) <= limit:
                    costs[start:edge] = b"\x40" * (edge - start)
                    costs[edge - 1] = 1
                costs[end - 1] = 0
                opener = ""
        offset = end
    costs[-1] = 0
    return costs


def split_text(text: str, limit: int = 1800) -> list[str]:
    """Split at natural boundaries using a UTF-16 budget per message.

    The phone also caps messages at 8000 Unicode code points and rejects
    whitespace-only sends. Blank replies yield no messages. Raise ValueError
    before dispatch if a nonblank reply cannot be partitioned without loss.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError("invalid message size")
    limit = min(limit, 8000)
    if not text.strip():
        return []
    if _units(text) <= limit:
        return [text]

    costs = _break_costs(text, limit)
    pos = list(_boundaries(text))
    n = len(pos) - 1
    width = [0] * (n + 1)
    best = [None] * (n + 1)
    best[n] = 0
    following = [0] * (n + 1)

    # Compute cheapest suffixes from right to left. The deque keeps feasible
    # next boundaries ordered by cost, preferring a longer first part on ties.
    # Activate potential ends only once a nonblank cluster precedes them.
    candidates = deque()
    pending = n
    for i in range(n - 1, -1, -1):
        cluster = text[pos[i]:pos[i + 1]]
        width[i] = width[i + 1] + _units(cluster)
        if cluster.strip():
            for j in range(pending, i, -1):
                if best[j] is None:
                    continue
                score = best[j] + costs[pos[j] - 1]
                while candidates and candidates[-1][0] > score:
                    candidates.pop()
                candidates.append((score, j))
            pending = i
        while candidates and width[i] - width[candidates[0][1]] > limit:
            candidates.popleft()
        if candidates:
            score, following[i] = candidates[0]
            best[i] = score + _MESSAGE_COST

    if best[0] is None:
        raise ValueError("reply cannot fit without splitting a cluster or sending blank text")
    parts = []
    i = 0
    while i < n:
        parts.append(text[pos[i]:pos[following[i]]])
        i = following[i]
    return parts
