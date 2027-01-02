# Daily briefing

Use an existing local metadata index to compare activity on one calendar day
with work still open now. The command runs on demand and prints to stdout.
It opens the database read-only and never delivers a digest or schedules work.

```bash
mpi --db ./mpi.db brief --date 2026-03-08 --timezone America/Chicago
mpi --db ./mpi.db brief --date 2026-03-08 --timezone America/Chicago --self me@example.test --limit 5 --json
```

## Activity during the selected day

The window starts at local midnight and ends just before the next local
midnight. UTC offsets can change across daylight saving transitions. Mail
counts use first index time per account and Message-ID. A copy added later
or a replay does not count again. A late import was sent before the selected
day. Lane and thread counts use the first copy's stored ingestion decision,
excluding suppressed messages and rows without a decision. Candidate counts
use queue entry time. Each review event counts at its own decision time.

## Work still outstanding

The current section uses the clock at report time, even for a past day. Inspect
pending candidates with `mpi queue list`. With the commitments feature installed,
confirmed work includes active obligations and the due list includes overdue
items and the next seven days. Inspect one with `mpi queue inspect <id>`.
For suggested replies install the follow-ups feature and supply `--self` once
per address or alias. Inspect the list using `mpi followups --self me@example.test`.
An unavailable section appears as `null` in JSON. The default display limit is
10 entries per list, adjustable from 1 to 100. Totals cover all matching items.

Check coverage before relying on a quiet day. Missing IMAP checkpoints,
incomplete Inbox and Sent coverage, timestamps in the future and checkpoints
older than 24 hours all carry warnings. Sent Items and Sent Mail also qualify.
A recent checkpoint alone cannot establish complete mailbox history.
