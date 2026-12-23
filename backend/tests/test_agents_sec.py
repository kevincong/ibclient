"""News from the SEC (agents/sec.py), against made-up answers in EDGAR's format. No network."""

import asyncio
import json
from datetime import datetime

import httpx
import pytest
from backtest import vclock

from agents import sec
from agents.sec import Edgar
from app.core import clock
from app.core.market_calendar import NY

CONTACT = "Somebody somebody@example.com"
SYMBOLS = {
    "fields": ["cik", "name", "ticker", "exchange"],
    "data": [
        [1, "Alpha & Sons Inc.", "ALF", "NYSE"],
        [1, "Alpha & Sons Inc.", "ALF-PA", "NYSE"],
        [2, "Beta Corp", "BET-B", "Nasdaq"],
        [3, "Gamma Ltd", "GMMA", "OTC"],
    ],
}


def at(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=NY)


def entry(cik, number, accepted, *items, form="8-K", name="Alpha &amp; Sons Inc.", role="Filer"):
    listed = " &lt;br&gt;".join(f"Item {i}: Some Heading" for i in items)
    return (
        f"<entry><title>{form} - {name} ({cik:010}) ({role})</title>"
        f'<link rel="alternate" href="https://www.sec.gov/Archives/edgar/data/{cik}/x-index.htm"/>'
        f'<summary type="html"> &lt;b&gt;Filed:&lt;/b&gt; 2026-12-22 {listed}</summary>'
        f"<updated>{accepted}</updated>"
        f"<id>urn:tag:sec.gov,2008:accession-number=0000000001-26-{number:06}</id></entry>"
    )


def feed(*entries):
    head = '<?xml version="1.0" encoding="ISO-8859-1" ?><feed xmlns="http://www.w3.org/2005/Atom">'
    return f"{head}<title>Latest Filings</title><updated>2026-12-22T23:00:00-05:00</updated>{''.join(entries)}</feed>"


class Sec:
    """``pages`` of the feed and ``files`` by path; keeps every request."""

    def __init__(self, *pages, files=None):
        self.pages, self.files = pages, files or {}
        self.requests, self.times = [], []

    def __call__(self, request):
        self.requests.append(request)
        self.times.append(clock.monotonic())
        path = request.url.path
        if path == "/cgi-bin/browse-edgar":
            page = int(request.url.params["start"]) // 100
            body = self.pages[page] if page < len(self.pages) else feed()
            return httpx.Response(200, content=body.encode("latin-1"))
        if path == sec.SYMBOLS:
            return httpx.Response(200, json=SYMBOLS)
        answer = self.files.get(path, 404)
        if isinstance(answer, bytes):
            return httpx.Response(200, content=answer)
        return answer if isinstance(answer, httpx.Response) else httpx.Response(answer)

    def run(self, body):
        async def main():
            edgar = Edgar(CONTACT, httpx.MockTransport(self))
            try:
                return await body(edgar)
            finally:
                await edgar.aclose()

        return vclock.run(main(), at("2026-12-22 18:00").timestamp())


SINCE = at("2026-12-22 15:45")


def test_the_feed_becomes_news_of_listed_companies():
    page = feed(
        entry(2, 9, "2026-12-22T17:30:00-05:00", "2.02", "9.01", name="Beta Corp"),
        entry(1, 8, "2026-12-22T17:00:00-05:00", "5.02", "7.01", "9.01"),
        entry(1, 7, "2026-12-22T16:50:00-05:00", "5.07"),  # a vote
        entry(1, 6, "2026-12-22T16:40:00-05:00", "9.01"),  # exhibits only
        entry(1, 5, "2026-12-22T16:30:00-05:00", "2.02", form="8-K/A"),  # a correction
        entry(3, 4, "2026-12-22T16:20:00-05:00", "2.02", name="Gamma Ltd"),  # not on an exchange
        entry(4, 3, "2026-12-22T16:10:00-05:00", "2.02", name="No Symbol LLC"),
        entry(1, 2, "2026-12-22T15:45:00-05:00", "2.02"),  # not after ``since``
    )
    got = Sec(page).run(lambda e: e.filings(SINCE))
    assert [(f.event.symbol, f.event.title) for f in got] == [
        ("ALF", "Alpha & Sons Inc.: a change of directors or officers, information for investors"),
        ("BET B", "Beta Corp: financial results"),  # as IB writes it
    ]
    first = got[0]
    assert first.event.id == "0000000001-26-000008" and first.event.text == ""
    assert first.event.time == at("2026-12-22 17:00") and first.event.source == "SEC 8-K"
    assert first.path == "/Archives/edgar/data/1/000000000126000008/0000000001-26-000008.txt"


