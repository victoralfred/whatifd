"""Export every locked registry version for a marker-independent vulnerability audit."""

from __future__ import annotations

import argparse
import tomllib
from collections import defaultdict
from pathlib import Path


def registry_requirement_batches(lock: Path) -> list[list[str]]:
    with lock.open("rb") as stream:
        packages = tomllib.load(stream)["package"]

    versions_by_name: dict[str, set[str]] = defaultdict(set)
    for package in packages:
        source = package["source"]
        if "registry" in source:
            versions_by_name[package["name"]].add(package["version"])
        elif "editable" not in source and "virtual" not in source:
            raise ValueError(f"Unsupported lockfile source for {package['name']!r}.")

    if not versions_by_name:
        raise ValueError("No registry distributions found in the lockfile.")
    # pip-audit rejects multiple versions of one package in a single input.
    # Split these into batches without dropping versions from other environments.
    batches: list[list[str]] = []
    for name, versions in sorted(versions_by_name.items()):
        for index, version in enumerate(sorted(versions)):
            if index == len(batches):
                batches.append([])
            batches[index].append(f"{name}=={version}")
    return batches


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lock", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    batches = registry_requirement_batches(args.lock)
    args.output_dir.mkdir()
    for index, batch in enumerate(batches, start=1):
        (args.output_dir / f"requirements-{index}.txt").write_text(
            "\n".join(batch) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    main()
