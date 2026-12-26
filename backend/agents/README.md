# Trading agents

Algos whose decisions a language model (Claude) makes: it reads a piece of news about a stock,
decides whether to trade it, and looks after the position. It places its own orders, on a **paper
account only**, through limits that code checks.

> [!NOTE]
> In development: the workflow below works, and has been tried on a paper account. There is no evidence
> that it makes money.

```mermaid
flowchart LR
    NEWS["A piece of news"] --> SORT["First look<br/>a small model: routine?"]
    SORT -- "worth reading" --> STUDY["Study<br/>Claude: trade it or pass"]
    STUDY -- "open_position" --> ACC["Account (code)<br/>limits, size, stop"]
    ACC -. "refused, and why" .-> STUDY
    ACC --> API["Backend<br/>paper-only lock"] --> TWS["TWS"]
    TWS --> POS["Position<br/>with its stop"]
    POS --> REVIEW["Review<br/>Claude: keep, tighten or close"]
    REVIEW -- "tighten_stop, close_position" --> ACC
```

## Getting it running

```bash
pip install -r requirements-agents.txt     # the Anthropic SDK; the backend itself doesn't need it
ant auth login                             # Claude access: Anthropic's CLI, brew install anthropics/tap/ant
echo 'SEC_USER_AGENT=Your Name you@example.com' >> .env     # the SEC wants to know who asks
python scripts/agent_smoke.py              # free: checks all of this
```

Then press **Start** on the dashboard's Agent Desk card. The **Agent decisions** card below shows what it read,
what it decided and why, and what that cost. Its log says the same as it happens:

```
looked at the stocks of 48 filings: 31 to study
[MICC] sort: routine. Shares given to employees under an existing plan ...
[KBH] sort: worth reading. Orders fell 24% ...
[KBH] study: passed, down 56% over 3 days. Net orders fell 24%, but it has been public for hours ...
```

Claude calls are billed to a Claude Console account, apart from any Claude plan. `ANTHROPIC_API_KEY` works
instead of the sign-in.

## The files

| File | What it does |
|---|---|
| [`algo/agent_desk_algo.py`](../algo/agent_desk_algo.py) | the process: when to think, and the stops and last days in between |
| `sec.py` | the news: filings from the SEC, as text |
| `inbox.py` | the news still to be looked at, a file each |
| `desk.py` | the jobs, `study` (with the first look) and `review`: what the model is shown, and its tools |
| `account.py` | one brokerage account: every limit, the orders, the stops, the agent's own records |
| `loop.py` | one run: the model thinks and calls tools until a tool ends the run |
| `llm.py` | every call to Claude: price, daily cap, saved replies, simulated time |
| `config.py` | models, prices, limits |
| `journal.py` | what each run did, what it cost, what became of each order |
| `score.py` | did its forecasts come true? |
| `release.py` | the Release Reader's question: a results release, up or down until the next close? |
| `trader.py` | what every trading program does besides thinking: stops, last days, scoring, Stop & flatten |
| `prompts/` | the instructions; each run records which version it had |

## Who decides what

**The model** decides whether to trade, up or down, how strongly it believes it, how wide the stop is
(1.5 to 3 average daily ranges) and for how long (1 to 10 trading days). Later it may tighten the stop
or close. It gives a forecast for every piece of news it studies, also when it passes, so all of them can
be scored.

**Code** decides whether the order goes out and for how many shares. The model can't change any of
this, only be told no and why:

| Limit (paper) | |
|---|---|
| Risk per position | $100 at high conviction, a third or two thirds of it below that |
| Size | $2,000 per position, 5 positions, 3 new ones a day |
| Bad day | no new position after losing $200 |
| When | 9:35 to 15:45 New York time, with current prices |
| What | listed company stocks from $5 that move at least 1% a day, spread up to 0.25%; nothing another algo or a manual order holds |
| Price | no more than half a daily range from what the model was shown |
| Shorts | not under the short sale rule, nor when that is unknown |

