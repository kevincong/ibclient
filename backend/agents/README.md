# Agents

Trading agents: algos whose decisions a language model (Claude) makes. This folder is the part that
thinks. An agent's process, its card on the dashboard and its orders are an ordinary algo in
`backend/algo/` built on the shared `BackendClient`.

So far this is the core only: no agent runs yet.

```bash
pip install -r requirements-agents.txt   # the Anthropic SDK; the backend itself doesn't need it
```

| File | What it does |
|---|---|
| `config.py` | models, prices, limits of a run, the daily cost cap |
| `loop.py` | one run: the model thinks and calls tools until a tool ends the run |
| `llm.py` | every call to Claude: price, cap, saved replies, simulated time |
| `journal.py` | what each run did and cost |

## A run

```python
async def decide(args: Decision) -> dict: ...


run = await run_agent(
    Claude(Journal()),
    model=config.TRADER,
    system="...",
    prompt="...",
    tools=[Tool("decide", "Record the decision.", Decision, decide, ends=True)],
)
```

- The model can do only what its tools do. There is no web, shell or file access here.
- A tool's input is checked against its pydantic model before the tool runs. A tool says no by raising
  `Refused`: the model reads why and may try something else.
- **No decision means no trade.** A run ends without one on a refusal or an incomplete reply, an API
  failure, a limit (10 model calls, 300 s) or the daily cap. Calls in an incomplete reply never run.
- An unexpected error inside a tool ends the run: an order may be half done, so the model isn't told
  to try again. The time limit cuts off the model, never a tool.
- The conversation only grows. The API refuses a request whose earlier part was edited.

## Paper and live

Agents trade paper accounts today. So that one can go live later, or run on both, nothing in this
folder depends on the account:

- **The model isn't told which kind of account it trades.** Prompts, tools and answers read the same.
  Otherwise its results on paper would say little about live.
- What differs per account (the backend it talks to, its order tag, its limits) belongs to the agent's
  algo and reaches a run only through the tools it passes.
- The cost cap counts every process that writes to the journal: the dollars are real either way.

## Cost

Every reply's token counts are priced (`config.PRICES`) and added to the day's total, which survives a
restart. At `AGENT_DAILY_USD` (default 15) no new call starts in any agent, so a day ends at most one
call per running agent over it. A call cut off by the time limit may be billed without being counted.

## Journal

`backtest/data/agent_desk/<day>/runs.jsonl` holds each run with its whole conversation, `calls.jsonl`
each paid call. Both stay on this machine and in your own backup.

## In a backtest

Simulated time jumps ahead whenever the program waits, so a model call blocks instead: the clock stands
still, then moves on by the seconds the reply took. `Claude(replies=folder)` keeps every reply and
answers the same request from it again for free; `offline=True` never calls the API.
