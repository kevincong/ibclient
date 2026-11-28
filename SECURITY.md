# Security policy

## Reporting a vulnerability

Please **don't open a public issue** for a security problem. Use GitHub's private reporting:
**Security tab → Report a vulnerability**. You'll get a reply as soon as the maintainer can,
usually within a few days. This is a one-person research project, so there is no bounty and no
formal SLA.

Things worth reporting: a way to place or cancel orders without the caller's intent, a path
that leaks credentials or account data, an algo acting on a position it doesn't own, anything
that could move money unexpectedly.

## What never belongs in an issue, PR or log excerpt

- Account numbers (`DU…` / `U…`), balances, positions you don't want public
- Discord webhook URLs, API keys, tokens, anything from `.env`
- Unredacted logs from `backend/algo/logs/` (they contain fills and account state)

Mask them before posting. If you pasted one by mistake, edit or delete it, and rotate the
secret: a deleted comment can still be cached.

## Scope and expectations

The project talks to your IBKR session through TWS / IB Gateway and never sees your password.
It is research software with no warranty (see [LICENSE](LICENSE)). It defaults to paper
trading; running it against a live account is your decision and your risk.

Supported version: the latest commit on `main`.
