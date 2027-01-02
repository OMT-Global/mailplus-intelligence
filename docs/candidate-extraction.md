# Obligation, Decision, And Event Candidate Extraction

Candidate extraction processes selected important threads only. It emits
review-needed artifacts and does not create reminders, memory entries, wiki
pages, or durable facts.

## Candidate Types

The first extractor should produce:

- obligations and follow-ups
- decisions
- deadlines
- travel events
- billing events
- legal events
- account and admin events

## Required Fields

Every candidate should include:

- candidate ID
- candidate type
- source thread key
- source message IDs
- source locators
- evidence references
- extracted text summary
- confidence
- review status
- extractor version

Review status defaults to `review_needed`.

## Processing Boundary

Ignored/noise lanes do not flow into extraction by default. Ambiguous
classification should stop at review rather than producing confident candidates.

## Non-Goals

This path must not:

- create reminders automatically
- write durable memory or wiki pages
- process suppressed noise classes
- store raw message bodies in logs or audit output

## Preview one indexed thread

After a metadata sync, use the thread key from `mpi search` with the same
existing local index. For example, with a synthetic key of `sample-thread`,
run the following commands to inspect the proposed candidates.

```bash
mpi --db ./mpi.db extract --thread sample-thread
mpi --db ./mpi.db extract --thread sample-thread --json
```

Preview opens the database read-only. Extraction uses the saved decision for
each locator and thread. Only present records with an `allow` decision and
extraction eligibility can contribute evidence. This respects operator project
labels and excludes suppressed, review-held, missing and deleted messages.
An unknown thread returns an error. A known thread without eligible messages
returns an empty list. More than 100 eligible messages exceeds the single
summary's evidence limit and fails without truncating the evidence.

The earliest eligible message by indexed timestamp and locator determines the
summary lane. The deterministic rules can also propose the first matching
obligation and the first matching event in an eligible event lane. These are
metadata-based suggestions. Keep preview output local because it includes
derived summaries and source references.

To submit the current candidates for human review, run the following command.

```bash
mpi --db ./mpi.db extract --thread sample-thread --enqueue
```

This reads the current index again and queues the set in one transaction.
Replays count identical candidates as unchanged and preserve prior decisions.
The candidate status in the output is the initial extraction status. Use
`mpi --db ./mpi.db queue inspect <artifact-id>` for the current revision and
review status. A conflict with an existing candidate's evidence or content
cancels the entire submission. Inspect that artifact before continuing.
Extraction never fetches source text, calls a model, approves or exports.
