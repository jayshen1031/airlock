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
```

Use the same plan, mode, repository, providers, limits and timeout on
resume or replay. An interrupted review uses the same --resume option.
The sole owner holds a local filesystem lock. A new owner acquires a fresh
fencing token after the previous process exits. Cancellation records a
durable request. Only the live owner stops its own provider group. A running
test gate retains its own timeout. Cancellation and lost responses never
authorize redispatch. Reconcile uncertain activity externally, especially
writes. Legacy runs stay readable as historical artifacts and cannot resume.

* Resume verifies the journal and the live candidate. Committed work is
  skipped. A durably captured response can be validated without redispatch.
  Only allowlisted transport errors can use the two remaining retries.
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

The two review rounds on 52d6cc2 and da9c088 share the following contracts.
See [the first regressions](../tests/test_planned_boundaries.py) and
[the cross-path cases](../tests/test_review_contracts.py). Numbers refer to
the order in each independent report.

| Contract | First round | Second round | Required behavior |
| --- | --- | --- | --- |
| Evidence identity | 1, 3, 8 | 1, 6, 7, 8, 9 | Preserve vetoes across versions. Compare staged modes and bytes with disk. Account for removed additions. Revalidate the original authorization path and use the recorded executable. |
| Execution | 2, 4, 6, 7, 9, 10 | 2, 3, 5 | Treat contradictory diagnostics and signal exits as terminal. Supply bounded test evidence. Keep process group ownership through cleanup. Preserve legacy imports and nested cancellation. |
| Decisions | 5 | 4, 10 | Accept exactly one complete decision. Invalid outputs produce an auditable blocked verdict, including on resume and replay. |

Plan files remain v1. The journal protocol is v2. Pre-release v1 journals
lack complete rejection history and remain historical only. Reopening a
v2 run requires the same supplied and resolved plan paths. The provider
group owner runs in its own POSIX session. Cleanup covers the process group
it created. Providers that detach into another session require external
isolation.

## Integration and limits

`airlock.capabilities.REGISTRY` exposes nine versioned descriptors.
`register(sink)` supplies each descriptor and callable in dependency order.
`invoke(id, ..., version="1.0.0")` runs that same implementation. A host must
supply its own trusted dependencies and enforce caller authority. Pure
results and unit dispositions cannot issue a run receipt.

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
