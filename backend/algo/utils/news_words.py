"""The words of a headline: who it is about, what the word lists make of it, and whether it retells a story. Pure, and
shared by every algo that reads news; the models (FinBERT, Claude) are the backend's (``BackendClient.news_tones``,
``news_second_look``).
"""

import re

# shared with the backend's news feed
from app.core.company.news_feed import jaccard as jaccard
from app.core.company.news_feed import word_set as word_set

ALIASES = {
    "AAPL": ("Apple",),
    "MSFT": ("Microsoft",),
    "NVDA": ("Nvidia",),
    "AMZN": ("Amazon",),
    "META": ("Meta", "Facebook", "Instagram"),
    "TSLA": ("Tesla",),
    "GOOGL": ("Google", "Alphabet"),
    "GOOG": ("Google", "Alphabet"),
    "AMD": ("Advanced Micro",),
    "JPM": ("JPMorgan", "JP Morgan"),
    "LLY": ("Eli Lilly", "Lilly"),
    "UNH": ("UnitedHealth",),
    "WMT": ("Walmart",),
    "XOM": ("Exxon", "ExxonMobil", "Exxon Mobil"),
    "COST": ("Costco",),
    "HD": ("Home Depot",),
    "PFE": ("Pfizer",),
    # the rest of the 100 stocks the quick rule was tested on, where headlines use another form
    "APO": ("Apollo",),
    "CASY": ("Casey's",),
    "SPCX": ("SpaceX",),
    "QSR": ("Restaurant Brands",),
    "CW": ("Curtiss-Wright",),
    "ANF": ("Abercrombie",),
    "MRSH": ("Marsh",),
    "ZION": ("Zions",),
    "VFC": ("VF Corp",),
    "PH": ("Parker-Hannifin",),
    "HIG": ("Hartford",),
    "FLUT": ("Flutter",),
    "KEY": ("KeyBank",),
    "NWSA": ("News Corp",),
    "IFF": ("International Flavors",),
    "LYB": ("LyondellBasell",),
    "SMCI": (
        "Super Micro",
        "Supermicro",
    ),
    "MKC": ("McCormick",),
    "CDNS": ("Cadence",),
    "EL": ("Estee Lauder",),
    "CMG": ("Chipotle",),
    "AWK": ("American Water",),
    "TROW": ("T. Rowe Price",),
    "DPZ": ("Domino's",),
    "ULTA": ("Ulta",),
    "CDW": ("CDW",),
    "KNX": ("Knight-Swift",),
    "KEYS": ("Keysight",),
}

QUICK_DROPPED = {"surges", "soars", "jumps", "rallies", "plunges", "slumps", "tumbles", "sinks"}
BANK_DROPPED = {"upgrade", "upgraded", "downgrade", "downgraded", "outperform"}
# cut from the end of IB's longName to get the name headlines use
NAME_SUFFIXES = frozenset(
    {
        *("INC", "CORP", "CO", "LTD", "PLC", "NV", "SA", "AG", "SE", "LP", "LLC", "HOLDINGS"),
        *("HOLDING", "HLDGS", "HLDG", "GROUP", "CL", "CLASS", "A", "B", "C", "THE", "COMPANY"),
        *("CORPORATION", "INCORPORATED", "LIMITED", "ADR", "SPON", "COM", "NEW", "TECHNOLOGIES"),
        *("TECHNOLOGY", "INTERNATIONAL", "INTL", "ENTERPRISES", "ENTERPRISE", "&"),
    }
)

