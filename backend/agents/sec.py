"""Company news from the SEC, as text.

- **8-K**: a US company files one within four business days of an important event, usually with its press
  release attached.
- **6-K**: the same from foreign companies whose shares trade here.
- **Schedule 13D**: somebody holds more than 5% of a company and may want a say in it. It tells who, how
  much and why.

EDGAR lists each one within a minute or so. There is nobody in between who picks the news, and no license
to its text.

The SEC asks automated programs to say who they are, with a way to reach them, and to stay under ten
requests a second. ``contact`` goes to www.sec.gov only: every address starts with ``SITE`` and redirects
aren't followed.
"""

import asyncio
import html
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from urllib.parse import quote_plus
from xml.etree import ElementTree

import httpx

from agents.events import Event
from app.core import clock
from app.core.market_calendar import NY, now_ny

SITE = "https://www.sec.gov"
FEED = (
    "/cgi-bin/browse-edgar?action=getcurrent&type={}&owner=include&output=atom&count=100&start={}"
)
COMPANY = (
    "/cgi-bin/browse-edgar?action=getcompany&CIK={:010}&type={}&output=atom&count=100&start={}"
)
SYMBOLS = "/files/company_tickers_exchange.json"
PAUSE_S = 0.25
PAGES = 12  # of 100 filings: more than the busiest evening
MAX_BYTES = 6_000_000  # of a filing; its texts come first, pictures and data after them
BODY = 20_000  # characters of the filing itself when a press release follows
SIGNED = 1_000  # characters that signatures take at most
EXCHANGES = {"NYSE", "Nasdaq", "CBOE", "TXSE"}

EVENT, FOREIGN, STAKE = "8-K", "6-K", "SCHEDULE 13D"  # as the feed names them
SOURCES = {EVENT: "SEC 8-K", FOREIGN: "SEC 6-K", STAKE: "SEC Schedule 13D"}

