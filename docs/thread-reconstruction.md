# Thread Reconstruction Rules

Fixture thread reconstruction uses deterministic evidence in this order:

1. exact duplicate `message_id` records
2. `references` links to known message IDs
3. `in_reply_to` links to known message IDs
4. conservative normalized-subject fallback for reply/forward prefixes

Malformed optional headers do not block indexing, but they lower confidence and
are surfaced for review. Subject fallback is medium confidence because repeated
subjects can be unrelated. Exact header links and duplicate source IDs are high
confidence when locators remain distinct.

Live MailPlus threading remains a future source-specific override. Fixture
threading must stay deterministic so regression tests can explain every grouped
message.

## Incremental conversation repair

Indexed sync follows direct replies and the nearest known reference across pages and
folders of the same account. A matching subject alone never joins indexed
messages. Copies with the same Message-ID retain separate locators. A cycle,
conflicting parents, or disagreement between the direct parent and the last
reference holds the affected message for review and disables extraction.

To repair previously split conversations, replay a metadata page containing
either endpoint of a stored reply link. For example, replay the fixture set
and inspect its project thread with these commands.

```bash
mpi --db ./mpi.db seed --from-fixtures fixtures/mailplus_metadata
mpi --db ./mpi.db search --thread thread-a --json
mpi --db ./mpi.db thread thread-a
```

Sync reconciles the affected membership and saved decisions within the same
transaction as the checkpoint. Generated keys follow the account and root
Message-ID, so a late parent can change a key. Search and thread inspection
resolve a retired reviewed key when its preserved message IDs and locators
identify one current conversation. Use the current key from search for
indexed extraction. For an unreviewed or ambiguous retired key, search by
correspondent and inspect the source locators. Immutable artifacts and their
review history keep the original key.
