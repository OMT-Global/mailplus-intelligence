# Review possible follow-ups

Use a single-account index with recent Inbox and Sent syncs. Supply each of
your addresses, including aliases you use to send or receive replies.

```bash
mpi --db ./mpi.db followups --self me@example.test --self alias@example.test
mpi --db ./mpi.db followups --self me@example.test --as-of 2026-01-05T12:00:00Z --min-age-hours 48 --limit 10 --json
```

**Incoming** suggests threads where the latest direct message went to you.
**Outgoing** suggests threads where you sent it. Check the original conversation
before acting. These are suggestions only. The command reads the local index and
never creates tasks, records commitments, sends mail or contacts MailPlus.

The default minimum age is 24 hours. The comparison uses UTC instants and
includes the threshold. Supply a timestamp with an explicit offset for a
repeatable cutoff. This filters the current index by sent time and cannot
recreate previous database contents. The oldest conversations come first,
then thread key. The limit applies to each section (default 20, range 1–200).
JSON totals count all suggestions before the limit.

## Evidence and limitations

- A successful `imap:INBOX` checkpoint and one for `Sent`, `Sent Items` or
  `Sent Mail` are required, ignoring case. Missing coverage and multiple
  accounts withhold suggestions. Custom folder names may need explicit
  mapping in a future version. Checkpoints older than 24 hours are stale.
  Even fresh checkpoints may represent only part of a mailbox.
- The command uses stored thread membership and matching present, allowed
  ingest decisions. Check cross-page reconciliation (#214) before relying on
  links between folders. Uncertain links, missing decisions, groups and tied
  timestamps warrant manual inspection. Locator order breaks ties.
- Addresses match exactly after trimming and case folding. Only one direct
  recipient qualifies. Self-mail, CC-only traffic, duplicate Message-IDs,
  noise and common automated replies are excluded. Automatic response
  detection is heuristic. Messages with additional copied recipients carry
  a warning.
- Output includes age, direction, a reason and local references. Use
  `mpi --db ./mpi.db thread THREAD_KEY` for a standard thread key. Unusual
  references containing sensitive characters or exceeding 128 characters
  appear as opaque hashes for comparison only.
