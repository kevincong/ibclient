#!/usr/bin/env python3
"""Build the GitHub wiki pages from the repo's markdown (the repo stays the source of truth).

    python scripts/sync_wiki.py OUT_DIR [owner/repo]

Writes one wiki page per source file plus _Sidebar.md into OUT_DIR. Links between the synced
files become wiki links; every other relative link or image points at the file on GitHub, so
nothing breaks. The workflow .github/workflows/wiki.yml pushes the result to the wiki.
"""

import posixpath
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# source file -> wiki page name (the wiki URL is /wiki/<name>)
PAGES = {
    "README.md": "Home",
    "docs/setup.md": "Setup",
    "docs/runbook.md": "Runbook",
    "docs/data.md": "Data",
    "docs/api.md": "API",
    "docs/mcp-server.md": "MCP",
    "backend/algo/README.md": "Algos",
    "backend/agents/README.md": "Agents",
    "backend/backtest/README.md": "Backtester",
    "frontend/README.md": "Dashboard",
    "CLAUDE.md": "Architecture",
    "CONTRIBUTING.md": "Contributing",
}

SIDEBAR = [
    "Home",
    "Setup",
    "Runbook",
    "Data",
    "API",
    "MCP",
    "Algos",
    "Agents",
    "Backtester",
    "Dashboard",
    "Architecture",
    "Contributing",
]

# [text](target) and ![alt](target); targets with a scheme, a bare #anchor or a mailto are left alone
LINK = re.compile(r"(!?)\[([^\]]*)\]\(([^)\s]+)\)")
PICTURE = re.compile(r'\b(src|srcset)="([^"\s]+)"')  # of an HTML <img> or <source>
ELSEWHERE = re.compile(r"[a-z][a-z0-9+.-]*:|#", re.I)


def rewrite(text: str, source: str, repo: str) -> str:
    base = posixpath.dirname(source)

    def picture(m: re.Match) -> str:
        name, target = m.groups()
        if ELSEWHERE.match(target):
            return m.group(0)
        path = posixpath.normpath(posixpath.join(base, target))
        return f'{name}="https://github.com/{repo}/raw/main/{path}"'

    def fix(m: re.Match) -> str:
        bang, label, target = m.groups()
        if ELSEWHERE.match(target):
            return m.group(0)
        path, _, anchor = target.partition("#")
        resolved = posixpath.normpath(posixpath.join(base, path)) if path else source
        if resolved in PAGES and not bang:
            return f"[{label}]({PAGES[resolved]}{'#' + anchor if anchor else ''})"
        kind = "raw" if bang else "blob"
        return f"{bang}[{label}](https://github.com/{repo}/{kind}/main/{resolved}{'#' + anchor if anchor else ''})"

    return LINK.sub(fix, PICTURE.sub(picture, text))


def build(out: Path, repo: str, root: Path = ROOT) -> list[str]:
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for source, name in PAGES.items():
        src = root / source
        if not src.exists():
            continue
        note = f"> Synced from [`{source}`](https://github.com/{repo}/blob/main/{source}). Edit it there, not here.\n\n"
        (out / f"{name}.md").write_text(note + rewrite(src.read_text(), source, repo))
        written.append(name)
    side = "\n".join(f"- [[{n}]]" for n in SIDEBAR if n in written)
    (out / "_Sidebar.md").write_text(side + f"\n\n[Repository](https://github.com/{repo})\n")
    return written


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    names = build(Path(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else "kevincong/ibclient")
    print("wrote", ", ".join(names))
