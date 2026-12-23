"""Company news from the SEC: 8-K filings.

A US company files an 8-K within four business days of an important event, usually with its press release
attached. EDGAR lists each one within a minute or so. There is nobody in between who picks the news, and
no license to its text.

The SEC asks automated programs to say who they are, with a way to reach them, and to stay under ten
requests a second. ``contact`` goes to www.sec.gov only: every address starts with ``SITE`` and redirects
aren't followed.
"""

import asyncio
import html
import json
import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from xml.etree import ElementTree

import httpx

from agents.events import Event
from app.core import clock
from app.core.market_calendar import NY, now_ny

SITE = "https://www.sec.gov"
FEED = (
    "/cgi-bin/browse-edgar?action=getcurrent&type=8-K&owner=include&output=atom&count=100&start={}"
)
SYMBOLS = "/files/company_tickers_exchange.json"
PAUSE_S = 0.25
PAGES = 12  # of 100 filings: more than the busiest evening
MAX_BYTES = 6_000_000  # of a filing; its texts come first, pictures and data after them
BODY = 20_000  # characters of the filing itself when a press release follows
EXCHANGES = {"NYSE", "Nasdaq", "CBOE", "TXSE"}

# What can move a stock for days. Left out: votes, bylaws, new debt, share sales, exhibits alone.
ITEMS = {
    "1.01": "a material agreement",
    "1.02": "the end of a material agreement",
    "1.03": "bankruptcy",
    "1.05": "a cybersecurity incident",
    "2.01": "an acquisition or sale completed",
    "2.02": "financial results",
    "2.04": "a debt that falls due early",
    "2.05": "costs of closing or shrinking a business",
    "2.06": "an impairment",
    "3.01": "a delisting notice or a move to another exchange",
    "4.01": "a change of auditor",
    "4.02": "earlier results that can't be relied on",
    "5.01": "a change of control",
    "5.02": "a change of directors or officers",
    "7.01": "information for investors",
    "8.01": "other events",
}


@dataclass(frozen=True)
class Filing:
    event: Event  # its text still empty
    path: str


class Edgar:
    def __init__(self, contact: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.http = httpx.AsyncClient(
            base_url=SITE, headers={"User-Agent": contact}, timeout=30, transport=transport
        )
        self._asked = float("-inf")
        self._symbols: dict[int, str] = {}
        self._symbols_of: date | None = None

    async def aclose(self) -> None:
        await self.http.aclose()

    async def filings(self, since: datetime) -> list[Filing]:
        """8-Ks of listed companies accepted after ``since``, oldest first, without their text."""
        await self._load_symbols()
        found: dict[str, Filing] = {}
        for page in range(PAGES):
            entries = _entries(await self._get(FEED.format(page * 100)))
            for form, cik, company, accession, accepted, items in entries:
                told = [ITEMS[i] for i in items if i in ITEMS]
                if form != "8-K" or accepted <= since or not told or cik not in self._symbols:
                    continue
                title = f"{company}: {', '.join(told)}"
                event = Event(accession, self._symbols[cik], accepted, "SEC 8-K", title, "")
                path = f"/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}.txt"
                found[accession] = Filing(event, path)
            if not entries or entries[-1][4] <= since:
                break
        return sorted(found.values(), key=lambda f: f.event.time)

    async def read(self, filing: Filing) -> Event:
        return replace(filing.event, text=_texts(await self._get(filing.path)))

    async def _load_symbols(self) -> None:
        """The company's first symbol on an exchange. The SEC lists the common stock first."""
        if self._symbols_of == now_ny().date():
            return
        symbols: dict[int, str] = {}
        for cik, _name, symbol, exchange in json.loads(await self._get(SYMBOLS))["data"]:
            if exchange in EXCHANGES:
                symbols.setdefault(cik, symbol.replace("-", " "))  # BRK-B is IB's "BRK B"
        self._symbols, self._symbols_of = symbols, now_ny().date()

    async def _get(self, path: str) -> bytes:
        await asyncio.sleep(max(0.0, PAUSE_S - (clock.monotonic() - self._asked)))
        self._asked = clock.monotonic()
        got = b""
        async with self.http.stream("GET", path) as reply:
            reply.raise_for_status()
            async for part in reply.aiter_bytes():
                got += part
                if len(got) > MAX_BYTES:
                    break
        return got


def _entries(feed: bytes) -> list[tuple[str, int, str, str, datetime, list[str]]]:
    """(form, company number, company, accession number, accepted, items) of each filing."""
    atom, found = "{http://www.w3.org/2005/Atom}", []
    for entry in ElementTree.fromstring(feed).iter(f"{atom}entry"):
        title = entry.findtext(f"{atom}title", "")
        named = re.fullmatch(r"(\S+) - (.*) \((\d{10})\) \(\w[\w ]*\)", title.strip())
        accession = entry.findtext(f"{atom}id", "").rpartition("=")[2]
        accepted = entry.findtext(f"{atom}updated", "")
        if named is None or not accession or not accepted:
            continue
        items = re.findall(r"Item (\d\.\d\d)", entry.findtext(f"{atom}summary", ""))
        when = datetime.fromisoformat(accepted).astimezone(NY)
        found.append((named[1], int(named[3]), named[2].strip(), accession, when, items))
    return found


def _texts(filing: bytes) -> str:
    """The filing without its cover page and signatures, then its press releases."""
    body, releases = "", []
    for document in re.findall(r"(?s)<DOCUMENT>(.*?)(?:</DOCUMENT>|\Z)", _decoded(filing)):
        kind = re.search(r"<TYPE>(\S+)", document)
        text = document.partition("<TEXT>")[2].partition("</TEXT>")[0]
        if kind is None or text.lstrip().startswith("<PDF>"):  # a copy of what is there as text
            continue
        if kind[1] == "8-K":
            body = body or _between(_plain(text))
        elif re.fullmatch(r"EX-99(\.\w+)?", kind[1]):
            releases.append(_plain(text))
    if releases and len(body) > BODY:
        body = body[:BODY] + "\n[...]"
    return "\n\n".join(part for part in (body, *releases) if part)


def _decoded(raw: bytes) -> str:
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


def _between(text: str) -> str:
    """From the first heading after the cover page to the signatures."""
    cover = re.search(r"(?i)emerging growth company, indicate.*", text)
    heading = r"(?im)^(?:(?:item\s*)?\d\.\d\d|section\s*\d\b|(?:introductory|explanatory) note).*"
    start = re.compile(heading).search(text, cover.end() if cover else 0)
    text = text[start.start() if start else cover.end() if cover else 0 :]
    signed = re.search(r"(?im)(?:^signatures?\b.*\n)?^.*duly caused\b", text)
    return (text[: signed.start()] if signed else text).strip()


def _plain(markup: str) -> str:
    """HTML as lines of text. A row of a table is one line."""
    if re.search(r"(?i)</(?:p|div|td)>|<br", markup):  # else it is plain text, its lines are meant
        markup = re.sub(r"\s+", " ", markup)
    markup = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", markup)
    markup = re.sub(r"(?i)</(?:p|div|tr|h\d|li|table)>|<br[^>]*>", "\n", markup)
    text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", markup))
    lines = (re.sub(r"[\s\u200b\ufeff]+", " ", line).strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)
