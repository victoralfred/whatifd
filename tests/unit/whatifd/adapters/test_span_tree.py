"""Pin the parent-link checks shared by the Phoenix and Langfuse adapters."""

import pytest

from whatifd.adapters.span_tree import spans_reach_root


@pytest.mark.parametrize(
    "parents",
    [
        {"root": None},
        {"root": "external-parent", "child": "root"},
        {"leaf": "branch", "sibling": "branch", "branch": "root", "root": None},
    ],
)
def test_accepts_span_trees_connected_to_the_root(parents: dict[str, str | None]) -> None:
    assert spans_reach_root(parents, "root")


@pytest.mark.parametrize(
    "parents",
    [
        {"root": "root"},
        {"root": "child", "child": "root"},
        {"root": None, "orphan": None},
        {"root": None, "leaf": "branch", "branch": "missing"},
        {"root": None, "a": "b", "b": "a"},
        {"root": None, "child": "child"},
    ],
)
def test_rejects_disconnected_spans_and_cycles(parents: dict[str, str | None]) -> None:
    assert not spans_reach_root(parents, "root")
