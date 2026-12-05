"""constraints.txt pins every package requirements*.txt names, at a version they accept.

requirements*.txt are floors; CI, the Docker image and local venvs install with
``-c constraints.txt`` so they all run the versions that were tested. 2026-12-05: with floors only,
CI installed fastapi 0.165.2 while the local venv ran 0.165.0, and a test reaching into FastAPI's
internals failed main for three merges."""

import os
import re

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
REQUIREMENT_FILES = ("requirements.txt", "requirements-dev.txt", "requirements-research.txt")


def _lines(name: str) -> list[str]:
    with open(os.path.join(ROOT, name)) as f:
        return [ln.split("#", 1)[0].strip() for ln in f]


def pins() -> dict[str, Version]:
    out = {}
    for line in _lines("constraints.txt"):
        if not line:
            continue
        m = re.fullmatch(r"([A-Za-z0-9._-]+)==([^\s;]+)", line)
        assert m, f"constraints.txt holds exact pins only: {line!r}"
        out[canonicalize_name(m[1])] = Version(m[2])
    return out


def requirements() -> list[Requirement]:
    return [
        Requirement(line)
        for name in REQUIREMENT_FILES
        for line in _lines(name)
        if line and not line.startswith("-")
    ]


def test_every_requirement_is_pinned_at_a_version_it_accepts():
    pinned = pins()
    missing = [r.name for r in requirements() if canonicalize_name(r.name) not in pinned]
    assert not missing, f"not in constraints.txt: {missing}"
    outside = [
        f"{r.name}{r.specifier} vs {pinned[canonicalize_name(r.name)]}"
        for r in requirements()
        if not r.specifier.contains(pinned[canonicalize_name(r.name)], prereleases=True)
    ]
    assert not outside, f"constraints.txt pins outside the requirement: {outside}"


def test_ci_and_the_image_install_with_the_constraints():
    with open(os.path.join(ROOT, ".github", "workflows", "ci.yml")) as f:
        ci = f.read()
    with open(os.path.join(ROOT, "Dockerfile")) as f:
        docker = f.read()
    assert re.search(r"pip install -r requirements-dev\.txt -c constraints\.txt", ci)
    assert "COPY requirements.txt constraints.txt ." in docker
    assert re.search(r"pip install -r requirements\.txt -c constraints\.txt", docker)