The stock is always the one the news is about. The model has no way to name another, whatever a text
tells it to do.

## The process

`agent_desk` on the dashboard, started and stopped like any algo. Four loops run side by side, so a
model that thinks for a minute never holds up a stop:

- **Collect**, every minute from 6:00 to 22:00: new filings of listed companies go to the inbox.
- **Watch**, every 15 s: notices a stop that filled, keeps one stop on each position, closes a position
  whose stop should have fired and didn't, and closes each position at 15:50 on its last day.
- **Think**, one thing at a time from 9:35 to 15:45: news about a position (a review of it), else news
  about another stock, else a review of each position once a day from 10:00.
- **Score**, once after each close: which forecasts are over, and did they come true?

## The news

Three kinds of filings from the SEC, asked for every minute:

| | From whom | A quiet day |
|---|---|---|
| **8-K** | a US company, within four business days of an important event: results, a deal, a new CEO; most with their press release | about 150 |
| **6-K** | the same from foreign companies whose shares trade here | about 90 |
| **Schedule 13D** | somebody who holds more than 5% of a company, often to have a say in it: who, how much and why | about 5 |

Most come in the hour after the close, so most news is studied the next morning.

Next to the text the model sees what the platform measures anyway: the price, its moves and daily range,
the volume compared with normal, the trend, how high the implied volatility is, whether the stock can be sold
short today, and the market's move.

Another source only has to put its news into the inbox (`inbox.py`), as `sec.py` does.

Code sorts the news before a study costs money:

1. 8-Ks about votes, bylaws, new debt or exhibits alone are left out, and so are all corrections.
2. At 9:35 each stock is checked against the limits above. One that can't be traded is put aside. One that
   only can't be traded right now (a wide spread after the open, no price, no answer from the backend) is
   looked at again a quarter of an hour later.
3. The stock that moved most since the last close is studied first, measured in its daily ranges: only
   a few positions fit in a day, and a stock that hardly moved rarely pays for a study. That is all the
   order rests on. Tested on five years of 8-Ks, going with the big moves for up to two weeks earned a
   little in 2022 to 2024 and lost in 2025 and 2026, when big moves went on no more than small ones.
4. Once no position can be opened any more, nothing is studied.

What is left goes to a small model first, with the text and how far the stock moved. It sorts out what is
routine: a buyback that goes on, shares for employees, a meeting. In doubt it passes the news on, and what
it can't answer goes on too.

News counts for one trading day: what came out since 15:45 of the day before. It waits in
`backtest/data/agent_inbox/`, a JSON file each (`id`, `symbol`, `time`, `source`, `title`, `text`), also
while the API is down, the sign-in has ended, prices are delayed or the day's money is spent. Then it
moves to a folder that says what became of it. You can add a file by hand.

The SEC asks automated programs for a name and an address: set `SEC_USER_AGENT` in `.env`. It is sent to
www.sec.gov only. Without it no news is collected.

Without access to Claude it doesn't start, unless it holds positions: those it still watches. While it is
stopped its positions keep their stops, but nobody closes them on their last day.

## The Release Reader: results, read, traded on paper and scored

After a company reports, its stock often jumps and then moves several percent more, but on 2023 to 2025 neither the
gap nor the first two hours told which way. Does the text of the release? A program of its own,
[`algo/release_reader_algo.py`](../algo/release_reader_algo.py), finds out. **There is no evidence yet that it does.**

**Reading** (`release.py`, `prompts/release.md`)

- Every minute it asks the SEC for new 8-Ks with results. It reads about a stock that trades $20M or more a day and
  stands 1.5 or more of its average daily ranges from the last close, the largest move first: after the close from 16:05
  to 19:50, before the open from 6:00 to 9:20 (both only with a spread of 0.5% or less, looked at again every ten
  minutes), and from 9:35 to 11:00 by where it opened.
- The filing often comes later than the press release: by about 20 minutes in the middle of 56 releases with headlines
  (a rough count), at once for others. The first jump is over by then.
