# Research data and off-site backup

What the platform records, how it is stored, and how it is copied to S3. The recordings are the
one thing IB cannot give back: a book, a tick or a fill that is not saved today is gone.

```mermaid
flowchart LR
    IB["IBKR<br/>TWS / Gateway"] --> API["FastAPI backend"]
    API -- "REST: quotes, books,<br/>scans, tick streams" --> REC["Recorders<br/>tick, book, quote, scan<br/>(place no orders)"]
    REC --> LOCAL["backend/backtest/data<br/>CSV, one folder per day"]
    LOCAL -- "after midnight New York<br/>tick_close.sh" --> PQ["finished tick days<br/>verified Parquet"]
    PQ --> SYNC["data --sync<br/>upload only, never deletes"]
    LOCAL -- "after the close<br/>after_close.sh" --> SYNC
    SYNC --> S3[("S3 bucket<br/>private, encrypted, versioned")]
    LOCAL --> RES["Backtester and research<br/>Python, pandas, DuckDB"]
    S3 -.-> RES
```

## What is recorded

| Recorder | Saves | Where |
|---|---|---|
| Tick Recorder | every quote change and every print of SPY and QQQ (IB tick-by-tick), with exchange and condition codes | `backtest/data/ticks/<NY date>/<SYMBOL>_quotes\|trades` |
| Book Recorder | the 1-second Level 2 book of the scanner names | `backtest/data/book/<date>/` |
| Quote Recorder | bid / ask every 5 seconds in every session | `backtest/data/quotes/<date>/` |
| Scan Recorder | IB scanner snapshots (IB keeps no scanner history) | `backtest/data/scans/<date>/` |
| Memory Recorder | free memory and every process over 300 MB, by minute (no IB); reported to Discord daily, kept 3 days, not backed up | `backtest/data/sysmem/<date>/` |
| Nightly fills | today's executions (IB keeps only one day) | `backtest/data/executions/` |

The Tick Recorder is limited by IB: 5 tick-by-tick requests per account and a symbol takes 2, so
it can follow 2 symbols. The data therefore grows with the number of days, not with the number of
names. IB's historical ticks cannot backfill a day (1,000 ticks per request), so a day not
recorded live is lost.

What the sizes mean (measured on SPY / QQQ, 2026-11-30):
- **Quote sizes are shares, round lots only.** Every bid / ask size is a whole number of round
  lots, and none is smaller than one. Since November 2025 the round lot depends on the price:
  100 shares up to $250, 40 up to $1,000, 10 up to $10,000, then 1, so SPY and QQQ quote in
  multiples of 40. Odd-lot orders resting at the touch aren't in the quoted size. A print at an
  unchanged bid shrinks the bid size by about the print's size or more (lower quartile 1.0x,
  median 1.1x for SPY and 1.6x for QQQ; cancels and the 40-share rounding add the rest), never by
  a hundredth of it, so the units are shares, not lots.
- **Prints include odd lots, and IB flags every one `unreported`.** In SPY's regular session
  on that day, 319k of 626k prints were odd lots (under 40 shares), all flagged `unreported`.
  They were 7% of the volume. So a reader that drops `unreported` prints also drops the odd lots.
- **The Level 2 book (Book Recorder) does show odd lots.** In the recorded books, 4% of the
  levels are smaller than a round lot and 25-33% aren't a multiple of one. An odd-lot signal has
  to come from the books, not from the tick quotes.

## Four tiers

`python -m backtest data` lists everything the platform writes, with sizes, by tier
(`backend/backtest/datasets.py` is the catalogue; a test makes every recorder have an entry, so a
new one cannot ship without a backup decision):

| Tier | Meaning | Backed up |
|---|---|---|
| `recording` | irreplaceable: IB keeps no history, or the run cannot be repeated | yes, daily |
| `recording` + `sensitive` | the same, with account data (fills, trade journals, option and pairs books) | yes, under its own prefix |
| `market` | bars and daily closes fetched from IB: re-fetchable, but hours of IB pacing; also external downloads pinned to a source (`sp500`: the point-in-time S&P 500 membership, its commit in `SOURCE.txt`), since a third-party repo can change or vanish | yes, as one archive per set |
| `derived` | backtest and research output | yes, as one archive per folder |
| `state` | pid markers, ledgers, run logs: restoring old state would confuse a live session | never |

`.env`, keys and code are never copied (git has the code).

## A tick day, from recorder to bucket

```mermaid
flowchart LR
    A["Recorder appends CSV<br/>(crash safe)"] --> B{"day closed?<br/>New York date over<br/>and files idle 5 min"}
    B -- no --> W["waits for the next run"]
    B -- yes --> C["write Parquet in chunks,<br/>re-read it against the CSV"]
    C -- "every value equal" --> D["delete the CSV,<br/>upload the .parquet"]
    C -- "any doubt" --> E["gzip the CSV,<br/>upload the .csv.gz"]
```

- **CSV while recording.** The recorder appends a line every poll, so a crash loses at most one
  torn line. Parquet cannot be appended to.
