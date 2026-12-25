# Index Query Contract

The foundation recall API operates on metadata only. Query results should return
matching messages, thread context, and MailPlus or fixture locators without
requiring raw body duplication.

## Query Inputs

The first contract should support:

- sender email or domain
- recipient email or domain
- subject keyword
- sent date range
- mailbox or folder path
- label or flag
- attachment presence
- thread ID or thread key
- opaque result cursor for stable pagination

Inputs should be composable where practical, for example sender plus date range
or folder plus attachment presence.

## Search by ingestion decision

For a file-backed index, `mpi search` opens an existing database read-only.
Each invocation reads one snapshot, including the labels and participants
associated with each result. A new page starts a new snapshot. Search does
not create or migrate the index. SQLite may still use WAL sidecars. A missing
index or unavailable query schema is an error, not an empty result.

Use `--explain` to see why sync selected a message for extraction, held it
for review or suppressed it. For example, a project label can override a
noise classification. These commands read the stored decision for each
locator without running the classifier or contacting MailPlus.

```bash
mpi --db ./mpi.db search --lane project --suppression allow --source-state present --explain
mpi --db ./mpi.db search --suppression suppress --explain --json
```

Combine any of the following exact filters with existing metadata filters.
They apply before pagination. Keep the same filters when passing `--cursor`.

| Option | Accepted values |
| --- | --- |
| `--lane` | `vip`, `legal`, `travel`, `financial`, `project`, `admin`, `ignore_noise`, `review_needed` |
| `--suppression` | `allow`, `suppress`, `review_needed` |
| `--source-state` | `present`, `missing`, `deleted` |

Sync currently records `present`. The other states match only if already
recorded. Absence from a sync page never implies deletion. Extraction
eligibility describes the decision made at ingestion.

With `--explain --json`, each row adds an `ingest_decision` object containing
`lane`, `thread_confidence`, `suppression_action`, `extraction_eligible`,
`source_state` and a list of distinct known `reason_codes`. Unrecognized
lanes display as `unknown`. A message without a decision has a null explanation
and matches none of these three filters. Without `--explain` the result shape
is unchanged.

Search includes at most one distinct personal rule code per decision. If a
stored row contains conflicting rule IDs, search omits those IDs rather than
attributing the decision to one of them. Known built-in reasons still appear.

## Result Shape

Each result should include:

- message ID
- thread key
- subject
- sent timestamp
- sender and recipients
- mailbox and folder path
- labels and flags
- attachment metadata summary
- locator fields or explicit missing-locator status

Results must not include raw message bodies.

## Pagination And History

Results sort by descending sent timestamp and then locator export ID. The
returned cursor is the exact pair required to continue after the final row;
callers must reject malformed cursors rather than silently restarting a query.

`mpi history <address-or-domain>` applies correspondent matching across sender,
recipient, and CC roles, then presents the same metadata-only rows in
chronological order with their thread key and locator.

## Error Cases

The query layer should distinguish:

- invalid query input
- no matches
- missing locator
- ambiguous thread
- index schema unavailable

Missing locators should not remove metadata results; they should be visible for
operator review.

## Test Coverage

Offline tests should demonstrate sender, recipient, subject, date range, folder,
label, attachment, and thread lookup against synthetic fixture records.
