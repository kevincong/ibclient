"""The owner's private algos: ``registry.json`` in ``paths.PRIVATE_ALGOS`` (backend/algo/README.md, "Private
algos"). Everything that knows the algos by key (the registry, versions, expectations, the backtester) reads
them here, so all of them agree on which ones there are.

The file is a list of entries, or ``{"only": true, "algos": [...]}``: then the shipped trading algos are
left out everywhere, and only the recorders and other tools stay beside the private ones.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

from app.core import paths


@dataclass
class Registry:
    entries: list[dict] = field(default_factory=list)
    only: bool = False  # no shipped trading algos beside them
    problems: list[str] = field(default_factory=list)  # scripts/preflight.py fails on one

    def merge(self, shipped: list[dict]) -> list[dict]:
        """A private entry takes the place of the shipped one with its key."""
        keys = {e["key"] for e in self.entries}
        kept = [
            a for a in shipped if a["key"] not in keys and not (self.only and a.get("trades", True))
        ]
        return [*self.entries, *kept] if self.only else [*kept, *self.entries]

    def folders(self, root: Path | None = paths.PRIVATE_ALGOS) -> list[str]:
        """Where the scripts are (a "script" may name a subfolder): what the path needs to import them."""
        return (
            list(dict.fromkeys(str((root / e["script"]).parent) for e in self.entries))
            if root
            else []
        )


def read(folder: Path | None = paths.PRIVATE_ALGOS) -> Registry:
    """The registry's usable entries. A file that can't be read hides the shipped trading algos: started
    under the same key, one would take over a private algo's positions."""
    if folder is None:
        return Registry()
    try:
        data = json.loads((folder / "registry.json").read_text())
    except FileNotFoundError:
        return Registry()
    except (OSError, ValueError) as error:
        return Registry(
            only=True, problems=[f"registry.json is unreadable ({type(error).__name__})"]
        )
    only = isinstance(data, dict) and data.get("only") is True
    listed = data.get("algos") if isinstance(data, dict) else data
    if not isinstance(listed, list):
        return Registry(only=True, problems=["registry.json holds no list of algos"])
    found = Registry(only=only)
    for n, e in enumerate(listed, 1):
        if not isinstance(e, dict) or not e.get("key") or not e.get("script"):
            found.problems.append(f"entry {n} has no key or no script")
        elif e["key"] in {known["key"] for known in found.entries}:
            found.problems.append(f"entry {n}: {e['key']} is there twice")
        else:
            found.entries.append(e)
    return found


REGISTRY = read()
