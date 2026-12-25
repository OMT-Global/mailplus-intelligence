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

Omit `--folder` to include all folders. Preview skips messages marked
missing or deleted. Of the remaining messages in the selected folders,
`excluded` counts each message without a saved decision or without exactly
one sender once, even if both problems apply. Those messages do not
contribute to `total`, transitions, eligibility changes or samples.
The sample uses local message row numbers and rule codes only. The sample limit
is 1–100 and defaults to 10. Preview projects how these messages would be
classified as new arrivals and leaves the index untouched.

Preview, seed and sync run report whether rules are enabled and, when
enabled, the version and rule count. JSON includes a `rules` object with
`enabled`, `version` and `count`. Disabled rules use a null version;
an enabled empty file retains its version. Each command validates its own
snapshot before opening the database or fetching messages. Later file or
environment changes apply only to the next command. This does not pin the
file across separate preview and sync commands; compare their versions and
always increment the version after editing.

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

If a batch repeats a locator, its last record determines the stored message
and its decision. Only a decision saved before the batch counts as prior
history. Every record still contributes to sync counts and locator history.

An existing locator without a saved decision is not a new arrival. Replaying
it uses ordinary classification, not a new personal rule. When the sender
or label set changes, replay keeps an old personal override only if the
same rule version, ID and lane still match and the baseline reasons agree.
Otherwise it falls back to ordinary classification. This can drop an override
after an unrelated label edit if the original rules are unavailable. A replay
does not substitute a different personal rule or rewrite review evidence.

Suppression, explicit review holds, noise classifications and existing project
overrides take precedence. For remaining mail an exact sender wins over a
project label, followed by an exact domain. Matching ignores case. A domain
excludes subdomains. Label rules always select project, with the first matching
label alphabetically used for attribution. Duplicate IDs, duplicate normalized
matches and unknown fields invalidate the file. A matching rule can make an
otherwise unclassified message eligible for candidate extraction. It never
approves a claim or changes previous review evidence.

For new mail that passes the safeguards above, personal matches take
precedence over the subject/sender classifier, not just unclassified mail.
For example, a VIP sender rule can replace a legal or financial lane.
A project label rule can replace a classifier VIP lane and gets credit
before a matching domain rule. A domain rule alone can also replace VIP.
A subject containing “project” is not an explicit operator project label.
The saved reasons retain the classifier result and the winning personal
rule code. Review the lane transitions even when `eligibility_changes` is
zero: both the original and the proposed lane can allow extraction.

Disabling rules is not retroactive. Unchanged messages can retain a saved
personal lane and extraction eligibility. Preview is a projection, not a
command to revoke earlier decisions.
