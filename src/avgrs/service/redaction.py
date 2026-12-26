"""Shared payload blinding for discovery and leased work."""


def redact_payload(payload: dict, pointers: tuple[str, ...]) -> object:
    """Apply all RFC 6901 paths against the original array indices."""
    paths = [
        tuple(
            part.replace("~1", "/").replace("~0", "~")
            for part in pointer.split("/")[1:]
        )
        for pointer in pointers
    ]

    def visit(value: object, paths: list[tuple[str, ...]] | None) -> object:
        if not paths:
            return value
        children = {}
        for path in paths:
            if not path:
                return {}
            children.setdefault(path[0], []).append(path[1:])
        if isinstance(value, dict):
            return {
                k: visit(v, children.get(k))
                for k, v in value.items()
                if () not in children.get(k, ())
            }
        if isinstance(value, list):
            return [
                visit(v, children.get(str(i)))
                for i, v in enumerate(value)
                if () not in children.get(str(i), ())
            ]
        return value

    return visit(payload, paths)
