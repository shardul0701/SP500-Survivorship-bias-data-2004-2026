# SP500-Survivorship-bias-data-2004-2026

Point-in-time S&P 500 constituent data from 2004 to 2026, in canonical YAML format.
Designed for survivorship-bias-free backtesting of US equity strategies.

## What this is

Each year has a YAML file under `src/sp500_ticker_history/` recording:
- The exact list of S&P 500 members on January 1 of that year
- Every date within the year where membership changed (additions and removals)

This allows you to reconstruct the exact S&P 500 universe on any date, including
tickers that were later removed — eliminating survivorship bias.

**Data coverage:** YAML membership covers 2004 through June 2026. Historical data begins
with the consolidated community dataset, while post-2019 changes are reconciled against
official S&P Global announcements. Verified changes are current through June 2, 2026,
with the announced June 22, 2026 rebalance stored as pending.

## Usage

### Get the S&P 500 universe as of any date

```python
from scripts.build_universe import get_universe_as_of

tickers = get_universe_as_of("2015-06-01")
# Returns sorted list like ['A', 'AAL', 'AAPL', ...]
print(f"S&P 500 on 2015-06-01: {len(tickers)} members")
```

### Get all tickers ever in the index

```python
from scripts.build_universe import get_all_historical_tickers

all_time = get_all_historical_tickers()
print(f"Total unique tickers 2004-2026: {len(all_time)}")
```

### Command-line lookup

```bash
python scripts/build_universe.py 2015-06-01
python scripts/build_universe.py --all
```

## Validate the dataset

```bash
python scripts/validate_yaml.py
```

Checks: YAML parses correctly, no duplicate tickers, member counts in valid range
(450-560), year-to-year continuity, no empty change entries.

## Official-source refresh

The repository includes a fail-closed weekday refresh. It checks official S&P Global/S&P DJI
sources, compares the YAML with the index's current holdings (SPY's daily holdings file),
raises GitHub issues when they disagree, keeps raw evidence and audit reports, and opens a
pull request for review:

```bash
python scripts/fetch_official_sp500_announcements.py
python scripts/update_membership_yaml.py --index sp500 --dry-run
python scripts/validate_membership.py --index sp500
python scripts/audit_membership_update.py
python scripts/check_live_constituents.py --index sp500
python scripts/check_freshness.py --index sp500
```

For a bounded historical audit:

```bash
python scripts/fetch_official_sp500_announcements.py --history-start 2018-11-01
python scripts/reconcile_official_sp500_history.py --start-year 2019 --end-year 2026
```

**Two official channels.** `press.spglobal.com` refuses GitHub-hosted runners (HTTP 403,
Cloudflare, since December 2026), so the registry also reads S&P DJI's own releases from its
PR Newswire channel (`prnewswire.com/news/s%26p-dow-jones-indices/`), which serves them. A
newswire release counts only if it states `SOURCE S&P Dow Jones Indices`; anything else goes
to manual review. If every official channel refuses but the live check passes, freshness
stays `high` with `verification: live_check_only` (changes are then caught when they take
effect, not when announced); any other failure still fails the run.

See `MERGE_OR_REFRESH_SPEC.md` for source registration, validation, correction mode, ticker
renames, the live check, alerts, year-file housekeeping, and the pull-request workflow.

## Run the membership audit

```bash
python scripts/audit_membership.py
```

Prints and saves to `audit/audit_report.txt`:
- Jan 1 member count per year
- Total additions/removals per year
- Top 5 largest single-day changes
- Total unique tickers ever in the index

## Regenerate YAML from source

```bash
python scripts/convert_from_fja05680.py
```

Reads `source_raw/S&P 500 Historical Components & Changes.csv` and writes all 23
YAML files to `src/sp500_ticker_history/`.

## YAML format

```yaml
year: 2010

tickers_on_Jan_1:
  - A
  - AAPL
  - ABT
  ...

changes:

  '2010-03-15':
    difference:
      - GGP
    union:
      - FLIR
```

- `tickers_on_Jan_1`: S&P 500 membership on the last trading day of the prior year
- `changes`: dates where membership changed; `difference` = removed, `union` = added
- All ticker lists are sorted alphabetically

## Data source

Original data from [fja05680/sp500](https://github.com/fja05680/sp500) (MIT License).
See `licenses/fja05680_sp500_LICENSE` and `source_notes.json` for details.

## License

MIT, see [`LICENSE`](LICENSE). It covers this repository's own work: the YAML
history, the 2019+ reconciliation against official S&P announcements, the
metadata, scripts and tests. The base data keeps its own MIT notice in
`licenses/fja05680_sp500_LICENSE`, which must travel with any copy.

## Ticker renames

A rename is recorded as a same-day change that drops the old ticker and adds
the new one, with an `evidence_note` that reads `... from OLD to NEW ...`.
Readers that follow a security across renames (for example SignalDeck's
`refresh_sp500_membership.py`) look for that phrase, so every rename must
carry it. Without it, a rename reads as one company leaving the index and
another joining. Before 2019 the base data already lists each company under
its later ticker for its whole history, so those years have no rename
entries.

## Directory structure

```
SP500-Survivorship-bias-data-2004-2026/
├── src/sp500_ticker_history/     # 23 YAML files (one per year)
├── scripts/
│   ├── convert_from_fja05680.py  # Regenerate YAML from source CSV
│   ├── build_universe.py         # Point-in-time universe API
│   ├── validate_yaml.py          # Dataset validation
│   └── audit_membership.py       # Membership audit report
├── source_raw/                   # Original source CSV
├── audit/                        # Audit output (git-ignored)
├── licenses/                     # Data license attribution
├── source_notes.json             # Provenance metadata
└── requirements.txt              # pyyaml, pandas
```
