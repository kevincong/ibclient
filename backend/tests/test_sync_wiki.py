"""scripts/sync_wiki.py: links between synced files become wiki links, the rest point at GitHub."""

import importlib.util
from pathlib import Path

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
