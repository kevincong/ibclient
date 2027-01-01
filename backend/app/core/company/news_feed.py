"""The one stream of new company news, from every source, in the order it reached us.

An item is {seq, symbol, time (the source's stamp), arrived (when this backend got it), source, id, title, same_as
(the seq of an earlier item of the symbol telling the same story), kind and importance (``core/company/news_kinds.py``), tone (FinBERT, None until scored or for a filing)}.
Kept in memory (the last KEEP) and appended to ``backtest/data/news_feed/<day>.jsonl`` as it arrives, so sources can
be compared later: who had a story first.
"""

import json
import logging
import re
from collections import deque
from datetime import datetime, timedelta

from app.core import clock, paths
from app.core.company.news_kinds import classify
from app.core.market_calendar import NY, now_ny

log = logging.getLogger(__name__)

DIR = paths.DATA / "news_feed"
KEEP = 5000
SAME_STORY = 0.8  # share of words two titles of one symbol have in common (Jaccard)
SAME_STORY_WITHIN = timedelta(hours=24)
SCORE_WAIT = timedelta(
    seconds=10
)  # a headline is held back this long at most for its FinBERT score
_KEYS = {"seq", "symbol", "source", "id", "title", "time", "arrived"}
# Words that turn a story round: two titles that differ in these are never the same story.
_UP = r"approv\w*|rais\w*|lifts?|boosts?|upgrad\w*|beats?|wins?|awarded|gains?|up"
_DOWN = r"reject\w*|declin\w*|cuts?|lowers?|slash\w*|downgrad\w*|miss\w*|loses?|lost|falls?|down|fails?|halts?|not|no"
_PART = re.compile(r"(\s+a)?\s+-\d-$")  # Dow Jones: a long release comes in parts, "... a -2-"


def word_set(headline: str) -> frozenset[str]:
    """Lower-cased words of a headline, numbers dropped (rewrites change them)."""
    return frozenset(w for w in re.findall(r"[a-z][a-z']*", headline.lower()))


def direction(headline: str) -> tuple[bool, bool]:
    """Whether a title says something went one way, and the other."""
    text = headline.lower()
    return bool(re.search(rf"\b({_UP})\b", text)), bool(re.search(rf"\b({_DOWN})\b", text))


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / len(a | b) if a or b else 0.0


class NewsFeed:
    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self.items: deque[dict] = deque(maxlen=KEEP)
        self.seq = 0
        self._seen: set[tuple[str, str, str]] = set()  # (symbol, source, id)

    def restore(self, days: int = 2) -> int:
        """Reload the last ``days`` recorded files, so a restart forgets nothing and the numbering goes on. A line
        that can't be used (cut off by a crash, anything else) is skipped."""
        loaded = 0
        by_seq: dict[int, dict] = {}
        for path in sorted(DIR.glob("*.jsonl"))[-days:] if DIR.is_dir() else []:
            text = path.read_text(errors="replace")
            if text and not text.endswith(
                "\n"
            ):  # or the next item would be written onto the cut line
                with open(path, "a") as f:
                    f.write("\n")
            for line in text.splitlines():
                try:
                    item = json.loads(line)
                    if "title" not in item:  # a score, written after its item
                        by_seq[item["seq"]]["tone"] = item["tone"]
                        continue
                    if not item.keys() >= _KEYS or not isinstance(item["seq"], int):
                        continue
                    key = (item["symbol"], item["source"], item["id"])
                    if key in self._seen:
                        continue
                    datetime.fromisoformat(item["time"]), datetime.fromisoformat(item["arrived"])
                except ValueError, KeyError, TypeError, AttributeError:
                    continue
                self._seen.add(key)
                self.items.append(item)
                by_seq[item["seq"]] = item
                self.seq = max(self.seq, item["seq"])
                loaded += 1
        return loaded

    def scored(self, item: dict, tone: float) -> None:
        item["tone"] = tone
        self._record({"seq": item["seq"], "tone": tone})

    def add(
        self, symbol: str, source: str, item_id: str, title: str, time: datetime, **more
    ) -> dict | None:
        """The new item, or None when this source already gave it for this symbol."""
        key = (symbol, source, item_id)
        if key in self._seen:
            return None
        self._seen.add(key)
        arrived = now_ny()
        words = word_set(_PART.sub("", title))
        kind, importance = classify(source, title)
        same = next(
            (
                i["seq"]
                for i in self.items
                if i["symbol"] == symbol
                and i["same_as"] is None
                and time - datetime.fromisoformat(i["time"]) < SAME_STORY_WITHIN
                and direction(i["title"]) == direction(title)
                and i["kind"] == kind
                and jaccard(words, word_set(_PART.sub("", i["title"]))) >= SAME_STORY
            ),
            None,
        )
        self.seq += 1
        item = {
            "kind": kind,
            "importance": importance,
            "seq": self.seq,
            "symbol": symbol,
            "time": time.astimezone(NY).isoformat(),
            "arrived": arrived.isoformat(),
            "source": source,
            "id": item_id,
            "title": title,
            "same_as": same,
            "tone": None,
            **more,
        }
        self.items.append(item)
        self._record(item)
        return item

    def since(
        self, seq: int = 0, symbols: set[str] | None = None, limit: int = 200
    ) -> tuple[list[dict], int, int]:
        """(items after ``seq``, oldest first; the number to ask after next time; how many older ones ``limit``
        cut). A headline still waiting for its score holds back itself and everything after it, so a reader that
        moves on never misses the score."""
        now, ready, last = now_ny(), [], seq
        for item in self.items:
            if item["seq"] <= seq:
                continue
            waiting = item["tone"] is None and not item["source"].startswith("SEC")
            if waiting and now - datetime.fromisoformat(item["arrived"]) < SCORE_WAIT:
                break
            last = item["seq"]
            if not symbols or item["symbol"] in symbols:
                ready.append(item)
        return ready[-limit:], last, max(0, len(ready) - limit)

    def after(self, seq: int) -> list[dict]:
        """Every item after ``seq``, scored or not."""
        return [i for i in self.items if i["seq"] > seq]

    def _record(self, item: dict) -> None:
        try:
            DIR.mkdir(parents=True, exist_ok=True)
            day = datetime.fromtimestamp(clock.time(), NY).date()
            with open(DIR / f"{day}.jsonl", "a") as f:
                f.write(json.dumps(item) + "\n")
        except OSError as e:
            log.warning("news feed not recorded: %s", e)


feed = NewsFeed()
