# Planned independent review (opt-in)

An operator supplies a trusted plan **outside** the worktree, using a full Git
baseline and the actual approved reviewer profile versions. The plan is local
authorization input. Keep it under operator control, outside author write
access. Remove or change it to withdraw authorization. Airlock rechecks it
during execution. The grant field is a nonsecret reference. This protocol
does not query a remote authorization service. The test command runs locally.
Use only a trusted repository, test configuration, environment and providers.

## Plan v1

Replace the synthetic commit, grant and profile below before use. Every
changed path must occur in a unit, including both sides of a rename. Add
unchanged sources needed to establish dependencies. Model each cross-module
contract explicitly as a question depending on all relevant units. If
independence is uncertain, group the questions and sources together. Never
omit a prior finding from the history. The operator owns completeness of the
business inventory and the final reviewer checks it independently.

```json
{
  "version": 1,
  "base": "0000000000000000000000000000000000000000",
  "task": "Preserve the record format across readers and writers",
  "author": "codex",
  "reviewers": {"claude": "approved-model-revision"},
  "policy": "review-v1",
  "grant": "example-project-revision-1",
  "batch_bytes": 64000,
  "requirements": {"R": "Read every supported record version"},
  "history": {"H": "An older writer omitted the optional label"},
  "units": [
    {"id":"format", "question":"Check writer defaults", "paths":["writer.py"],
     "requires":[], "requirements":["R"], "history":["H"]},
    {"id":"compatibility", "question":"Can the reader consume both versions?",
     "paths":["reader.py"], "requires":["format"], "requirements":["R"], "history":[]}
  ]
}
```

`batch_bytes` bounds the UTF-8 prompt plus compact output schema per request.
Whole evidence groups must fit. The final prompt references a separate
inventory.json in an isolated temporary Git directory. That original contains
the complete before/after text of all planned paths, tests, requirements,
prior findings and unit evidence. The final reviewer must read it completely
and block on missing or inaccessible evidence. It is outside the inline byte
budget. No truncation or automatic change of service is allowed. Binary,
linked, unmerged, partially staged and unaccounted changes stop processing.
An approved plan includes the version of each model, the external policy and
all necessary context. Only providers authorized for that input may run.

## Commands

```text
airlock capabilities
airlock review --plan /trusted/plan.json
airlock review --plan /trusted/plan.json --replay RUN
airlock review --plan /trusted/plan.json --reuse PREVIOUS_RUN
airlock repair --plan /trusted/plan.json --writer codex --max-iterations 2
airlock repair --plan /trusted/plan.json --writer codex --max-iterations 2 --resume RUN
airlock cancel RUN
airlock inspect RUN
```

Use the same plan, mode, repository, providers, limits and timeout on
resume or replay. An interrupted review uses the same --resume option.
The sole owner holds a local filesystem lock. A new owner acquires a fresh
fencing token after the previous process exits. Cancellation records a
durable request. Each POSIX test or planned provider has a private process group.
Its leader enforces the deadline and observes controller loss independently. Cancellation and lost responses never
authorize redispatch. Reconcile uncertain activity externally, especially
writes. Legacy runs stay readable as historical artifacts and cannot resume.

* Resume verifies the journal and the live candidate. Committed work is
  skipped. A durably captured response can be validated without redispatch.
  Only an allowlisted, consistent transport or HTTP failure can use the
  two remaining retries. Unknown fields, conflicting status, decision
  output and malformed flags stop further calls.
* Reuse starts a new run against a revised candidate. It rechecks previously
  successful unit inputs, dependencies and test evidence, carries prior
  findings, and requires fresh tests and independent whole-candidate finals.
  Each rejected packet and whole-candidate decision keeps its original
  evidence set. Reverting to an earlier rejected version or regrouping
  unchanged evidence stops dispatch. A removed addition stays in the plan
  with the digest of its last inventoried version. Keep the source run
  available. Any unresolved issue prevents approval.
* Replay is local and requires an existing complete receipt. It checks the
  current worktree and authorization against the journal without launching
  tests, providers or writes. Reject stale results. A replay grants no new
  approval. Existing single-call commands remain available unchanged.

## Acceptance checks

The [acceptance matrix](../scripts/check-review-matrix.py) links all six
independent reports to synthetic checks. D measures dispatch, W covers
write behavior, and A checks whether a result can permit approval. One
finding can exercise several controls. Numbers follow each report in order.

| Contract | [52d6cc2](../tests/test_planned_boundaries.py) | [da9c088](../tests/test_review_contracts.py) | [11122f5](../tests/test_review_matrix.py) | [50419ac](../tests/test_review_acceptance.py) | [4151577](../tests/test_convergence.py) | [3447618](../tests/test_compound.py) | Required behavior |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Evidence identity | 1, 3, 8 | 1, 6, 7, 8, 9 | 4, 5 | 3, 4 | 2, 4, 5 | 1, 2, 7 | Check the baseline, index, visible inventory and worktree. Compare vetoes by current contents and modes, keeping removal provenance separately. Revalidate authorization and the selected executable. |
| Execution | 2, 4, 6, 7, 9, 10 | 2, 3, 5 | 1, 2, 3, 6 | 1, 5, 6, 7 | 3, 8 | 3, 4, 5 | No fallback from recovery to repair. Require concordant retry evidence. Deliver complete input and stop the provider group on controller loss or timeout. |
| Decisions | 5 | 4, 10 | 7, 8, 9 | 2, 8 | 1, 6, 7 | 6 | Require one complete decision and a complete typed test receipt. Invalid model output must remain blocked through recovery and replay. |