def test_it_reads_as_many_pages_as_it_needs():
    late = feed(entry(1, 3, "2026-12-22T17:00:00-05:00", "2.02"))
    earlier = feed(
        entry(1, 2, "2026-12-22T16:00:00-05:00", "2.02"),
        entry(1, 1, "2026-12-22T15:00:00-05:00", "2.02"),
    )
    server = Sec(late, earlier, feed(entry(1, 0, "2026-12-22T14:00:00-05:00", "2.02")))
    assert len(server.run(lambda e: e.filings(SINCE))) == 2
    assert [r.url.params.get("start") for r in server.requests] == [None, "0", "100"]


COVER = """<p>UNITED STATES SECURITIES AND EXCHANGE COMMISSION</p><p>FORM 8-K</p>
<p>If an emerging growth company, indicate by check mark if the registrant has elected not to use the
extended transition period for complying with any new or revised financial accounting standards
provided pursuant to Section 13(a) of the Exchange Act. &#9744;</p>"""
FILING = f"""<SEC-DOCUMENT>x.txt
<SEC-HEADER>ITEM INFORMATION: Results</SEC-HEADER>
<DOCUMENT>
<TYPE>8-K
<SEQUENCE>1
<TEXT><html><head><title>doc</title></head><body><ix:header>us-gaap 0001</ix:header>{COVER}
<p><b>Item&nbsp;2.02</b> Results of Operations</p><p>On December&#160;22, Alpha
reported results.</p><p>SIGNATURES</p><p>Pursuant to the requirements of the Act, the registrant has duly
caused this report to be signed.</p><p>By: A. Person</p></body></html></TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>EX-10.1
<TEXT><p>A long contract.</p></TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>EX-99.1
<TEXT><style>p {{color: red}}</style><p>Alpha lifts its outlook &amp; dividend</p>
<table><tr><td>Sales</td><td>$ 2.1</td><td>$ 1.8</td></tr><tr><td>Profit</td><td>0.3</td></tr></table></TEXT>
</DOCUMENT>
<DOCUMENT>
<TYPE>GRAPHIC
<TEXT>begin 644 logo.jpg
M_]C_X</TEXT>
</DOCUMENT>"""


def read(content):
    page = feed(entry(1, 1, "2026-12-22T17:00:00-05:00", "2.02"))
    path = "/Archives/edgar/data/1/000000000126000001/0000000001-26-000001.txt"
    server = Sec(page, files={path: content})

    async def body(edgar):
        (filing,) = await edgar.filings(SINCE)
        return await edgar.read(filing)

    return server.run(body), server


def test_a_filing_becomes_its_text_and_press_release():
    """Without the cover page, signatures, contracts, pictures, styles and hidden data."""
    event, _ = read(FILING.encode())
    assert event.text.split("\n") == [
        "Item 2.02 Results of Operations",
        "On December 22, Alpha reported results.",
        "",
        "Alpha lifts its outlook & dividend",
        "Sales $ 2.1 $ 1.8",
        "Profit 0.3",
    ]
    assert event.symbol == "ALF" and event.time == at("2026-12-22 17:00")


def test_an_introduction_before_the_first_item_is_kept():
    """The news of a merger is often told there."""
    note = "<p>Introductory Note</p><p>Alpha bought Beta for $1 billion.</p><p><b>Item&nbsp;2.02"
    event, _ = read(FILING.replace("<p><b>Item&nbsp;2.02", note).encode())
    assert event.text.startswith("Introductory Note\nAlpha bought Beta for $1 billion.\nItem 2.02")


def test_headings_and_signatures_come_in_other_words_too():
    """As in two real filings of 2026-12-22."""
    filing = FILING.replace("Item&nbsp;2.02</b>", "2.02</b>").replace(
        "caused this report", "caused this Current Report on Form 8-K"
    )
    text = read(filing.encode())[0].text
    assert text.startswith("2.02 Results of Operations") and "duly" not in text


def test_a_filing_without_a_heading_starts_after_its_cover_page():
    """Some write "I tem 2.02" or no item at all: XEL and SCCO in the summer of 2026."""
    text = read(FILING.replace("Item&nbsp;2.02</b>", "I tem 2.02</b>").encode())[0].text
    assert "I tem 2.02 Results of Operations" in text[:40] and "emerging growth" not in text