- The model sees the release (its first 16,000 characters), the move, the quarters the company had reported to the SEC
  before, how the stock took its last eight results, how others of its industry that this program saw in the last
  two weeks took theirs, and the market. It takes a side until the next close (in the evening: tomorrow's), or stays out and guesses all
  the same.
- A release costs 5 to 8 cents. The daily cap (`AGENT_DAILY_USD`, $1) is shared with every other agent; what is left when
  it is reached stays unread.

**Orders** (`account.py`, limits in `config.py` `RELEASE_LIMITS`: paper accounts only)

- A side with a chance of 54% or more is an order: up to $1,000, less in a wild stock, so that the stop loses $100 at most
  at its level. There is no cap on the number of positions; after $500 of realized losses in a day no new one is opened.
- The stop is 3 daily ranges away. On 2,116 past releases nearer ones cost money whichever side one took. A position 3
  ranges ahead gets its stop 1 range behind the price; on the same releases that changed next to nothing.
- In the regular session the stop is attached to the order. Outside it IB works neither, so a limit order at the quote goes
  first and a stop-limit right after the fill, which IB works from 4:00 to 20:00. When the price is past a stop
  for 20 seconds and it hasn't filled, the program closes the position itself.
- An order that doesn't fill, or meets a wide spread, is tried again for five minutes, then dropped. A stock that fell 10%
  may not be sold short at the bid (SEC Rule 201): it is offered a cent above it.
- Everything is closed at 15:50 of the day the call was about. **A position from the evening is held overnight, from
  Friday over the weekend, and between 20:00 and 4:00 no stop works.**

**Scoring**: after each close every call is measured next to SPY, traded or not. `python scripts/agent_scores.py` shows
how many came true, beside what simply following the gap would have given. From about 54% on a side would pay for its
trading. Only new releases count: the model may know how older ones ended.

## Keeping a stop in place

- The stop goes in with the entry and stays until cancelled, overnight too. It only moves closer.
- A stop is moved only once the old one is confirmed gone. If the new one is rejected, the old one comes
  back. If neither can be placed, the position is closed. If that fails too, the log says so and the next
  `guard()` tries again.
- Changes to one account wait for each other, so two pieces of news can't buy a stock twice and a stop
  can't be moved while its position closes.
- `Account.guard()` makes sure that each position has one stop, for exactly its shares, and cancels a
  stop whose position is gone. The process calls it at the start and every minute.
- It closes only the shares it bought. If you buy the same stock by hand, yours stay.

A stop doesn't protect against a jump overnight: a position can lose more than the risk above.

## When something goes wrong

No decision means no trade. A run ends without one on a refusal or incomplete reply, an API failure, a
limit (10 model calls, 300 s) or the daily cap. An unexpected error inside an order ends the run: the
model isn't told to try again, and there is one order per piece of news.

Trading in a stock is often halted while news about it comes out. News about a position then waits until
the stock has a price again, which is checked every minute. If the model decides to close and nothing can
be sold just then, the position is closed at 15:50 that day. Its stop stays until then.

A position is noted down before its order goes out. If the answer gets lost, or the process dies in
between, the account shows a minute later what became of it, and the agent looks after it from there.
While TWS is logged in to another account, the agent reads nothing from it and sends nothing.

## Paper and live

An agent can't trade a live account today, for three independent reasons: the backend refuses its orders
there (`order_tags.LIVE_AGENTS` is empty), the account checks before each order that TWS is still logged
in to the kind it was set up for, and there are no live limits in `config.TRADE_LIMITS`.

It is built so that this can change, for one agent or for both kinds side by side:

- Whatever differs between accounts is in `Account`: backend, order tag, limits, positions.
- `Desk` takes several accounts. It decides once, looking at the first. The others get the same decision
  under their own limits, at no extra model cost. Where the first refuses, the others get nothing.
- The model isn't told which kind of account it trades, nor about the others. Otherwise its results on
  paper would say little about live.
- The cost cap counts all agents together.

Running both needs a second backend, since one backend is logged in to one TWS, with its own data folder.

## Is it any good?

Nobody knows yet. But every study ends in a forecast, also when the agent passes: where the stock goes next to
the market, how sure it is of that, and over how many trading days. After each close the process measures
the ones that are over and says so in its log. All that is known so far:

```bash
python scripts/agent_scores.py      # free, also while the agent is stopped
```

- A forecast runs from the price the model was shown to the close of its last day, dividends included, less
  what SPY did in that time. 50% says it has no view, so those don't count.
- An agent that says 55% should be right 55% of the time. "Its way" is how far the stock went in the
  direction it said: a trade costs about 0.2%.
- What the first reader sorted is followed for five days. If stocks move no more after news "worth
  reading" than after "routine" news, it sorts no better than chance.
- The forecasts of one day share its market, so the t counts days, not forecasts.

This takes patience. In five days half of all stocks end up more than 3% away from the market, with or without
news. Somebody who only guesses, 20 times a day, still gets anything from 45% to 55% right in a month, and
from 47% to 53% in three months (tried on the prices of 2025 and 2026).

## Cost

Measured on 2026-12-23, a quiet day, with its real filings. 71 were left after the free checks:

| | |
|---|---|
| First look (`claude-haiku-5-5`) | 0.05 cents a filing. It passed on 36 of the 71 and called 35 routine; none of those was real news |
| Study (`claude-opus-5-6`) | 1.7 cents a filing on average, 3.3 at most |
| A whole day like that | about 70 cents |

When companies report their results there is more to read, and the cap ends the day earlier. The stocks that
moved most are studied first.

Every reply's token counts are priced (`config.PRICES`) and added to the day's total, which survives a
restart. At `AGENT_DAILY_USD` (default 1) no new call starts in any agent, so a day ends at most one
call per running agent over it. A call cut off by the time limit may be billed without being counted.

Three things keep it low, and are easy to undo by accident:

- The instructions and tools are the same to the letter for every stock, so they are paid for once and
  then read from the cache for a twentieth of the price. A stock's name in a tool's description ends that.
- The conversation is only cached from the second call on. Almost every run is over after one, and
  caching costs a quarter more.
- The study gets the first 12,000 characters of a text (`desk.MAX_NEWS`), the first look 20,000
  (`desk.MAX_SORT`), and a cut is said. What matters comes first in a filing. Pages of numbers take twice as
  many tokens as prose.

## Records

`backtest/data/agent_desk/<day>/`: `runs.jsonl` (each run with its whole conversation), `calls.jsonl`
(each paid call), `orders.jsonl` (each order asked for, per account, and what became of it),
`events.jsonl` (each piece of news with its stock's numbers, or why it wasn't traded), `forecasts.jsonl`
(each forecast with the prices it was made at) and `scores.jsonl` (what became of those that ended). They stay
on this machine and in your own backup.

## Testing it

```bash
cd backend
pytest tests/test_agent*.py
```

They take seconds, with no network and no cost: scripted answers stand in for Claude's.
`test_agents_workflow.py` runs the whole workflow on the simulated market, where prices move, stops fill
and days pass, and through the real backend with a fake IB, down to the orders IB would get.
`test_agent_desk_algo.py` runs the process over several such days, `test_agents_score.py` measures forecasts.

Against the real things, from the repo root:

```bash
python scripts/agent_smoke.py               # free: SDK, Claude access, cost, account, SEC
python scripts/agent_smoke.py --claude      # one real run with the small model, under a cent
python scripts/agent_smoke.py --orders T    # PAPER, regular hours: the whole workflow with real orders
```

**In a backtest** simulated time jumps ahead whenever the program waits, so a model call blocks instead:
the clock stands still, then moves on by the seconds the reply took. `Claude(replies=folder)` keeps every
reply and answers the same request from it again for free; `offline=True` never calls the API.
