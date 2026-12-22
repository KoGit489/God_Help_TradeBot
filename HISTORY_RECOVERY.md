# Historical recovery for paper research

The research worker indexes completed trading days into
`research/webull/history-recovery-v1.sqlite3`. It reads the original scans and
gainer and loser boards without changing those files. A poll is kept for
opening research from 09:00 through 09:32 Eastern. The sighting registry also
uses later observations. The first date for a mover board is its actual capture
date, which can fall on a weekend.

A scan in progress is hidden until the whole day has been indexed. Subsequent
changes to a source file create another version and preserve the preceding
version. The original backfill, its fixed roster and its follow-up files are
separate. Recovery data cannot authorize a trade or a promotion.

## Reading the report

The `history_recovery` section of the research report includes the following fields.

- `priority_pairs` counts distinct date, ticker and side combinations with an
  observed premarket range of at least 30% and insufficient evidence to resolve
  the range gate at any qualifying poll. The count comes from the recordings.
  For example, 35 pairs do not imply 35 days, fills or eligible trades.
- `initial_evidence`, `initial_premarket` and `initial_intraday` describe the
  archive at indexing time. Missing means zero positive-volume M5 observations
  in that session segment. Sparse means some observation times have no prints.
  The original gaps remain visible after collection.
- `priority_work` and `jobs` count request windows by status. A recorded window
  can contain only a few prints. `bars` sums stored provider versions before
  deduplication. Use the opening archive report for the recomputed coverage.
- `cohorts` counts new, frozen groups of up to 600 unseen names. Each week that
  names remain, the worker alternates directions in a stable order independent
  of subsequent returns. It keeps failed and delisted names in each cohort.
  Follow-up observations cover up to 180 calendar days after enrollment. A
  historical query before first sighting does not establish investability.

## Collection and storage

The existing paper history collector uses at most one of every four scheduled
slots for recovery. It defers to trading, reconciliation, the shortlist and
fixed-roster follow-up. It makes no recovery requests within one hour of the
open or before 30 minutes after the close on trading days. Create
`research/webull/backfill.pause` to pause remote historical requests.

Each read requests unadjusted premarket and regular-session M5 bars for at most
20 symbols and eight trading sessions. Missing inputs with observed movement
come first. Next come other opening candidates, incomplete paths, follow-up
groups and older coverage. Invalid and empty responses stay visible. Rate
limits trigger a shared cooldown and permission failures suspend recovery.
Webull requests remain within the existing 180-day M5 horizon. The scan index
can cover three years, and authorized local M5 files can extend coverage to
five years. Actual availability depends on the recordings and provider.

The database is bounded at 768 MiB. The collector reserves the final quarter
for scan repairs and recording metadata. It needs at least 2 GiB of free disk
space to write. Use a verified online backup rather than copying an open file.

```text
python -m god_help_tradebot.history_recovery --verify
python -m god_help_tradebot.history_recovery --backup <destination.sqlite3>
```

Backup opens the copy, runs SQLite integrity checks and verifies compressed
partition checksums before replacing the destination.

## Optional independent data

No additional provider account, network service or payment is enabled. To import
a licensed local JSON file, supply the expected SHA-256 of that exact file.

```text
python -m god_help_tradebot.history_recovery --provider <batch.json> --sha256 <expected-digest>
```

Each batch is limited to 8 MiB and 50,000 records. The top-level fields are
`provider`, `version`, `retrieved_at`, `authorized` set to true and `records`.
Each provider and version must identify one immutable file. Corrections use a
new version. A failed import rolls back the batch. The operator must verify
the license and authenticity independently.

Every record requires `kind`, `symbol`, `permanent_id` and `available_at`.
Use timezone-aware ISO timestamps and the same stable security identifier
across sources. All source availability times must precede or equal the
retrieval time. Synthetic, inferred and partial inputs are excluded.

| Kind | Additional fields |
| --- | --- |
| `listing` | `listed_at`, optional exclusive `delisted_at`, optional `issuer_id` and `event_id` |
| `action` | `effective_at`, `type` of split, dividend, merger, rename or spinoff. Splits require `ratio` in new shares per old share |
| `halt` | `start` and optional exclusive `end` |
| `M5` | Eastern `day` as YYYY-MM-DD, `adjustment` set to unadjusted, `sessions` equal to ["PRE","RTH"] and `ohlcv` |

An OHLCV row is an array of integer bar-start Unix seconds followed by open,
high, low, close and volume. Rows must be ordered, on five-minute boundaries
and within the specified exchange day. For an M5 partition, `available_at`
must be at or after that session's close.

The research reader uses listings and actions published by 04:00 Eastern.
It clips trailing history at a new listing, converts earlier split prices and
volumes to same-day units, and excludes ambiguous identities or unresolved
changes. Dividends leave actual trade prices unchanged. Halts apply only
after their reported availability. Independent bars need an active matching
security ID. Identical overlapping observations count once. Disagreeing
observations at a timestamp are omitted. Unknown listing or halt coverage
remains unknown. This evidence cannot establish live availability, borrow
or fill quality.
