# Local commitments

Use an existing index. Inspect the obligation and verify the owner and date
against its source. Only approved or corrected obligations with a matching
review event and intact provenance can be confirmed. Omit `--due` for an
unknown date. Use a short local owner alias without spaces.

```bash
mpi --db ./mpi.db queue inspect obligation-1
mpi --db ./mpi.db commitments confirm obligation-1 --source-revision 1 --owner me --due 2031-07-11
mpi --db ./mpi.db commitments list --as-of 2031-07-04T00:00:00Z --json
mpi --db ./mpi.db commitments list --bucket undated
mpi --db ./mpi.db commitments history obligation-1
```

The first confirmation creates a local append-only event table. Each task
revision records the exact source revision and review event. Queue decisions
remain separate. An identical confirmation leaves the current task unchanged,
even after completion. Supply the latest **task** revision from the worklist
or history for subsequent actions.

```bash
mpi --db ./mpi.db commitments defer obligation-1 --until 2099-04-01 --expected-revision 1
mpi --db ./mpi.db commitments reopen obligation-1 --expected-revision 2
mpi --db ./mpi.db commitments complete obligation-1 --expected-revision 3
mpi --db ./mpi.db commitments reopen obligation-1 --expected-revision 4
mpi --db ./mpi.db commitments dismiss obligation-1 --expected-revision 5
```

Use `YYYY-MM-DD` calendar dates. Deferral requires a future date relative
to today in UTC. It ends at the start of that date. The worklist defaults to
UTC now. An explicit `--as-of` uses the date at its supplied offset to group
the **current** state. It does not reconstruct historical decisions.
Dates before that day are `overdue`, today through seven days ahead are
`due_soon`, and later dates are `open`. Other buckets are `undated`,
`deferred`, `completed`, `dismissed` and `reconcile`.

A changed source moves the task to `reconcile`. Inspect the correction before
running `confirm` with the new `--source-revision`, current
`--expected-revision`, owner and any confirmed date. This opens work again
without replacing prior actions. A rolled-back source stays blocked. All
commands support `--json` and run locally without scheduling or sending.