def test_pdf_copies_are_left_out():
    """McDonald's and GE Vernova attach them, as second documents of the same types."""
    pdf = "<DOCUMENT>\n<TYPE>{}\n<TEXT>\n<PDF>\nbegin 644 copy.pdf\nM)5!$1BTQ\n</PDF>\n</TEXT>\n</DOCUMENT>"
    both = FILING + pdf.format("8-K") + pdf.format("EX-99.1")
    assert read(both.encode())[0].text == read(FILING.encode())[0].text


def test_a_filing_in_plain_text_keeps_its_lines():
    filing = "<DOCUMENT>\n<TYPE>8-K\n<TEXT>\nItem 8.01 Other Events\nAlpha closed a plant.\n</TEXT>"
    assert read(filing.encode())[0].text == "Item 8.01 Other Events\nAlpha closed a plant."


def test_text_that_is_not_utf8_is_read_too():
    event, _ = read(
        FILING.replace("dividend", "dividend \u2014 \u201cagain\u201d").encode("cp1252")
    )
    assert "dividend \u2014 \u201cagain\u201d" in event.text


def test_a_long_filing_leaves_room_for_its_press_release():
    event, _ = read(FILING.replace("reported results.", "word " * 20_000).encode())
    assert len(event.text) < sec.BODY + 200 and "[...]" in event.text
    assert "Alpha lifts its outlook" in event.text


class Endless(httpx.AsyncByteStream):
    """A filing, then pictures for ever."""

    def __init__(self):
        self.parts = 0

    async def __aiter__(self):
        yield FILING.encode()
        while self.parts < 1000:
            self.parts += 1
            yield b"x" * 1000


def test_a_huge_filing_is_not_read_to_its_end(monkeypatch):
    monkeypatch.setattr(sec, "MAX_BYTES", 5_000)
    pictures = Endless()
    event, _ = read(httpx.Response(200, stream=pictures))
    assert "Alpha lifts its outlook" in event.text and pictures.parts < 10


def test_the_contact_line_goes_to_the_sec_and_nowhere_else():
    """Not even when the SEC's answer points elsewhere."""
    page = feed(entry(1, 1, "2026-12-22T17:00:00-05:00", "2.02"))
    path = "/Archives/edgar/data/1/000000000126000001/0000000001-26-000001.txt"
    elsewhere = httpx.Response(302, headers={"Location": "https://example.com/filing.txt"})
    server = Sec(page, files={path: elsewhere})

    async def body(edgar):
        (filing,) = await edgar.filings(SINCE)
        with pytest.raises(httpx.HTTPStatusError):
            await edgar.read(filing)

    server.run(body)
    assert server.requests[-1].url.path == path
    assert {r.headers["User-Agent"] for r in server.requests} == {CONTACT}
    assert {(r.url.scheme, r.url.host) for r in server.requests} == {("https", "www.sec.gov")}


def test_it_asks_politely():
    """Fewer than ten requests a second, however many filings there are, and the list of symbols once
    a day."""
    numbers = range(1, 30)
    page = feed(*(entry(1, n, "2026-12-22T17:00:00-05:00", "2.02") for n in numbers))
    paths = {
        f"/Archives/edgar/data/1/0000000001260000{n:02}/0000000001-26-0000{n:02}.txt": b"x"
        for n in numbers
    }
    server = Sec(page, files=paths)

    async def body(edgar):
        for filing in await edgar.filings(SINCE):
            await edgar.read(filing)
        await edgar.filings(SINCE)

    server.run(body)
    gaps = [b - a for a, b in zip(server.times, server.times[1:], strict=False)]
    assert len(gaps) > 30 and min(gaps) >= sec.PAUSE_S - 1e-6
    assert [r.url.path for r in server.requests].count(sec.SYMBOLS) == 1


def test_a_refusal_is_raised():
    """403 is how the SEC blocks a program that asks too much: the caller waits."""

    def blocked(request):
        return httpx.Response(403)

    async def main():
        edgar = Edgar(CONTACT, httpx.MockTransport(blocked))
        with pytest.raises(httpx.HTTPStatusError):
            await edgar.filings(SINCE)

    asyncio.run(main())


def test_the_items_are_real_ones():
    """Form 8-K's sections that can move a stock; the made-up feed above uses them too."""
    assert set(json.loads(json.dumps(list(sec.ITEMS)))) <= {
        f"{section}.{item:02}"
        for section, count in ((1, 5), (2, 6), (3, 3), (4, 2), (5, 8), (7, 1), (8, 1))
        for item in range(1, count + 1)
    }
