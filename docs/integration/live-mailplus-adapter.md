# Live MailPlus Adapter Contract

The first supported transport is credential-gated IMAPS. `mpi sync run` opens
the configured mailbox read-only, records UIDVALIDITY plus the last processed
UID, and requests headers and flags only. It never requests RFC822 bodies, MIME
parts, or attachment payloads during metadata sync. Automated adapter tests
exercise the same boundary through an injected fake IMAP client; real connections
remain an explicit operator action and are not part of CI.

Fake-server coverage does not establish real MailPlus integration or production
verification.

## Bounded catch-up and recovery

`mpi sync run` fetches one page by default. Set `--max-pages` from 1 through 10
to bound the number of requests to the adapter. Each page opens a new read-only
session and uses the preceding page’s cursor. Each successful page commits its
metadata and checkpoint together. The first short or empty page ends the run.
A full final page can require another invocation to confirm exhaustion.

For an approved live session, use a persistent `--db` path. The following example
previews up to three pages and then inspects the previously committed checkpoint.
Even a dry run contacts the mailbox.

```bash live-manual
mpi sync run --db mailplus.db --max-pages 3 --dry-run --json
mpi sync checkpoint --db mailplus.db --source imap:INBOX
```

To resume, pass the saved cursor for the same account and mailbox explicitly,
for example `--cursor 'uidvalidity:42;uid:123'`. Omitting it starts from the
beginning. The CLI never loads a starting checkpoint automatically.

Text and JSON results include aggregate counts and these progress fields.

| Field | Meaning |
| --- | --- |
| `pages` | Successfully processed pages, including an empty end page |
| `stop_reason` | `page_limit` or `exhausted` on success. Multi-page errors report `invalid_cursor`, `authentication_failed`, `malformed_metadata`, `fetch_failed` or `batch_failed` and exit nonzero. |
| `cursor` | Last successfully processed page, including preview progress |
| `fetched_cursor` | Last validated fetch, which may have failed during indexing |
| `committed_cursor` | Last checkpoint persisted by this invocation. Empty for previews, in-memory databases or failure before the first commit. |

Use only a committed checkpoint to resume after a failure. If UIDVALIDITY
changed, stop and verify the mailbox before explicitly restarting. A rejected
page contributes rejected and failed counts only. Earlier pages remain committed.
Dry runs report planned counts and leave the index and checkpoint unchanged.

## Expected Configuration

`src/mailplus_intelligence/live_adapter.py` reads these environment variables:

| Variable | Required | Purpose |
| --- | --- | --- |
| `MAILPLUS_HOST` | yes | IMAPS host |
| `MAILPLUS_USER` | yes | Mailbox identity |
| `MAILPLUS_TOKEN` | yes | Password or app password accepted by IMAP LOGIN |
| `MAILPLUS_MAILBOX` | no | Mailbox/folder root, default `INBOX` |
| `MAILPLUS_PAGE_SIZE` | no | Batch size, default `50` |
| `MAILPLUS_PORT` | no | TLS port, default `993` |

Missing required values raise `LiveAdapterNotConfigured`; fixture-mode tests
should continue to treat that as a gated state, not a failure.

The runtime reads the invoking process environment only. It does not load
dotenv or other configuration files. `.env.example` documents canonical names,
but operators must export or process-inject values explicitly.

## SyncBatch Shape

Live ingestion must return the same `SyncBatch` shape as fixture ingestion:

- `source_name`: stable source identifier `imap:<mailbox>`
- `cursor`: checkpoint to commit after this batch succeeds
- `messages`: tuple of metadata-only message dictionaries

The adapter function may accept the prior checkpoint as an input parameter, but
`SyncBatch` has no `next_cursor` field. Its `cursor` value is the next checkpoint
that `run_sync_batch()` records only after the batch succeeds.

Each returned message includes message ID, references/in-reply-to headers when
present, sender/recipients, subject, sent date, flags, and source
account/mailbox/folder/UID locator fields. The current IMAPS adapter emits empty
labels and attachment metadata lists; it does not discover attachments. Raw
message bodies are excluded.

## Read-only IMAP Boundary

```python
from mailplus_intelligence.live_adapter import fetch_batch, load_live_config
from mailplus_intelligence.sync import run_sync_batch

config = load_live_config()
batch = fetch_batch(config, cursor="uidvalidity:42;uid:123")
result = run_sync_batch(connection, batch, dry_run=True)
```

The persisted cursor is `uidvalidity:<value>;uid:<last UID>`. A UIDVALIDITY
change fails closed and requires an explicit operator restart; it cannot be
mistaken for a normal pagination cursor. Authentication, malformed metadata,
and backend-unavailable paths are typed failures and never echo credentials.
