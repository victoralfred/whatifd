"""Validate provider parent links after selecting a trace root."""

from collections.abc import Mapping


def spans_reach_root(parents: Mapping[str, str | None], root_id: str) -> bool:
    """Check that every span reaches the root without an orphan or a cycle."""
    if parents[root_id] in parents:
        return False
    connected = {root_id}
    for span_id in parents:
        chain: set[str] = set()
        current: str | None = span_id
        while current not in connected:
            if current is None or current not in parents or current in chain:
                return False
            chain.add(current)
            current = parents[current]
        connected.update(chain)
    return True
