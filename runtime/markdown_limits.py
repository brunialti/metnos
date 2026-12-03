"""Prefix limits for user-facing Markdown, with whole list items and links."""
import re

_ITEM = re.compile(r"^([ \t]*)(?:[-+*]|[0-9]+[.)])[ \t]+")
_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_LINK = re.compile(r"(?<!\\)\[[^\]\n]+\]\(")
_URL = re.compile(r"https?://\S+")


def _blocks(text):
    """Yield spans of paragraphs, fenced blocks, and complete list items."""
    start = end = 0
    item_indent = None
    fence = None
    previous_blank = False
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if fence is None:
            marker = _ITEM.match(body)
            delimiter = _FENCE.match(body)
            indentation = len(body) - len(body.lstrip())
            peer_item = marker and (item_indent is None or indentation <= item_indent)
            paragraph = previous_blank and body.strip() and (
                item_indent is None or indentation <= item_indent)
            if end > start and (peer_item or paragraph or (delimiter and item_indent is None)):
                yield start, end, item_indent is not None
                start = end
                item_indent = None
            if marker and item_indent is None:
                item_indent = indentation
            if delimiter:
                fence = delimiter[1]
        else:
            closer = _FENCE.match(body)
            if closer and closer[1].startswith(fence) and not closer[2].strip():
                fence = None
        previous_blank = not body.strip()
        end += len(line)
    if end > start:
        yield start, end, item_indent is not None


def prefix(text: str, limit: int) -> tuple[str, int]:
    """Return a prefix and the exact count of top-level items left out."""
    text = text.strip()
    if len(text) <= limit:
        return text, 0
    omitted = 0
    kept = ""
    for start, end, item in _blocks(text):
        block = text[start:end].rstrip()
        if start + len(block) <= limit:
            kept = text[:start + len(block)]
        elif start < limit and not item:
            if not (_LINK.search(block) or _URL.search(block) or _FENCE.match(block)):
                head = text[:limit]
                cut = max(head.rfind("\n", start), head.rfind(" ", start))
                kept = (head[:cut] if cut > start else head).rstrip()
        elif item:
            omitted += 1
    return kept, omitted


def omitted_items_notice(count: int) -> str:
    from messages import get as message

    return message("MSG_ANSWER_OMITTED_ITEMS", count=count) if count else ""


def completed_generation(text: str, *, limited: bool) -> tuple[str, str]:
    """Discard an incomplete final item, including one ending inside a URL."""
    from messages import get as message

    text = text.rstrip()
    blocks = list(_blocks(text))
    if not blocks:
        return text, message("MSG_ANSWER_GENERATION_CUT") if limited else ""
    start, end, item = blocks[-1]
    last = text[start:end]
    if not (_FENCE.match(last) and not item):
        for link in _LINK.finditer(last):
            destination = last[link.end():].split("\n", 1)[0]
            if ")" not in destination:
                limited = True
                break
    if not limited:
        return text, ""
    if item:
        return text[:start].rstrip(), message("MSG_ANSWER_GENERATION_OMITTED_ITEMS", count=1)
    if _LINK.search(last) or _URL.search(last) or _FENCE.match(last) or "[" in last:
        text = text[:start].rstrip()
    return text, message("MSG_ANSWER_GENERATION_CUT")
