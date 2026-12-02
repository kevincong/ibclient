"""Libraries whose next major version changes the types the platform computes with stay capped.

2026-12-02: ib_async 3.0.0 came out and CI installed it (requirements said only ``>=2.1.0``):
it makes positions, prices and sizes ``Decimal``, and ``Decimal`` doesn't mix with the
platform's float maths (``Decimal * float`` raises TypeError). The live backend still ran 2.1.0,
so every fresh install (CI, Docker, a second machine) would have run an untested IB library."""

import os
import re

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def requirement(name: str) -> str:
    with open(os.path.join(ROOT, "requirements.txt")) as f:
        for line in f:
            spec = line.split("#", 1)[0].strip()
            if re.match(rf"{re.escape(name)}\b", spec, re.I):
                return spec
    raise AssertionError(f"{name} not in requirements.txt")


def test_majors_that_change_our_types_are_capped():
    assert re.search(r"<\s*3\b", requirement("ib_async")), (
        "ib_async 3 is Decimal-native: migrate on purpose"
    )
    assert re.search(r"<\s*3\b", requirement("mcp"))