# --- earnings-aware sentiment lexicon --------------------------------------
# Weighted phrases. Report-related terms bump a headline's weight because
# earnings/guidance are the catalysts worth trading.
BULLISH = {
    "beats": 2,
    "beat estimates": 3,
    "tops estimates": 3,
    "tops expectations": 3,
    "better-than-expected": 3,
    "better than expected": 3,
    "exceeds": 2,
    "exceeded": 2,
    "raises guidance": 3,
    "raises outlook": 3,
    "raises forecast": 3,
    "boosts outlook": 3,
    "lifts guidance": 3,
    "record revenue": 3,
    "record profit": 3,
    "record quarter": 3,
    "blowout": 3,
    "surges": 2,
    "soars": 2,
    "jumps": 2,
    "rallies": 1,
    "upgrade": 2,
    "upgraded": 2,
    "buyback": 2,
    "share repurchase": 2,
    "dividend increase": 2,
    "raises dividend": 2,
    "strong demand": 2,
    "outperform": 2,
    "profit rises": 2,
    "revenue jumps": 2,
}
BEARISH = {
    "misses": -2,
    "missed estimates": -3,
    "falls short": -3,
    "below estimates": -3,
    "worse-than-expected": -3,
    "worse than expected": -3,
    "cuts guidance": -3,
    "lowers guidance": -3,
    "cuts outlook": -3,
    "lowers outlook": -3,
    "slashes forecast": -3,
    "profit warning": -3,
    "warns": -2,
    "downgrade": -2,
    "downgraded": -2,
    "plunges": -2,
    "slumps": -2,
    "tumbles": -2,
    "sinks": -2,
    "disappointing": -2,
    "weak demand": -2,
    "layoffs": -2,
    "recall": -2,
    "investigation": -2,
    "sec probe": -3,
    "lawsuit": -1,
    "fraud": -3,
    "revenue falls": -2,
    "profit falls": -2,
    "guidance cut": -3,
}
REPORT_TERMS = (
    "earnings",
    "quarterly",
    "quarter",
    "q1",
    "q2",
    "q3",
    "q4",
    "results",
    "revenue",
    "eps",
    "guidance",
    "outlook",
    "forecast",
)


def names_company(symbol: str, headline: str) -> bool:
    """Whether ``headline`` names ``symbol``'s company (ticker or alias)."""
    names = (symbol, *ALIASES.get(symbol, ()))
    pattern = r"\b(" + "|".join(re.escape(n) for n in names) + r")\b"
    return re.search(pattern, headline, re.IGNORECASE) is not None


def company_name(long_name: str) -> str:
    """IB's longName without its legal suffixes: "DOMINO'S PIZZA INC" -> "DOMINO'S PIZZA"."""
    words = [
        w for w in re.split(r"[^A-Z0-9&'.]+", (long_name or "").upper().replace("-", " ")) if w
    ]
    while words and words[-1].strip(".") in NAME_SUFFIXES:
        words.pop()
    while words and words[0] == "THE":
        words.pop(0)
    name = " ".join(words)
    return name if len(name) > 2 and name != "NEWS" else ""  # News Corp: see ALIASES


def has_word(phrase: str, text: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", text) is not None


def quick_score(headline: str, bank: bool) -> tuple[int, bool]:
    """``score_sentiment`` by whole words, without the words that only report a price move (nor, for a
    bank, the ratings it gives to others)."""
    text = headline.lower()
    drop = QUICK_DROPPED | (BANK_DROPPED if bank else set())
    score = sum(
        weight
        for table in (BULLISH, BEARISH)
        for phrase, weight in table.items()
        if phrase not in drop and has_word(phrase, text)
    )
    report = any(has_word(term, text) for term in REPORT_TERMS)
    if report and score:
        score = int(score * 1.5) if score > 0 else -int(-score * 1.5)
    return score, report


def score_sentiment(headline: str) -> tuple[int, bool]:
    """Return (net_score, is_report_related) for a headline.

    Report-related headlines have their net score amplified (×1.5, rounded away
    from zero) so an earnings beat outranks a generic "shares rally" blurb.
    """
    text = headline.lower()
    score = 0
    for phrase, weight in BULLISH.items():
        if phrase in text:
            score += weight
    for phrase, weight in BEARISH.items():
        if phrase in text:
            score += weight
    report = any(term in text for term in REPORT_TERMS)
    if report and score:
        score = int(score * 1.5) if score > 0 else -int(-score * 1.5)
    return score, report
