# Resume a read-only IMAP sync

Use one local database per account and server. Each mailbox has an independent
checkpoint. The first successful page binds the server, port and username by
their local digest, alongside the mailbox name, UIDVALIDITY and progress.
Rotating a credential does not change this binding. Protect the database as
private metadata even though the binding omits credentials.

## First sync and restart

Only run these commands with approved mailbox access and the
[IMAP configuration](integration/live-mailplus-adapter.md). Even a dry run
contacts the server. Use a new file for the first sync.

```bash live-manual
mpi sync run --db mailplus.db --max-pages 3
mpi sync run --db mailplus.db --resume --max-pages 3 --dry-run --json
mpi sync run --db mailplus.db --resume --max-pages 3
```

Each accepted page commits its index, checkpoint and binding in one transaction.
After a partial failure, retry with `--resume` on the same database and mailbox.
If another invocation committed while this one was fetching, the stale page
fails before it can replace indexed data. Retry with `--resume` after the other
run has finished. A preview never advances the checkpoint.

Use `--resume` only after that mailbox has completed its first sync. To add
another mailbox such as Sent on the same account, configure that mailbox and
start its first sync without `--resume`. The summary uses the generic source
`imap` to avoid displaying the configured mailbox.

## Replay and legacy indexes

Omit both start options to replay from the beginning, or pass a known cursor
for this mailbox, for example `--cursor 'uidvalidity:42;uid:10'`. Never combine
`--cursor` with `--resume`. A manual starting cursor can skip older messages.
Replaying older pages can refresh metadata but cannot rewind saved progress.
The output's `cursor` describes replay progress and `committed_cursor` describes
the persistent checkpoint.

When the account or server differs, verify the configuration. If the source
has changed, UIDVALIDITY has reset, or the old index lacks a verifiable binding,
preserve the old file and its reviews. Start a full sync with a new database
path and neither start option. Never copy a legacy cursor into the new index
or edit a binding to force a match.