ITEM = re.compile(r"Item (\d\.\d\d)")
RESULTS = "2.02"
UNREGISTERED_SALE = "3.02"
RESULTS_ALONE = {
    RESULTS,
    "7.01",
    "9.01",
}  # with a presentation for investors, and the list of exhibits
# 8-K items that can move a stock for days. Left out: votes, bylaws, new debt, share sales, exhibits alone.
ITEMS = {
    "1.01": "a material agreement",
    "1.02": "the end of a material agreement",
    "1.03": "bankruptcy",
    "1.05": "a cybersecurity incident",
    "2.01": "an acquisition or sale completed",
    RESULTS: "financial results",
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

# Forms by which a company sells shares or registers them for sale. Left out: 424B2 (a bank's notes, hundreds a
# day) and 424B3 (an update of an earlier prospectus).
SHARE_SALES = frozenset(
    [
        "424B1",
        "424B4",
        "424B5",
        "424B7",
        "S-1",
        "S-1/A",
        "F-1",
        "F-1/A",
        "S-3",
        "S-3/A",
        "S-3ASR",
        "F-3",
        "F-3/A",
        "F-3ASR",
    ]
)
COMPANY_PAGES = 5  # of 100 filings of one company


@dataclass(frozen=True)
class Entry:
    """A filing as the feed lists it."""

    form: str
    company: str
    cik: int  # the SEC's number of the company
    role: str  # "Filer"; of a stake "Subject" (the company) or "Filed by" (the holder)
    accession: str
    accepted: datetime
    items: list[str]


@dataclass(frozen=True)
class Filing:
    event: Event  # its text still empty
    path: str
    form: str
    items: tuple[str, ...] = ()  # of an 8-K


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

    async def filings(self, since: datetime, forms: Iterable[str] = SOURCES) -> list[Filing]:
        """What was accepted after ``since`` about listed companies, oldest first, without its text."""
        await self._load_symbols()
        found: dict[str, Filing] = {}
        for form in forms:
            for page in range(PAGES):
                entries = _entries(await self._get(FEED.format(quote_plus(form), page * 100)))
                for entry in entries:
                    filing = self._filing(entry) if entry.accepted > since else None
                    if filing and filing.form == form:  # the feed also lists corrections, "8-K/A"
                        found[entry.accession] = filing
                if not entries or entries[-1].accepted <= since:
                    break
        return sorted(found.values(), key=lambda f: f.event.time)

    async def read(self, filing: Filing) -> Event:
        raw = _decoded(await self._get(filing.path))
        # Results and nothing else: the numbers are in the press release, and a reader takes only so many
        # characters. With other news beside them (a chief leaves) that comes first: only the filing tells it.
        first = RESULTS in filing.items and set(filing.items) <= RESULTS_ALONE
        text = _stake(raw) if filing.form == STAKE else _texts(raw, filing.form, first)
        return replace(filing.event, text=text)

    async def past_results(self, symbol: str) -> list[datetime]:
        """When the company filed its earlier results, the latest first: among its last 100 8-Ks."""
        cik = await self._cik(symbol)
        if cik is None:
            return []
        filed = _company_entries(await self._get(COMPANY.format(cik, EVENT, 0)))
        return sorted((when for _, when, items in filed if RESULTS in items), reverse=True)

    async def share_sales(self, symbol: str, since: datetime) -> list[tuple[str, datetime]] | None:
        """(form, when accepted) of the company's filings after ``since`` that sell shares or register them for
        sale, newest first: a prospectus, a registration, or an 8-K about an unregistered sale. None when
        the company isn't known or files too much to read back that far."""
        cik = await self._cik(symbol)
        if cik is None:
            return None
        found = []
        for page in range(COMPANY_PAGES):
            filed = _company_entries(await self._get(COMPANY.format(cik, "", page * 100)))
            found += [
                (form, when)
                for form, when, items in filed
                if when > since
                and (form in SHARE_SALES or (form == EVENT and UNREGISTERED_SALE in items))
            ]
            if len(filed) < 100 or min(when for _, when, _ in filed) <= since:
                return sorted(set(found), key=lambda f: f[1], reverse=True)
        return None

    async def _cik(self, symbol: str) -> int | None:
        await self._load_symbols()
        return next((c for c, s in self._symbols.items() if s == symbol), None)

    def _filing(self, e: Entry) -> Filing | None:
        """None when it isn't about a listed company or holds nothing that moves a stock. A stake is
        listed twice: under the company and under who holds it."""
        told = [ITEMS[i] for i in e.items if i in ITEMS]
        if e.cik not in self._symbols or e.role == "Filed by" or (e.form == EVENT and not told):
            return None
        what = {FOREIGN: "news of a foreign company", STAKE: "somebody holds more than 5%"}
        title = f"{e.company}: {what.get(e.form) or ', '.join(told)}"
        event = Event(
            e.accession, self._symbols[e.cik], e.accepted, SOURCES.get(e.form, ""), title, ""
        )
        folder = f"/Archives/edgar/data/{e.cik}/{e.accession.replace('-', '')}"
        return Filing(event, f"{folder}/{e.accession}.txt", e.form, tuple(e.items))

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


def _entries(feed: bytes) -> list[Entry]:
    atom, found = "{http://www.w3.org/2005/Atom}", []
    for entry in ElementTree.fromstring(feed).iter(f"{atom}entry"):
        title = entry.findtext(f"{atom}title", "")
        named = re.fullmatch(r"(.+?) - (.*) \((\d{10})\) \((\w[\w ]*)\)", title.strip())
        accession = entry.findtext(f"{atom}id", "").rpartition("=")[2]
        accepted = entry.findtext(f"{atom}updated", "")
        if named is None or not accession or not accepted:
            continue
        form, company, cik, role = named.groups()
        when = datetime.fromisoformat(accepted).astimezone(NY)
        items = ITEM.findall(entry.findtext(f"{atom}summary", ""))
        found.append(Entry(form, company.strip(), int(cik), role, accession, when, items))
    return found


def _company_entries(feed: bytes) -> list[tuple[str, datetime, list[str]]]:
    """(form, when accepted, an 8-K's items) of each filing on a company's own list."""
    atom, found = "{http://www.w3.org/2005/Atom}", []
    for entry in ElementTree.fromstring(feed).iter(f"{atom}entry"):
        kind = entry.find(f"{atom}category")
        when = datetime.fromisoformat(entry.findtext(f"{atom}updated", "")).astimezone(NY)
        items = ITEM.findall(entry.findtext(f"{atom}summary", ""))
        found.append((kind.get("term", "") if kind is not None else "", when, items))
    return found


def _decoded(raw: bytes) -> str:
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


def _documents(filing: str) -> list[tuple[str, str]]:
    """(type, content) of each document. PDF copies of what is there as text are left out."""
    found = []
    for document in re.findall(r"(?s)<DOCUMENT>(.*?)(?:</DOCUMENT>|\Z)", filing):
        kind = re.search(r"<TYPE>([^\n<]+)", document)
        content = document.partition("<TEXT>")[2].partition("</TEXT>")[0]
        if kind and not content.lstrip().startswith("<PDF>"):
            found.append((kind[1].strip(), content))
    return found


def _is_release(kind: str) -> bool:
    return bool(re.fullmatch(r"EX-99(\.\w+)?", kind))


def _texts(filing: str, form: str, releases_first: bool = False) -> str:
    """The filing without its cover page and signatures, then its press releases (or those first)."""
    documents = _documents(filing)
    body = next((_inside(_plain(text), form) for kind, text in documents if kind == form), "")
    releases = [_plain(text) for kind, text in documents if _is_release(kind)]
    if releases and len(body) > BODY:
        body = body[:BODY] + "\n[...]"
    parts = (*releases, body) if releases_first else (body, *releases)
    return "\n\n".join(part for part in parts if part)


def _stake(filing: str) -> str:
    """Who holds how much of the company, why, and how it was paid for; then a letter, if there is one."""
    documents = _documents(filing)
    form = next((text for kind, text in documents if kind == STAKE), "")

    def told(field: str) -> list[str]:
        found = re.findall(rf"(?s)<{field}>(.*?)</{field}>", form)
        return [" ".join(html.unescape(x).split()) for x in found if x.strip()]

    holders = told("reportingPersonName")
    most = max((float(x) for x in told("percentOfClass") if re.fullmatch(r"[\d.]+", x)), default=0)
    more = f" and {len(holders) - 1} more" if len(holders) > 1 else ""
    parts = [f"{holders[0]}{more} hold {most:g}% of the shares."] if holders else []
    for name, field in (
        ("Why", "transactionPurpose"),
        ("Paid with", "fundsSource"),
        ("Agreements", "contractDescription"),
    ):
        parts += [f"{name}: {text}" for text in told(field)]
    letters = [_plain(text) for kind, text in documents if _is_release(kind)]
    return "\n\n".join(parts + [x for x in letters if "joint filing" not in x[:400].lower()])


def _inside(text: str, form: str) -> str:
    """The main document after its cover page and before its signatures."""
    if form == FOREIGN:  # its cover page ends with boxes to tick
        ticks = (
            r"(?im)^.*(?:form\s*40-?f|check\s*mark|rule\s*101\s*\(b\)|12g3-2\s*\(b\)).*$"
            r"|^\W*yes[\W_xoþ]*no[\W_xoþ]*$"
        )
        boxes = list(re.finditer(ticks, text[:6000]))
        start = boxes[-1].end() if boxes else 0
    else:  # an item's heading, else what follows the cover page's last box
        cover = re.search(r"(?i)emerging growth company, indicate.*", text)
        heading = (
            r"(?im)^(?:(?:item\s*)?\d\.\d\d|section\s*\d\b|(?:introductory|explanatory) note).*"
        )
        found = re.compile(heading).search(text, cover.end() if cover else 0)
        start = found.start() if found else cover.end() if cover else 0
    text = text[start:]
    signed = re.search(r"(?im)(?:^signatures?\b.*\n)?^.*duly caused\b", text)
    # TSMC, Honda and others put the news itself after the signatures.
    if signed and (form == EVENT or len(text) - signed.start() <= SIGNED):
        text = text[: signed.start()]
    return text.strip()


def _plain(markup: str) -> str:
    """HTML as lines of text. A row of a table is one line."""
    if re.search(r"(?i)</(?:p|div|td)>|<br", markup):  # else it is plain text, its lines are meant
        markup = re.sub(r"\s+", " ", markup)
    markup = re.sub(r"(?is)<!--.*?-->|<(script|style|head|ix:header)\b.*?</\1>", " ", markup)
    markup = re.sub(r"(?i)</(?:p|div|tr|h\d|li|table)>|<br[^>]*>", "\n", markup)
    text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", markup))
    lines = (re.sub(r"[\s\u200b\ufeff]+", " ", line).strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)
