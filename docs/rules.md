# Personal classification rules

Keep the JSON file local and private, outside the repository. Give each rule
a unique numeric ID. Use a new version when editing the set. Both IDs and the
version range from 1 to 999999. Files are limited to 64 KiB.

```json
{
  "version": 7,
  "rules": [
    {"id": 1, "match": "sender", "value": "person@example.test", "lane": "vip"},
    {"id": 2, "match": "domain", "value": "example.test", "lane": "project"},
    {"id": 3, "match": "label", "value": "Atlas", "lane": "project"}
  ]
}
```

## Preview before enabling

```bash
mpi --db ./mpi.db rules preview --file ~/mpi-rules.json --folder Inbox --limit 5 --json
```

Preview reads present messages with stored decisions. Omit `--folder` to
include all folders. Counts cover every match in the selected slice. The
sample uses local message row numbers and rule codes only. The sample limit
is 1–100 and defaults to 10. Preview projects how these messages would be
classified as new arrivals and leaves the index untouched.

## Enable for a single run

```bash fixture-smoke
MPI_RULES_FILE=~/mpi-rules.json mpi --db ./example.db seed --from-fixtures fixtures/mailplus_metadata
mpi --db ./example.db search --lane vip --explain
```

The same process variable enables rules for a subsequent authorized sync.
Omit or unset it to disable rules for new mail. A configuration change alone
never reclassifies existing locators. The saved explanation includes the
version and rule ID, for example `personal:v7:r1`. The fixture seed command
retains its separate fixture extraction path.

Suppression, explicit review holds, noise classifications and existing project
overrides take precedence. For remaining mail an exact sender wins over a
project label, followed by an exact domain. Matching ignores case. A domain
excludes subdomains. Label rules always select project, with the first matching
label alphabetically used for attribution. Duplicate IDs, duplicate normalized
matches and unknown fields invalidate the file. A matching rule can make an
otherwise unclassified message eligible for candidate extraction. It never
approves a claim or changes previous review evidence.
