"""Private algos: backend/algo/private_algos/registry.json adds entries to the algo registry."""

import json

from app.services import algo_service as svc


def _write(tmp_path, entries):
    (tmp_path / "registry.json").write_text(json.dumps(entries))
    return str(tmp_path)


def test_no_folder_or_registry_adds_nothing(tmp_path):
    assert svc.load_private_algos(str(tmp_path)) == []
    assert svc.load_private_algos(str(tmp_path / "missing")) == []


def test_entries_get_defaults_and_a_script_path_in_the_private_folder(tmp_path):
    found = svc.load_private_algos(
        _write(tmp_path, [{"key": "my_edge", "script": "my_edge_algo.py"}])
    )
    assert len(found) == 1
    a = found[0]
    assert a["script"] == "private_algos/my_edge_algo.py"
    assert a["title"] == "My Edge" and a["stage"] == "idea" and a["sessions"] == ["RTH"]


def test_bad_entries_and_existing_keys_are_skipped(tmp_path):
    entries = [
        {"key": "top_trade_rate", "script": "x.py"},  # a shipped key can't be replaced
        {"key": "no_script"},
        "not a dict",
        {"key": "dup", "script": "a.py"},
        {"key": "dup", "script": "b.py"},
    ]
    assert [a["key"] for a in svc.load_private_algos(_write(tmp_path, entries))] == ["dup"]


def test_an_unreadable_registry_is_ignored(tmp_path):
    (tmp_path / "registry.json").write_text("{not json")
    assert svc.load_private_algos(str(tmp_path)) == []
    (tmp_path / "registry.json").write_text('{"key": "x"}')  # not a list
    assert svc.load_private_algos(str(tmp_path)) == []