- **Closed by date, not by session hours.** Files are partitioned by New York date, so a day is
  closed once that date is over and nothing was written for 5 minutes (`ticks.is_closed`). This
  does not depend on when trading starts or stops, so it holds when the exchanges move to longer
  trading days (planned from December 2026; the platform's session calendar,
  `app/core/market_calendar.py`, still holds today's hours and needs its own update once the
  exchange and IB hours are final).
- **Parquet, lossless.** Times are stored as integer milliseconds and prices as integer
  1/10,000 units, delta-encoded; sizes are integers when they all are; text is dictionary-encoded.
  On recorded quotes this is about 0.3 of the gzipped size, where a plain float Parquet is larger
  than gzip. Dividing the integers gives the double nearest the decimal, exactly what `float()` of
  the CSV text gives. The converter writes in 64 MB chunks (bounded memory), then re-reads the
  written file against the CSV; a day that does not match exactly (a price with more than 4
  decimals, a NaN, an unparseable file) is gzipped instead. A simulated day of 3.5 million ticks
  went from 137.5 MB of CSV to 16.8 MB. pyarrow is in `requirements.txt`; without it days are gzipped.
- **Reading it.** `backtest.ticks.read(day, symbol, "quotes" | "trades")` opens a day in any form
  and returns the same rows. In pandas or DuckDB the columns are the stored integers:

```python
import pandas as pd
q = pd.read_parquet("SPY_quotes.parquet")
q["ts"] = pd.to_datetime(q.ts_ms, unit="ms", utc=True).dt.tz_convert("America/New_York")
q["bid"], q["ask"] = q.bid_c / 1e4, q.ask_c / 1e4
```

### Other analytics data: Parquet

Data that may be analysed (recordings, market bars) is being moved from CSV to Parquet; backup-only data
(saved fills, journal backups, result archives) keeps its form. `backtest/columnar.py` converts one CSV:

- column types follow the cells: integer, number or text (a number written with leading zeros, such as a
  `0930` time slot, stays text); an empty cell is null;
- the written file must read back with the CSV's values, every cell and the header, before it is kept;
  a typed file that doesn't is written again as all text, and a file that can't be a table (rows with
  more or fewer cells than the header, e.g. a vendor download with a preamble) is refused;
- it streams in blocks of 100,000 rows (bounded memory); zstd level 9, text dictionary-encoded.

On the data folders of 2026-12-06 (16,185 CSVs, 80.3 M rows, 4.54 GB) it wrote 738 MB of Parquet in 11
minutes on one core, every file matching its CSV; two raw Fama-French downloads were refused.

