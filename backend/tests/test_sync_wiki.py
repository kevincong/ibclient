"""scripts/sync_wiki.py: links between synced files become wiki links, the rest point at GitHub."""

import importlib.util
import re
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "sync_wiki.py"
spec = importlib.util.spec_from_file_location("sync_wiki", SCRIPT)
sw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sw)

REPO = "o/r"


def test_links_between_synced_files_become_wiki_links():
    out = sw.rewrite(
        "[setup](docs/setup.md) [a](backend/algo/README.md#private-algos)", "README.md", REPO
    )
    assert "[setup](Setup)" in out
    assert "[a](Algos#private-algos)" in out


def test_relative_links_resolve_from_the_source_folder():
    out = sw.rewrite(
        "[home](../README.md) [s](setup.md#3-x) [b](../backend/backtest/README.md)",
        "docs/runbook.md",
        REPO,
    )
    assert "[home](Home)" in out and "[s](Setup#3-x)" in out and "[b](Backtester)" in out


def test_other_files_and_images_point_at_github():
    out = sw.rewrite("[lic](LICENSE) ![shot](docs/img/a.png)", "README.md", REPO)
    assert "[lic](https://github.com/o/r/blob/main/LICENSE)" in out
    assert "![shot](https://github.com/o/r/raw/main/docs/img/a.png)" in out


def test_html_pictures_point_at_github():
    """A picture for dark and one for light, and one that links to itself."""
    raw, blob = (
        "https://github.com/o/r/raw/main/docs/a.png",
        "https://github.com/o/r/blob/main/docs/a.png",
    )
    out = sw.rewrite(
        '<source srcset="docs/a.png"> <img src="docs/a.png"> [<img src="docs/a.png">](docs/a.png) '
        '<img src="https://x.io/b.png">',
        "README.md",
        REPO,
    )
    assert out == (
        f'<source srcset="{raw}"> <img src="{raw}"> [<img src="{raw}">]({blob}) <img src="https://x.io/b.png">'
    )


def test_the_readme_shows_pictures_that_exist():
    root = SCRIPT.parents[1]
    shown = set(sw.PICTURE.findall((root / "README.md").read_text()))
    assert len(shown) >= 8
    assert [path for _, path in shown if not (root / path).is_file()] == []


def test_the_readme_says_in_words_what_this_is():
    """Search engines read text: on 2026-12-24 a banner had replaced the title and the only sentence naming the broker."""
    text = (SCRIPT.parents[1] / "README.md").read_text()
    (title,) = re.findall(r"^# (.+)$", text, re.M)
    assert "Interactive Brokers" in title and "Python" in title
    first = text.split(f"# {title}\n", 1)[1].strip().split("\n\n", 1)[0]
    for word in ("Interactive Brokers", "IBKR", "trading platform", "backtester", "MCP server"):
        assert word in first, word


def slugs(page: Path) -> set[str]:
    """The #anchors GitHub gives a page's headings."""
    text = re.sub(r"^ *```.*?^ *```", "", page.read_text(), flags=re.M | re.S)
    heads = [
        re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", h) for h in re.findall(r"^#+ (.+)$", text, re.M)
    ]
    found: list[str] = []
    for head in heads:
        slug = re.sub(r"[^\w\- ]", "", head.strip().lower()).replace(" ", "-")
        found.append(f"{slug}-{found.count(slug)}" if slug in found else slug)
    return set(found)


@pytest.mark.parametrize("source", [*sw.PAGES, "scripts/README.md", "SECURITY.md"])
def test_every_link_between_the_pages_leads_somewhere(source):
    root = SCRIPT.parents[1]
    text = re.sub(r"^ *```.*?^ *```", "", (root / source).read_text(), flags=re.M | re.S)
    text = re.sub(r"`[^`\n]*`(?!\])", "", text)  # code is not a link; `code` as a link's label is
    dead = []
    for _, _, target in sw.LINK.findall(text):
        path, _, anchor = target.partition("#")
        if re.match(r"[a-z][a-z0-9+.-]*:", target, re.I):
            continue
        page = (root / source).parent / path if path else root / source
        if not page.exists() or (anchor and page.suffix == ".md" and anchor not in slugs(page)):
            dead.append(target)
    assert dead == []


def test_external_and_anchor_links_are_untouched():
    text = "[x](https://example.com/a.md) [y](#top) [m](mailto:a@b.c)"
    assert sw.rewrite(text, "README.md", REPO) == text


def test_build_writes_every_page_and_a_sidebar(tmp_path):
    written = sw.build(tmp_path, REPO)
    assert "Home" in written and "Setup" in written
    assert (tmp_path / "_Sidebar.md").read_text().startswith("- [[Home]]")
    home = (tmp_path / "Home.md").read_text()
    assert home.startswith("> Synced from")
    assert "](docs/setup.md)" not in home
