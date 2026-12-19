# MailPlus Intelligence

MailPlus Intelligence is the intelligence layer for email, not the canonical mail warehouse.

## Core model

- **Canonical raw store:** the operator's MailPlus deployment
- **Structured recall layer:** metadata + thread index
- **Semantic layer:** selected high-value summaries, entities, obligations, and events
- **Durable memory surfaces:** wiki, `memory/`, `MEMORY.md`, and approved reminders/tasks

The system should **reference raw mail** from MailPlus rather than duplicating raw mail into long-term memory surfaces.

See [privacy, secrets, and redaction boundaries](docs/privacy-redaction-boundaries.md) for the raw-mail, metadata, cache, semantic-output, and durable-memory rules.

## Architecture

The canonical-store boundary is documented in
[`docs/architecture/canonical-store-boundary.md`](docs/architecture/canonical-store-boundary.md).
That document is the implementation guardrail for keeping MailPlus as the raw
archive while this repo stores only structured metadata and reviewed derived
intelligence.

### 1. Canonical archive: MailPlus

MailPlus remains the source of truth for:

- raw message storage
- attachments
- threading truth
- retention/compliance/history

### 2. Email index layer

The index layer should cover all mail metadata needed for fast retrieval and thread reconstruction, including:

- `message-id`
- `thread-id`
- `from` / `to` / `cc`
- `subject`
- `date`
- mailbox / folder / labels
- attachment flags
- normalized thread relationships
- MailPlus locator information when available

This layer exists for:

- fast filtering
- thread reconstruction
- dedupe
- source discovery such as “find all mail from X about Y”

### 3. Semantic extraction layer

Only selected, high-value mail should be promoted into derived intelligence such as:

- thread summaries
- people/company relationship summaries
- commitments / obligations
- decisions made in email
- travel / billing / legal / account events
- project correspondence summaries

Those distilled outputs can then feed:

- wiki pages
- `memory/`
- `MEMORY.md`
- future entity/concept pages
- reminders/tasks when explicitly approved

## What's in v0.1

### Working end-to-end

v0.1 is a fixture-mode release. It supports metadata fixture sync, SQLite
schema bootstrap, deterministic thread reconstruction, lane classification,
noise suppression, deterministic semantic extraction, LLM extraction when the
optional `llm` extra and API key are configured, promotion queue review,
dry-run exporters, scheduler locks, CLI inspection, and `mpi doctor`.

### Read-only IMAPS ingestion

`mpi sync run` reads headers and flags from a credential-gated mailbox selected
read-only. It fetches one page by default. Use `--max-pages 3` for up to three
pages, each with its own atomic checkpoint. Resume a later invocation by passing
the saved checkpoint explicitly with `--cursor`.
Existing fake-server tests cover the adapter boundary, including UIDVALIDITY
invalidation and authentication failure. Real MailPlus integration and
production operation remain unverified. See [the live MailPlus adapter guide](docs/integration/live-mailplus-adapter.md)
for configuration and the implemented contract from [issue #106](https://github.com/OMT-Global/mailplus-intelligence/issues/106).

### Deferred integrations

- Production export to wiki, `memory/`, or reminders is dry-run only. The
  future live export contract is documented in [the live export guide](docs/integration/live-export.md)
  and deferred by the roadmap in [issue #98](https://github.com/OMT-Global/mailplus-intelligence/issues/98).

## What should not go into memory

Avoid dumping:

- all raw email bodies
- newsletters, marketing, and promotions
- bulk notifications
- automated logs
- repetitive receipts unless categorized
- attachment binaries

That would poison recall quality and blur the canonical/archive boundary.

## Recommended starting point

This repo is targeting the **medium** architecture first:

- full metadata/thread index
- incremental sync
- selective semantic extraction
- wiki/entity promotion
- raw email remains only in MailPlus

This gives high value without memory bloat or premature overbuilding.

Start with the [fixture-mode quickstart](docs/quickstart.md) to seed a local
database, search fixture metadata, review extraction candidates, and run a
dry-run export without live MailPlus credentials.

## Runtime baseline

M0 uses a Python 3.12 package with SQLite-friendly local foundations.

Python is the initial runtime because indexing, classification, and extraction work will be data-heavy and benefits from the Python ecosystem. SQLite is the initial storage foundation for local metadata/thread indexing before any live MailPlus, DSM, or NAS access is introduced.

Local setup:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Run the fast unit-test baseline:

```bash
bash scripts/ci/run-fast-checks.sh
```

## Read-only alpha goals

The read-only alpha should support practical operator questions like:

- What’s my history with this person?
- Did I already commit to this?
- What admin, travel, financial, or legal follow-ups are pending?

## Roadmap status

The v0.1 public-release blockers are tracked with the
[`release-v0.1` label](https://github.com/OMT-Global/mailplus-intelligence/issues?q=is%3Aissue+is%3Aopen+label%3Arelease-v0.1).
Live integration and its dependency order are tracked in
[issue #98](https://github.com/OMT-Global/mailplus-intelligence/issues/98).

Primary epics include:

- architecture boundary and canonical-store model
- metadata/thread indexing
- incremental sync/export
- search and on-demand raw fetch
- classification lanes
- semantic extraction
- memory/wiki promotion
- read-only single-account delivery

Release history is tracked in [CHANGELOG.md](CHANGELOG.md), and versioning
policy is documented in [docs/versioning.md](docs/versioning.md).

## Agent execution

- [Agent execution playbook](docs/agent-execution/playbook.md)

## Operating rule

**MailPlus stores the mail. MailPlus Intelligence stores reviewed derived intelligence.**
