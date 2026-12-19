# Prepare a contact brief

Use an existing local index before a conversation.

```bash
mpi --db ./mpi.db contact brief sam@example.test
mpi --db ./mpi.db contact brief sam@example.test --alias s@example.test \
  --me operator@example.test --date-from 2026-05-01 --date-to 2026-05-31 --limit 5 --json
```

Matching uses whole addresses across From, To, CC and BCC. Case and display
names are ignored. Punctuation is literal. Repeat `--alias` for known addresses
of the same person. Repeat `--me` to specify your addresses, overriding the
indexed account address. Direction requires a sender and a recipient on opposite
sides. A shared recipient list alone leaves direction unknown.

Dates are inclusive UTC days. Counts and first and last contact cover the
entire window. Mailbox copies sharing an account and Message-ID count once.
Conversation counts use current indexed thread keys and may reflect fragmented
sync pages. Unavailable messages and timestamps without a zone are excluded.
The index may be incomplete. No relationship or obligation is inferred.

The timeline and reviewed list each show up to 10 entries by default (1–100).
Inspect a thread using `mpi --db ./mpi.db thread <thread-key>` or a decision
using `mpi --db ./mpi.db queue inspect <artifact-id>`. Only approved or corrected
thread summaries and decisions with matching review history appear. Every
source locator and message ID must resolve to matching correspondence in this
window. Evidence references must be those locators, IDs or the subject field.
Unsupported references and mixed threads with unrelated evidence are omitted.

This command opens SQLite read-only, using ordinary WAL coordination.
It creates no profile and contacts no external services. Keep the output private.
