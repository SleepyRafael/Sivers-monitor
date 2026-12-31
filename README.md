# Sivers Semiconductors monitor

Zero-cost GitHub Actions monitor for Sivers Semiconductors AB (`SIVE.ST` / Gettex `2DG`, ISIN `SE0003917798`). Four independent Python modules poll public sources, store deltas in [`state.json`](state.json), and send short Telegram alerts.

Public-repository GitHub Actions minutes are free. Schedules use `Europe/London`.

## Five clicks to go live

1. Click **Fork** at the top right of this repository and create the fork under your account.
2. Click **Settings**, then **Secrets and variables**, then **Actions**.
3. Click **New repository secret** and add these three secrets, one at a time:
   - `TELEGRAM_BOT_TOKEN` — bot token from BotFather
   - `TELEGRAM_CHAT_ID` — your chat or channel id
   - `SEC_USER_AGENT` — `YourName your-email@domain.com` (SEC requires this header)
4. Click **Actions**, then **I understand my workflows, go ahead and enable them**.
5. Click **Test all modules**, then **Run workflow**. Telegram should receive one summary covering all four modules.

Scheduled jobs run from the default branch (`main`). After the first merge, keep Actions enabled.

If this repository is already yours, skip the fork in step 1 and start at **Settings**.

## Modules

| Module | What it watches | When it runs (UK) |
| --- | --- | --- |
| [`fi_shorts.py`](fi_shorts.py) | FI short register: total Sum percent and every named holder `> 0.5%` | Weekdays 15:30 and 18:30 |
| [`sec_edgar.py`](sec_edgar.py) | CIK `0002157475` submissions and EDGAR full-text search for new F-1, 20-F, 6-K, F-6 / F-6EF, and ETF filings | Daily 22:15 |
| [`tape_gate.py`](tape_gate.py) | `SIVE.ST`, `SOXX`, `EURSEK=X`, `GBPEUR=X`; implied 2DG EUR = `SIVE.ST / EURSEK`; RS = `SIVE.ST / SOXX * 100` | Weekdays every 30 min, 07:30–16:45; EOD 16:40 |
| [`pr_wire.py`](pr_wire.py) | PR Newswire RSS, GlobeNewswire search, and Cision company RSS backup for unseen Sivers release URLs | Weekdays every 30 min, 07:00–22:00 |

Intraday tape alerts fire only when implied 2DG **crosses**:

- `<= €1.12` Technical Watch
- `<= €1.02` Price Gate
- `<= €0.95` Quant Flush
- `> €1.32` Tranche 1 Ceiling

The 16:40 UK job sends the daily summary and appends a row to [`history.csv`](history.csv): SIVE.ST close, implied 2DG EUR, volume vs 20-day average, RS vs the 8.31 floor.

The first live run of each module seeds `state.json` and does not dump history to Telegram. Later runs alert only on changes.

## Local test

```bash
python3 -m pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=...
export TELEGRAM_CHAT_ID=...
export SEC_USER_AGENT="YourName your-email@domain.com"
python3 monitor.py --test
```

`--test` fetches all four modules and sends **one** Telegram summary. It does not write live deltas. Without Telegram secrets, the summary is printed only.

Each module also accepts `--test` on its own:

```bash
python3 fi_shorts.py --test
python3 sec_edgar.py --test
python3 tape_gate.py --test
python3 pr_wire.py --test
```

## Notes

- Network timeouts are logged; a failed fetch does not crash the workflow.
- FI HTML is tried first, then the official ODS short-register files.
- Yahoo quotes use `yfinance`, then the public chart endpoints on `query2` / `query1`.
- SEC requests always send `SEC_USER_AGENT`. A missing secret skips that module instead of calling EDGAR anonymously.
- GitHub disables scheduled workflows in a public repo after 60 days with no activity. The state commits from these jobs count as activity.