[Review seven](../tests/test_core_approval.py) adds checks for two approval blockers.
The other five observations remain in [#42](https://github.com/jayshen1031/airlock/issues/42).

* 7.2 — Compare the separate digest of auditable Git-ignored files before
  and after a planned write. If it changes, stop before further review.
  Keep the edits and failure evidence. Generated caches and run artifacts
  retain their existing exclusions. Ignored file contents stay local.
* 7.5 — Both single-call commands and planned review apply the same provider
  envelope checks before extracting a decision. An explicit error blocks
  approval and repair even if the embedded decision says approve.

The 54 in-scope findings map to 142 scenarios. The CLI tests run synthetic
executables and inspect call logs, filesystem effects and final receipts.
The compound cases cancel a suspended controller during a writer and a test,
restore drifted writer output before resuming, and inspect a crash between
a journal decision and receipt publication. They also cover invalid UTF-8
in both writer streams and default versus explicit equivalent timeouts.
CI checks the same JUnit evidence produced by the test command. Missing,
skipped, duplicate or failing mapped cases stop reconciliation. Run locally
with `python -m pytest -q --junitxml=report.xml` and
`python scripts/check-review-matrix.py report.xml`. Keep reports outside
any candidate you intend to review.

Plan files remain v1. Runtime protocol v7 binds the ignored-input digest.
Pre-release v1 through v6 records remain historical only. Reopening
a v7 run requires the same supplied and resolved plan paths. Invalid evidence
is rejected before the journal transaction. Unrepresentable call responses
leave an explicit failure and a hold on redispatch.
Evidence must round-trip through finite UTF-8 JSON with at most 128 levels
of nesting. A private temporary input file supplies the complete prompt.
Linux launches a private verified provider snapshot via an open descriptor.
Other POSIX hosts use a verified copy inside a private read-only directory.
The host account and its temporary storage must be trusted. Use standalone
executables that support relocation. The configured test command is operator
supplied. Capture failures block both review and repair. Cleanup covers
the private group. Providers
that detach into a separate session require external isolation.

## Integration and limits

`airlock.capabilities.REGISTRY` exposes twelve versioned descriptors.
`register(sink)` supplies each descriptor and callable in dependency order.
`invoke(id, ..., version="1.0.0")` runs that same implementation. A host must
supply its own trusted dependencies and enforce caller authority. Pure
results and unit dispositions cannot issue a run receipt.

The three additional operations use the same handlers as the CLI.

* `review.outcome.verify` checks transport completion before consuming a
  fresh or restored provider response. An unknown outcome cannot authorize
  another write or an approval. The journal binds each request and response.
* `review.test.verify` checks the configured command and the typed result.
  Each stream must decode as UTF-8 and fit 20,000 characters. Only a
  complete, normally exited gate failure can drive repair.
* `review.checkpoint.inspect` reads an idle run under a shared lock, even
  after cancellation. It reports protocol, head, recorded status, call
  uncertainty and coverage. It never advances the log or resumes a run.
  A missing protocol remains unknown. Recorded status identifies the journal
  decision. Only a matching published review.json sets final_receipt.
  Inspection distinguishes pending, missing, invalid and verified receipts.
  An authorized resume can finish an interrupted publication after revalidation.
  An invalid existing receipt blocks recovery.

The bound `review.unit.execute` accepts a controller round and an operation.
Its caller cannot supply a dispatch callback, retry flag or guard. The
isolated POSIX owner waits for a permit before starting the command.
The controller rechecks the candidate after preparation and orders the
permit against managed cancellation in a database transaction. The owner
also reads the same cancellation flag independently through a read-only
connection bound to the journal file, run and lease. A cancellation request
records intent. The owner checks before launch and at each polling interval
even if the controller is suspended. External
file changes are observable only up to the last check. Cancellation after
dispatch cannot undo work. Legacy single-call adapters share result checks
and retry classification and have no planned-run authority.

[Entry checks](../tests/test_dispatch_contract.py) inventory CLI verbs,
registered operations and direct effect sites under src. CI requires both
the inventory and a synthetic negative check alongside the matrix.
Changes to this inventory require review. These static checks cover managed
paths and are complemented by subprocess tests. They cannot confine
arbitrary Python or a hostile host.

Keep .airlock/runs private. journal.sqlite3 contains the ordered requests,
responses, failures, process identities and evidence. review.json binds the
candidate to the journal, configuration and finals. review.md, coverage.json and metrics.json
are derived. Unknown usage is null. Counts of dispatch intents may include
unconfirmed calls. Use --replay and compare the exact commit to project CI
before accepting a receipt. Require the planned path in any project that
mandates it. A legacy report cannot satisfy this gate. Exit codes remain
0 for approve, 1 for reject, 2 for blocked and 3 for an execution error.

Planned runs require a trusted, single-host POSIX filesystem with file locks. The journal
detects inconsistent records. It provides no external attestation against
an administrator replacing all local evidence. Temporary packet directories,
provider read-only flags and workspace checks still depend on provider
isolation. They cannot establish a remote service's actual model identity
independently. Provision pinned provider profiles and an isolated host where
needed. No command commits, pushes, merges, changes permissions or waives CI.
