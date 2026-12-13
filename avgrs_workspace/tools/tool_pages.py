"""Turn-local pagination for AVGRS evidence tools across all transports."""

import json
import secrets
from collections import deque

PAGE_NAME = "read_tool_page"
PAGE_TOOL = {
    "name": PAGE_NAME,
    "description": "Read the next cached evidence page once using next_cursor from this turn. "
                   "Records have JSON paths. Join text fragments at the same path in offset order.",
    "inputSchema": {
        "type": "object", "properties": {"cursor": {"type": "string"}},
        "required": ["cursor"], "additionalProperties": False,
    },
}
OUTPUT_NOTICE = json.dumps({
    "error": "TOOL_OUTPUT_BUDGET_EXHAUSTED", "remaining_chars": 0,
    "message": "Research limit reached. Complete your assignment using the evidence already collected.",
})


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _split_text(text, capacity):
    # Account for JSON escaping before choosing a paragraph or line boundary.
    lo, hi = 0, min(len(text), capacity)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(encode(text[:mid])) - 2 <= capacity:
            lo = mid
        else:
            hi = mid - 1
    if lo < len(text):
        for separator in ("\n\n", "\n", " "):
            at = text.rfind(separator, lo // 2, lo)
            if at >= 0:
                return at + len(separator)
    return lo


class ToolPages:
    """Charge serialized evidence and page metadata. Refusal messages contain no evidence."""

    def __init__(self, per_call, total):
        self.per_call = per_call
        self.total = total
        self.reset()

    def reset(self):
        self.pending = {}
        self.remaining = self.total

    def read(self, args, *, notice=None):
        cursor = args.get("cursor") if isinstance(args, dict) else None
        queue = self.pending.pop(cursor, None) if isinstance(cursor, str) and len(args) == 1 else None
        if not queue:
            return self.render({"error": "Invalid or expired page cursor."}, notice=notice)
        return self._page(queue, notice)

    def render(self, value, *, notice=None):
        if not self.remaining:
            return OUTPUT_NOTICE
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        result = value
        if notice:
            result = dict(value, notice=notice) if isinstance(value, dict) else {"result": value, "notice": notice}
        raw = encode(result)
        if len(raw) <= min(self.remaining, self.per_call):
            self.remaining -= len(raw)
            return raw
        return self._page(deque([([], value, 0)]), notice)

    def _page(self, queue, notice):
        if not self.remaining:
            return OUTPUT_NOTICE
        limit = min(self.remaining, self.per_call)
        token = secrets.token_hex(12)
        page = {"records": [], "next_cursor": token, "remaining_chars": self.remaining}
        if notice:
            page["notice"] = notice
        space = limit - len(encode(page))
        while queue and space > 0:
            path, value, offset = queue[0]
            record = {"path": path, "value": value}
            if offset:
                record["offset"] = offset
            cost = len(encode(record)) + bool(page["records"])
            if cost <= space:
                queue.popleft()
                page["records"].append(record)
                space -= cost
                continue
            if page["records"]:
                break
            # Descend only when the next whole record cannot fit on an empty page.
            queue.popleft()
            if isinstance(value, (dict, list)) and value:
                children = value.items() if isinstance(value, dict) else enumerate(value)
                queue.extendleft(reversed([(path + [key], child, 0) for key, child in children]))
                continue
            if isinstance(value, str):
                record.update(offset=offset, value="")
                count = _split_text(value, max(0, space - len(encode(record))))
                if count:
                    record["value"] = value[:count]
                    page["records"].append(record)
                    if count < len(value):
                        queue.appendleft((path, value[count:], offset + count))
            break

        if not page["records"]:
            self.remaining = 0
            return OUTPUT_NOTICE
        # If there is no room for another page header, close the budget explicitly.
        if not queue:
            page["next_cursor"] = None
        if queue and (notice or self.remaining - len(encode(page)) < 128):
            page["next_cursor"] = None
            page["exhausted"] = True
            if not notice:
                self.remaining = 0
        elif queue:
            self.pending[token] = queue
        if self.remaining:
            # Reserve the digits of the old balance when reporting the new one.
            charge = len(encode(page))
            page["remaining_chars"] = self.remaining - charge
            self.remaining -= len(encode(page))
        else:
            page["remaining_chars"] = 0
        return encode(page)
