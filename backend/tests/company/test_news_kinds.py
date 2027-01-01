"""What kind of news a headline is (core/company/news_kinds.py)."""

import pytest

from app.core.company import news_feed
from app.core.company.news_kinds import classify
from tests.company.test_news_feed import NOW


@pytest.mark.parametrize(
    "source,title,expected",
    [
        ("DJ-N", "Press Release: Acme Reports Third Quarter 2026 Results", ("earnings", "high")),
        ("DJ-N", "Acme raises full-year guidance", ("guidance", "high")),
        ("DJ-N", "Acme CFO to step down", ("management change", "medium")),
        ("DJ-N", "Acme prices public offering of common stock", ("share sale", "medium")),
        ("DJ-N", "Acme to acquire Beta for $2 billion", ("takeover or merger", "low")),
        ("BRFUPDN", "Acme upgraded to Buy", ("analyst rating or price target", "low")),
        (
            "DJ-N",
            "Acme Price Target Maintained With a $152.00/Share",
            ("analyst rating or price target", "low"),
        ),
        ("DJ-N", "Acme to be acquired for $45 a share in cash", ("takeover target", "high")),
        ("SEC 8-K", "ACME CORP: bankruptcy", ("bankruptcy or delisting", "high")),
        (
            "DJ-N",
            "Acme Announces Third Quarter 2026 Results and Conference Call",
            ("earnings", "high"),
        ),
        ("DJ-N", "Acme Q3 Earnings Per Share Up 20%", ("earnings", "high")),
        (
            "DJ-N",
            "Acme Share Repurchase of Up to $5 Billion",
            ("buyback, dividend or split", "low"),
        ),
        ("DJ-N", "Acme Reports Results of Annual Meeting", (None, "unknown")),
        ("SEC 8-K", "ACME CORP: financial results", ("earnings", "high")),
        ("SEC 8-K", "ACME CORP: information for investors", (None, "unknown")),
        ("DJ-N", "Acme to report third quarter results on Tuesday", (None, "unknown")),
        ("DJ-N", "Acme shares jump after results", (None, "unknown")),
        ("DJ-N", "Acme opens a new office", (None, "unknown")),
        ("DJ-N", "Acme warns of weaker fourth-quarter sales", ("guidance", "high")),
        ("DJ-N", "Federal regulator warns Acme's robotaxis are a danger", (None, "unknown")),
    ],
)
def test_the_kind_and_how_much_it_usually_matters(source, title, expected):
    assert classify(source, title) == expected


def test_feed_items_are_tagged_as_they_arrive():
    item = news_feed.feed.add("ACME", "DJ-N", "1", "Acme cuts its outlook", NOW)
    assert (item["kind"], item["importance"]) == ("guidance", "high")