Reading and writing: a data file keeps its CSV name in the code (`<dir>/<name>.csv`) and is read from
`<name>.parquet` by `columnar.dict_rows`, as `csv.DictReader` rows (every value text, a number in its
canonical spelling: `102` may read back as `102.0`). Data is read from Parquet only, with one exception:
the recordings (books, quotes, scans, memory samples; `recording=True`, or any file under a folder
`backtest/datasets.py` catalogues as a recording, so a reader can't forget the flag), whose recorders append a CSV for
the day they record until the nightly conversion. Anywhere else a CSV is refused (`columnar.UnconvertedCSV`,
naming the convert command) rather than skipped, so its rows are never silently missed or overwritten: a
downloaded file such as the S&P 500 membership list is stored with
`python -c 'from backtest import columnar; columnar.convert_in_place("PATH.csv")'` first. `fetch` /
`exits fetch` write Parquet. The 2 raw Fama-French downloads (not tables) stay CSV; nothing reads them.

`python -m backtest data --parquet` converts every finished data CSV in place (`--dry-run` lists them; `tick_close.sh`
runs it every night before the S3 sync, so the recorders' finished days are stored and uploaded as Parquet):
not under a folder dated today or later, not written to for 10 minutes, not a tick day (those have
`ticks.py`); each CSV is removed only after its Parquet reads back the same. One file at a time; it waits
while free memory is under 40% and stops under 25%. A file that can't be a table stays a CSV.

```sql
select count(*), avg(ask_c - bid_c) / 100 as avg_spread_cents from read_parquet('SPY_quotes.parquet');
```

## The S3 backup

One private bucket (public access blocked, encrypted, versioned), laid out by tier at the top
level with the local folder names underneath:

```
recordings/{data,journals,results}/<name>/...   one object per file   ticks (.parquet per day), books, quotes, scans, news
sensitive/{data,journals,results}/<name>/...    one object per file   fills, trade journal, option / pairs books, reconcile tallies
sensitive/memory/...                            one object per file   Claude's memory folder (research log, register, backlog)
market/<name>.tar.gz                            one archive per set   bars and daily closes from IB
derived/<name>.tar.gz                           one archive per folder  backtest and research outputs
```

| Use | Where | How |
|---|---|---|
| Restore everything into a scratch folder | all | `scripts/restore_from_s3.sh --dest DIR --profile <admin> [--only TIER] [--dry-run]` |
| Look at or analyse one tick day | `recordings/` | `aws s3 cp s3://<bucket>/recordings/data/ticks/2026-12-01/ . --recursive` |
| Lose the disk: get everything back | all four | `aws s3 sync s3://<bucket>/recordings/ backend/backtest/` per prefix, then the archives |
| Restore a bar set or a results folder | `market/`, `derived/` | `aws s3 cp s3://<bucket>/market/scans_bars.tar.gz - \| tar xz -C backend` (paths inside are relative to `backend/`) |
| Restore the research log and register | `sensitive/memory/` | `aws s3 sync s3://<bucket>/sensitive/memory/ ~/.claude/projects/<repo path with - for />/memory/` |

Rules, each tested (`backend/backtest/offsite.py`, `python -m backtest data --sync [--dry-run] [--no-sensitive]`):

- **Finished days only.** Anything with today's date in its path is skipped, and tick CSVs never
  go up (only converted days), so a half-written file is never uploaded.
- **Archives only when changed.** `market/` and `derived/` are thousands of small text files that
  compress 5-8x; one `.tar.gz` each is rebuilt and uploaded only when its signature (file count,
  bytes, newest mtime) changes, kept in `backtest/data/.s3_archives.json`. Paths inside are
  relative to `backend/`.
- **Upload only.** No `--delete`, always `--profile $AWS_PROFILE`. The IAM user can put and list
  on the four prefixes, with no read and no delete, so a leaked key cannot expose or erase the
  data. Reads and pruning use an admin profile by hand.
- **Settings, not secrets.** `TICK_S3_BUCKET`, `AWS_PROFILE` and `AWS_REGION` in `.env`; the keys
  stay in `~/.aws/credentials` under that profile. Without the three settings the sync prints
  "skipped" and succeeds.
- **Cost.** Objects move from Standard to Glacier Instant Retrieval after 30 days (Athena and
  DuckDB can still read them) and old versions expire after 30 days. At a few hundred MB of CSV a
  tick day this is cents a month; check the S3 pricing page for your region.

After changing the tick recorder, the Parquet conversion or the sync, run
`scripts/simulate_tick_day.py` (a full simulated day, local; add `--s3 --admin-profile <admin>` to
exercise the bucket too: it uploads a few fake 2019-dated objects and deletes them again).

Check it with `scripts/verify_backup.py` (lists the bucket, reports anything a sync promises that
is missing; output is masked) and `scripts/preflight.py` (also reports the last sync's result).
`scripts/disk_report.py` shows the local data by tier and the days until the disk is full.

When it runs: `scripts/after_close.sh` runs the sync last (step 9, after `DONE.txt`, so a slow
upload never holds the day's data steps), and `scripts/tick_close.sh` (convert the closed tick
days and the other finished data CSVs, then sync) runs once a day after midnight New York time. Output lands in
`backend/backtest/results/after_close/<day>/` (`s3_sync.txt`, `ticks_close.txt`).

## Set up the bucket

`scripts/aws_bootstrap.sh --bucket NAME --region REGION --profile <admin-profile>` prints these
commands (idempotent; `--apply` runs them; it refuses the root user and never creates a key). By
hand: use an IAM user or SSO profile with admin rights (not the root account's keys) for the
setup, and a second, upload-only user for the platform. Replace the names and the region.

```bash
export B=<unique-bucket-name> R=<region>
aws s3api create-bucket --bucket $B --region $R --create-bucket-configuration LocationConstraint=$R   # omit the constraint in us-east-1
aws s3api put-public-access-block --bucket $B --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket $B --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-versioning --bucket $B --versioning-configuration Status=Enabled
aws s3api put-bucket-lifecycle-configuration --bucket $B --lifecycle-configuration '{"Rules":[{"ID":"all-tier",
  "Status":"Enabled","Filter":{"Prefix":""},"Transitions":[{"Days":30,"StorageClass":"GLACIER_IR"}],
  "NoncurrentVersionExpiration":{"NoncurrentDays":30},"AbortIncompleteMultipartUpload":{"DaysAfterInitiation":7}}]}'

aws iam create-user --user-name ibclient-uploader
aws iam put-user-policy --user-name ibclient-uploader --policy-name upload --policy-document '{
  "Version":"2012-10-17","Statement":[
   {"Effect":"Allow","Action":["s3:PutObject"],"Resource":["arn:aws:s3:::'$B'/recordings/*","arn:aws:s3:::'$B'/sensitive/*","arn:aws:s3:::'$B'/market/*","arn:aws:s3:::'$B'/derived/*"]},
   {"Effect":"Allow","Action":["s3:ListBucket"],"Resource":"arn:aws:s3:::'$B'","Condition":{"StringLike":{"s3:prefix":["recordings/*","sensitive/*","market/*","derived/*"]}}}]}'
```

Create the user's access key in your own terminal (`aws iam create-access-key`, then
`aws configure --profile ibclient-uploader`) and keep the secret out of chat logs and the repo.
Put the three settings in `.env`, then check:

```bash
cd backend && ../.venv/bin/python -m backtest data --sync --dry-run   # lists what would go up, uploads nothing
echo test > /tmp/t.txt && aws s3 cp /tmp/t.txt s3://$B/recordings/t.txt --profile ibclient-uploader   # works
aws s3 rm s3://$B/recordings/t.txt --profile ibclient-uploader                                        # must be AccessDenied
```
