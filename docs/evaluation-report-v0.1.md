# AgentProof evaluation report v0.1

Date: 2026-08-05
Last updated: 2026-08-31

This report separates implementation verification from product-effectiveness metrics.
No production trace, real user record, or fabricated human label was used. Authorized
provider credentials remain in the existing local configuration and are not included
in source artifacts, test evidence, logs, or this report.

## Public repository preparation (2026-08-31)

- The maintainer explicitly requested a public repository. GitHub confirmed
  [yanhaoritian/AgentProof](https://github.com/yanhaoritian/AgentProof) was created
  with `PUBLIC` visibility. This is source publication, not a hosted application.
- Application code checkpoint: `cb9468ab2b725f420a19307b751bba5ec0900b2e`.
  The pre-publication Windows unit rerun passed `1557 passed, 5 skipped` in 17.54
  seconds; all skips require Windows symlink privileges. These counts overlap
  the verification below and must not be added. Only repository documentation
  was changed after that code checkpoint.
- Local `.env`, virtual environments, caches, database backups, and runtime
  artifacts are excluded from Git. The publication does not upload those local
  files, reconfigure a model provider, or make a live model call.
- Public hosting, external user validation, demonstration video, and actual
  Judge-human calibration remain separately unmeasured or unrecorded. Publishing
  the repository does not satisfy those product-validation requirements or
  change the provenance of the already-running local development image.

## Uploaded-source audit verification (2026-08-31)

This is the explicitly approved ADR 0001 A extension, not arbitrary uploaded-code
execution or a claim of complete functional testing. It adds a local ZIP upload page,
bounded read-only iterative model review, and an independent evidence-linked report.
The original Agent/Golden/Run evaluation chain remains separate.

Implementation verified in this working tree:

- Upload processing is bounded and in-memory. It does not extract the ZIP to disk,
  import modules, install dependencies, run tests, build containers, or execute any
  command supplied by an uploaded project. Source text, including README/AGENTS
  instructions, is untrusted data. Paths, archive structure, size, CRC, nested
  archives, links, and finite sensitive-content patterns are checked before accepting
  a frozen snapshot. This screening is not a complete PII/DLP guarantee.
- Every upload requires the versioned source-processing consent. Only the existing
  Control Worker can call the configured model with the existing credential. The API
  and other roles receive a keyless provider descriptor. No new credential was created,
  printed, committed, or written to a source artifact during this work.
- Each read/review round uses the PostgreSQL lease queue and explicit domain state
  machine. Durable reserved/completed receipts, immutable inputs, evidence validation,
  bounded budgets, checkpoint recovery, and partial reports cover unavailable models,
  cancellation, unknown external-call outcomes, and final lease expiry. Unknown calls
  are not automatically sent again.
- Request planning fits the complete serialized provider body, not just source text.
  Optional context can shrink without truncating evidence or discarding the durable
  checkpoint. Model-local finding IDs are converted to stable system IDs, so two
  batches both using `ai-001` cannot overwrite a prior finding or abort review.
- Model conclusions must satisfy the output schema and cite supplied source evidence.
  Later rounds may request additional screened fragments and reconsider earlier
  hypotheses. Short business summaries are retained; private reasoning is not.
  Final decisions are deterministic `NEEDS_REVIEW`. Same-model corroboration is not
  independent verification, and supplied/read fragments are not proof of comprehension.
- The browser supports upload, consent, background progress, refresh without a second
  upload, cancellation, evidence-linked findings, unread/excluded scope, and a JSON
  report download. Source snapshots and round artifacts expire after one day; reports
  use normal retention. Crash-orphan and temporary-file cleanup is bounded and records
  committed maintenance receipts before removing bytes.
- Alembic completed `base -> head -> base -> head` against a dedicated empty PostgreSQL
  database, and `alembic check` found no model drift at `c7f2a9d4e601`. No downgrade or
  reset was applied to the user's existing database.

Verification checkpoints (overlapping test counts must not be added):

- Final full Windows unit suite: `1515 passed, 5 skipped` in 15.62 seconds. All five
  skips require Windows symlink privileges. A separate offline Linux-container run of
  those affected security suites passed `72` tests with no skips.
- The isolated Compose/Playwright suite passed all `4` browser journeys in 16.62 seconds,
  including raw ZIP upload, required consent, refresh without reupload, a real queued
  static report, and honest AI-unavailable/NOT_EXECUTED/NOT_MEASURED output. Its dedicated
  containers, volumes, networks, and image tags were automatically removed. A subsequent
  empty-summary wording correction was covered by the final full unit rerun.
- A full database run initially recorded `151 passed, 1 skipped, 1 failed`: the test
  command incorrectly supplied `AGENTPROOF_IMAGE_DIGEST=unversioned-development`, conflicting
  with the existing evaluator self-test's explicit synthetic image identity. Removing
  that process override made the same test pass independently; the application identity
  check was not weakened.
- The corrected final full PostgreSQL integration run passed `153 passed, 1 skipped`
  in 342.29 seconds. The only skip requires the bundled HTTP Target on its Compose
  network. Passing tests include multi-batch model-local ID reuse, legal later review,
  immutable receipts, budget/timeout/cancel paths, lost-call recovery, and six source
  orphan/staging cleanup integration checks.

Two explicitly authorized live-provider connectivity checks each sent only a hardcoded
two-line synthetic addition function, never repository source or user data. Both
responses passed schema and evidence validation. The first host-side check returned
`1246 input_tokens` and `805 output_tokens`; the final updated Control Worker container
returned `1240 input_tokens` and `192 output_tokens`. These calls prove only compatibility
of those configured service responses; they do not measure defect detection, business
understanding, or full end-to-end live audit quality. Automated regression and browser
tests use synthetic fixtures, offline providers, or mocked transports.

The local development stack was updated without resetting its volumes or changing
the existing `.env`/provider credential. The API, Control Worker, Runner, Scheduler,
and migration role all run inspected image
`sha256:59f3996f90611d7aeda607d1f8f45caa030403857d2c8117da79695426461ab9`, tagged
`agentproof-app:source-audit-development-20260831`. Code provenance is explicitly
`unversioned-development`, not an old release Git SHA. Readiness and `/source-audit`
returned HTTP 200, the upload feature was enabled, and the existing database reached
`c7f2a9d4e601` with no Alembic model drift. A pre-migration backup is retained at
`backups/pre-source-audit-20260831.dump` (Git ignored). Other applications and the
existing auxiliary target container were not removed. Recent application log checks
found no error/traceback markers. The separately labelled integration-test PostgreSQL
container and its synthetic test volume were removed after verification.

Runtime tests for uploaded projects are always `NOT_EXECUTED`. JUnit/Coverage/SARIF
structured import, general multi-language static analysis, independent review accuracy,
defect recall, usability outcomes, production safety, and genuine Judge-human calibration
remain unimplemented or `NOT_MEASURED`, as applicable. Existing release-image evidence
elsewhere in this report must not be attributed to this uncommitted development change.

## 50 MiB upload-capacity follow-up (2026-08-31)

The maintainer requested a 50 MB ZIP limit. The transport, archive validator, and
browser now share a server-owned `52,428,800` byte (50 MiB) limit. Total expansion
is capped at 100 MiB; each member remains capped at 8 MiB, preserving the old
effective per-member ceiling. The 256-member, 64 KiB text-file, 512 KiB readable-text,
compression-ratio, and model-review budgets are unchanged. A 50 MiB upload is not
a promise to review 50 MiB of source. Oversized readable source is still rejected.

The API rejects a declared oversize before reading its body, while counting actual
streamed bytes independently of the header. Before `ZipFile` constructs member
objects, a bounded central-directory walk verifies actual member count, offsets,
and expansion declarations; a forged low EOCD count cannot bypass this check.
Members still receive full CRC and sensitive-pattern checks before format/vendor
exclusion. Limits are per upload, not a global concurrent-upload memory guarantee.

Independent review found two quadratic sensitive-screen cases: repeated JWT-alphabet
prefixes and long blank-line runs. Both were corrected without removing whole-member
screening. Regression tests cover complete JWT token boundaries, LF/CRLF runs,
cross-line bare assignments, long credentials, and CRC corruption. These checks
remain finite-pattern screening, not complete secret or PII detection.

The current Agent is a bounded, read-only single-agent loop with task-local memory,
additional-fragment requests, and reconsideration of earlier findings. Code controls
evidence validity, the PostgreSQL lease queue, state transitions, and stop conditions.
Static observations are merged when producing the report, not provided as an initial
model task list. This is not multi-agent independent review or uploaded-code execution.

Verification checkpoints (counts overlap with the earlier baseline):

- Final full Windows unit suite: `1557 passed, 5 skipped` in 16.28 seconds. The skips
  are the same Windows symlink-privilege checks, not missing upload-capacity tests.
- The archive and affected symlink-hardening suites passed `220` tests with no skips
  in 3.43 seconds inside the final offline Linux development image.
- The final focused PostgreSQL source-audit and artifact-cleanup suites passed
  `27` tests in 27.30 seconds using an isolated synthetic database. This is a focused
  rerun, not a new full integration-suite count.
- The first browser run returned HTTP 202 for the exact-50-MiB upload, but recorded
  `4 passed, 1 failed` because Chromium evicted its DevTools response-body cache.
  The test now obtains the audit ID from the application's URL and checks the
  persisted receipt through a real GET. It retains exact-byte SHA-256, single-upload,
  refresh, report, two-source-chunk, and seven-excluded-binary assertions.
- The corrected full isolated Compose/Playwright suite passed `5` browser journeys
  in 36.16 seconds, including the exact-50-MiB ZIP from upload to downloaded report.
  Its dedicated containers, volumes, networks, and image tags were automatically
  removed. The separately labelled integration PostgreSQL container and its synthetic
  volume were also removed; existing application data and unrelated services remain.
- `alembic check` found no model drift in both the isolated database and updated
  local stack at unchanged head `c7f2a9d4e601`. No new schema change was needed.
  Python compilation and `git diff --check` passed.

The local API, Control Worker, Runner, Scheduler, and migration role were updated to
`sha256:bebf0b68c7c948fac10112d143f4683fc533e762fc967b0b517f77a445a1753e`, tagged
`agentproof-app:source-audit-50mib-development-20260831`. The identity remains
`unversioned-development`. Readiness and `/source-audit` returned HTTP 200; the page
advertises `52428800` bytes and the live API has the same 50 MiB limit, below its
64 MiB whole-request ceiling. Existing volumes and provider configuration were not
replaced. This development image supersedes the earlier source-audit image above,
not the separately recorded formal release evidence.

No real provider call was made for this capacity change. Automated fixtures are
synthetic and contain no repository source, real-user data, or provider credential.
Model quality, defect recall, large-project completeness, and production throughput
were not measured by these upload tests.

## Workspace housekeeping audit (2026-08-31)

The requested filesystem cleanup was audited separately from product verification.
Source, templates, tests, scripts, migrations, and operations files included 322
nonempty tracked/untracked files; content-hash comparison found no exact duplicates.
All eight maintenance/test scripts have references, and no non-cache empty source
directories or zero-byte source placeholders were found. The untracked source-audit
implementation and complete Alembic history are required files, not cleanup targets.

The confirmed removable set is 27 cache directories: the root `.pytest_cache` and
26 `__pycache__` directories under `apps`, `src`, `tests`, and `migrations`. They contain
456 regenerable files with a total logical size of 11,669,097 bytes (about 11.13 MiB).
This is an inventory, not measured space reclaimed. No business file was selected
for deletion. `web/templates/capabilities/review.html` appears unreferenced in the
current tree, but remains a review candidate rather than an approved deletion; the
associated `_editor.html` is still used.

**Deletion status: NOT_EXECUTED.** The execution environment rejected the explicit,
path-checked cache-deletion command before it ran. No alternate deletion mechanism
was attempted. All identified cache directories remain. The virtual environment,
configuration, Git history, local artifacts, backups, container volumes, and existing
uncommitted work were retained. Optional packaging metadata was also retained.

After the maintainer explicitly asked to proceed again, a second normal PowerShell
deletion attempt against the same revalidated, explicitly named 27 cache directories
was also rejected before execution. The subsequent inventory still contained all
456 cache files and 11,669,097 bytes. No alternate tool, privilege escalation, or
indirect deletion mechanism was used to bypass that restriction.

Post-audit SHA-256 manifest comparison confirmed unchanged tracked/untracked source
content apart from the two intentionally updated maintenance documents, and unchanged
`.env`, all 780 local artifact files, and all eight backup files. The file count and
logical size of the complete removable-cache set also remained unchanged.

The running service remained available: `/health/ready` and `/source-audit` returned
HTTP 200. No model call, database write, migration, container restart, or new product
quality measurement was performed for this housekeeping audit.

## Product-level measurements

| Metric | Status | Evidence |
|---|---|---|
| Judge-human agreement | `NOT_MEASURED` | No genuine 40-output human-labelled calibration set has been supplied. |
| Independent double labels | `NOT_MEASURED` | No genuine 10-case second-label set has been supplied. |
| Critical Judge misses | `NOT_MEASURED` | Requires the same genuine calibration set. |
| Defect recall | `NOT_MEASURED` | Evaluator self-test results are tracked separately and are not inferred from calibration fixtures. |
| Required trace telemetry completeness | `NOT_MEASURED` / threshold not met | The deterministic Demo does not invent provider latency or token usage; no release evidence may claim the required 100% completeness until those fields are genuinely measured. |

The system therefore must not claim a Judge reliability percentage or authorize an
automatic GO from unmeasured calibration.

## Implemented calibration contract

- Judge criteria are reduced per CaseExecution: any deterministic Judge `fail` yields
  `FAIL`; all successful `pass` values yield `PASS`; abstain/error has no prediction.
- Human labels come only from append-only HumanReview records. Each operator's latest
  review round is considered; cross-operator disagreement and uncertainty are explicit
  exclusions.
- Results are isolated by evaluator fingerprint and preserve eligible CaseExecution IDs,
  a canonical sample-set hash, confusion counts, raw ratios, Wilson 95% intervals,
  inter-operator raw agreement, and Cohen's Kappa or a machine-readable unavailable reason.
- Reliability requires at least 40 eligible labels, at least 10 eligible agreeing double
  labels, at least 85% Judge-human agreement, and zero Critical misses. Below-threshold
  states fail closed to review.
- Run creation freezes the calibration payload and SHA-256. Day 5 aggregation and reports
  validate and consume that frozen value; later HumanReview records cannot change a
  historical Run decision. Legacy snapshots use an explicit unmeasured safe default
  without consulting live labels.

## Verification evidence

The calibration unit suite covers zero and insufficient samples, 70%/85% boundaries via
the shared metrics service, Critical misses, independent double-label minimums,
disagreement exclusion, abstain/error handling, Cohen's Kappa availability, hash tamper
rejection, and legacy safe degradation.

The PostgreSQL integration test uses only isolated synthetic fixtures to verify Project
and Workspace APIs, evaluator-fingerprint isolation, 40 eligible labels plus 10 double
labels, explicit disagreement/no-prediction exclusions, Run snapshot freezing, later-label
immutability, frozen-only Day 5 aggregation, and `enable_judge=false` degradation. These
fixtures validate code paths; they are not reported as measured product accuracy.

## Historical clean release baseline

The preceding clean, image-attested release remains as a historical comparison point:

- Git commit: `718dc498d8a0e59774b7903c9b3d3d82eacd75c2`.
- Published application image: `sha256:17a1520bec46f7cdbdb29f8911293370d33c34f745facb049329284b17283296`.
- Alembic head: `b4d9e7a1c206`; the full `base <-> head` round trip and model-drift
  check passed for that release.
- Unit suite: `873 passed, 2 skipped`; the skips were limited to Windows directory
  symlink permission.
- PostgreSQL integration suite: `97 passed, 1 skipped`.
- Isolated Playwright Compose E2E: `2 passed`; its dedicated containers, volumes, and
  images were removed by the harness.
- The offline evaluator self-test used 22 synthetic observations: TP/TN were 11/11 and
  FP/FN were 0/0. This is an evaluator mutation self-test, not real-world Agent quality or
  Judge-human agreement.
- All five application roles ran the same released image; PostgreSQL and Caddy digest,
  readiness provenance, dependency integrity, and recent application logs passed their
  recorded checks.

The recorded service URL `http://127.0.0.1:8000` is a local endpoint, not a public
deployment. No API key, production trace, or real user record was used for this release.
Public deployment, external-user feedback, a demo video, and genuine Judge-human
calibration remain `NOT_RECORDED` / `NOT_MEASURED`.

## Current clean application release (2026-08-23)

The P0 usability/reliability implementation was committed and verified as an immutable
local application release. This evidence binds the application source commit rather than
the later documentation-only commit that records these results:

- Application source commit: `0ab6b15992006914c62b817d903033d44acd3243`.
- Application image: `sha256:08ac7201d23b6e01c0531378619b8d6be0c966d5a8920c1d6b2eaa44cab39001`.
- Alembic head: `b4d9e7a1c206`. A fresh isolated PostgreSQL database passed
  `base -> head -> base -> head`; `alembic check` reported no model drift.
- Full unit suite: `1014 passed, 2 skipped`. Both skips are Windows
  directory-symlink hardening checks unavailable without the current process receiving
  symlink privilege.
- Full isolated PostgreSQL integration suite: `104 passed, 1 skipped` in 278.92 seconds.
  The only skip is the bundled HTTP Target journey reserved for the Compose network.
- Clean-commit isolated Compose + Playwright: `2 passed`; the harness removed its
  containers, networks, volumes, and images.
- The revision-bound offline evaluator self-test processed 22 synthetic observations:
  TP/TN were 11/11 and FP/FN were 0/0. Manifest SHA-256 was
  `1c10a516d25d52a58d6c967a7b5155328f6861ae973c3685af0d4516226b30b6`, and the
  evidence payload SHA-256 was
  `e3f9801016857e87b7ea9687f29d5522d8b948f775daf1a2d03810716783394a`.
  This remains a mutation/evaluator self-test, not real-world Agent quality or
  Judge-human agreement.
- The local `migrate`, `api`, `worker-control`, `worker-runner`, and `scheduler` roles all
  resolved to the exact application image above; migration exited zero. PostgreSQL and
  the gateway retained their configured digest-pinned images and matched the locally
  resolved image IDs.
- <http://127.0.0.1:8000/health/ready> returned `ready` with the exact application commit
  and image digest. The homepage, guided Agent page, project recovery page, and Quick Demo
  page all returned HTTP 200. The five active application/gateway log checks contained no
  error, traceback, or warning line after the update.
- No queued or leased Job existed during the local image switch. The local operator's
  existing external-evaluator setting was preserved, but this release verification did
  not enqueue a Run or call that provider. Runtime inspection exposed no credential value
  and confirmed only `worker-control` had a non-empty provider-key variable; API, Runner,
  and Scheduler did not.

The service is local, not a public deployment. No production Trace, real user record, or
plaintext key was added to Git, Run, Job, Audit, Artifact, or report evidence. Public
deployment, external-user completion time, usability rate, demo video, Agent-quality
percentage, and genuine Judge-human calibration remain `NOT_RECORDED` / `NOT_MEASURED`.

## Current source checkpoint (not image-attested release, 2026-08-23)

The following evidence applies to immutable application source commit
`bc428b5b8caa2c1565fe27ac36cff7a8b63b41d4`, whose exact source content was verified
before commit. It is intentionally not presented as an image-attested release: no new
application-image digest, main-stack rebuild, release self-test, or same-image role
attestation has been recorded for this checkpoint. The clean `0ab6b159...` application
release above remains the latest image-attested release.

This P0 checkpoint adds or hardens the following operator-facing contracts:

- `scripts/local-up.ps1` provides a bounded one-command local startup path. It builds the
  shared application image once, migrates, recreates roles without rebuilding, preserves
  named data volumes, and can derive a narrow non-secret Target policy from an explicitly
  supplied test Endpoint. It rejects ambient test/data-plane/provider/secret overrides and
  never accepts or prints a credential.
- `/health/ready` now requires PostgreSQL plus fresh, compatible `worker-control`,
  `worker-runner`, and `scheduler` presence. Roles hold dedicated PostgreSQL advisory-lock
  leases with a five-second heartbeat; missing, wholly stale, incompatible, mixed, or
  malformed identities fail closed. Multiple live instances with the same compatible
  identity remain ready. Presence exposes only role/capability status and a
  one-way compatibility identity, not keys, raw URLs, hosts, PIDs, or secrets. Compose
  waits are bounded and guided progress stops polling when a required role is unavailable,
  while the durable task remains in PostgreSQL.
- Missing optional CaseGen or Judge credentials no longer terminate the control worker.
  Unavailable provider-dependent Jobs converge to fixed redacted errors, while rule-only
  checking, diagnosis, aggregation, and Report v0.2 generation remain available. Runtime
  descriptor mismatch remains a hard pre-network failure rather than a degraded mode.
- Guided HTTP failure recovery resolves the exact frozen Dry Run/launch intent and creates
  one new immutable TargetVersion. Browser-supplied Golden, baseline, scope, limits, Gate,
  or Judge substitutions are ignored; Header and Secret fields are never copied or
  reflected. Target URL validation continues through the unified SSRF validator.
- Formal Runner and Day 4 processing verify the frozen Target configuration, adapter,
  selected Case contracts, resource identities, and Secret-ref identity before Target,
  Artifact, Checker, cache, or Judge access. A drifted input fails closed without exposing
  content or hash values. Legacy Report v0.2 artifacts are read only through their original
  checksum contract, then converted to a separately redacted response view; current report
  checksums are not weakened.
- Internally generated queue owners and free-form UI/Demo command or idempotency fragments
  use a full-entropy letters-only encoding where their public contract permits it.
  Guided operation IDs whose typed contract requires a canonical UUID remain UUIDs and are
  resampled until the same strict validator accepts them. This prevents random machine
  fragments from resembling a phone number while preserving the strict PII/credential
  validator for all user-supplied identifiers.

Final verification after the last fix used no API key, production Target, production
Trace, or real user data:

- Full unit suite: `1089 passed, 2 skipped` in 5.18 seconds. Both skips are Windows
  directory-symlink hardening tests unavailable without symlink privilege.
- Full isolated PostgreSQL integration suite: `126 passed, 1 skipped` in 309.41 seconds.
  The skip is the bundled HTTP Target case that requires the Compose network.
- Isolated Compose + Playwright: `3 passed` in 11.88 seconds. The added browser journey
  used an explicitly `TEST-ONLY / NON-HUMAN / NON-PUBLIC` synthetic Golden and exercised
  browser setup, real Compose DNS/HTTP Dry Run, durable guided launch, formal LIVE_HTTP
  `SMOKE`, deterministic evaluation, Report v0.2 integrity validation, and automatic
  report opening. Its dedicated containers, volumes, networks, and local images were
  removed afterward.
- A fresh isolated database passed `base -> head -> base -> head` at Alembic
  `b4d9e7a1c206`; `alembic check` reported `No new upgrade operations detected`.
- Python bytecode compilation, `git diff --check`, PowerShell AST parsing, and the local
  Compose overlay configuration check passed.

Two earlier full-integration attempts are retained as development evidence rather than
silently discarded. One exposed an incorrect JSONL replay adapter-name comparison in the
new frozen-input guard; another exposed an internally derived checksum fragment that
randomly matched the generic phone-number detector. Both received focused regressions,
the machine-identifier fix did not relax user input validation, and the complete final
unit, PostgreSQL integration, and Compose browser suites above were rerun afterward.

No external-user completion time, usability rate, Agent-quality percentage, public
deployment, demo video, or genuine Judge-human agreement was measured by this checkpoint.
Those outcomes remain `NOT_MEASURED` / `NOT_RECORDED`.

## P0 usability implementation and verification history

The contracts below were recorded incrementally while the release was being built. Their
focused counts overlap. The clean release section is authoritative only for the immutable
`0ab6b159...` source/image evidence; the source checkpoint is authoritative for the newer
but not yet image-attested full-suite counts.

- Generic HTTP response evidence captured by AgentProof is separated from a Target's
  self-reported Trace. Final-output rules may use the captured response, while Trace-,
  tool-, retrieval-, order-, state-, approval-, and permission-dependent conclusions do
  not silently inherit that stronger level.
- Gate aggregation records whether an automatic failure came from deterministic Rule,
  uncalibrated Judge, or both. An uncalibrated Judge-only failure cannot become a confirmed
  Critical failure; conflicting or uncertain human reviewers remain inconclusive. Human
  reviews are append-only, and post-report reviews cannot rewrite the frozen report.
- Generated Checker plans are compiled against the actual built-in checker contracts
  before a Golden version can be approved.
- The guided HTTP page now explains where an Endpoint comes from, shows three Docker/
  remote topologies and three concrete JSON shapes, and retains only structurally safe,
  non-credential fields after a validation error.
- The guided browser command is semantic, not a free numeric subset: `SMOKE` freezes one
  statically evidence-compatible Case; `FULL` freezes every Case in the approved Golden
  Set. Both perform one additional Dry Run. Run and report pages disclose the frozen
  selection and Golden total; a one-Case report is labelled as smoke rather than full
  acceptance.
- Guided reports provide separate actions for expanding a smoke to an independent full
  acceptance run and for testing the next Agent version against a same-scope baseline.
  A regression baseline must be completed and backed by a checksum-valid Report v0.2;
  Golden version, exact Case IDs/stable keys, scope, limits, Gate, Judge, and the full
  harness comparability snapshot are locked. Candidate Endpoint/Header/Secret data is
  deliberately not copied from the baseline. Scope or harness drift is rejected before
  the candidate formal Run and its execution Jobs are created. The Judge evaluator
  identity must remain equal, and the candidate reuses the baseline's frozen calibration
  snapshot rather than consulting later labels.
- Guided runs freeze `budget_metric=total_tokens`. A trusted Dry Run must advertise token
  telemetry. Formal dispatch sums non-negative input/output tokens from delivered or
  ambiguous work; missing telemetry or an exhausted limit blocks later pending Cases as
  `SKIPPED` instead of continuing unbounded. Existing/API-created snapshots retain their
  explicit `cost_units` compatibility.
- Report presentation begins with the deterministic decision, actual scope, confidence
  limits, localized Gate reasons, up to three frozen representative failures, and the next
  review action. Raw structured evidence remains available for audit.
- Golden generation and Run pages show persisted state-machine phases and capture counts,
  not an invented percentage. Guided progress survives page closure and provides a new
  immutable TargetVersion path after Dry Run/configuration failure.

Non-additive verification checkpoints already completed during this working-tree change:

- The final post-fix full unit-suite audit passed `1014 passed, 2 skipped`, with no failed
  unit test. Both skips are Windows directory-symlink hardening checks unavailable to the
  current process without symlink privilege.
- The initial corresponding full PostgreSQL integration audit did **not** produce a clean
  pass: `103 passed, 1 skipped, 1 failed`. The single failure was a Day 7 sample-report
  journey whose baseline Run unexpectedly reached `FAILED`; immediate isolated and
  ordered reruns passed, but that first failure is retained here rather than being erased.
- The root cause was subsequently identified in report rendering. Generic PII redaction
  had been applied to the entire typed `ReportDocument`; a legitimate artifact SHA-256
  happened to contain an 11-digit phone-shaped substring, so it was changed to
  `[REDACTED_PHONE]`. JSON serialization then succeeded with the mutated token, while HTML
  rendering correctly rejected it during Pydantic revalidation and the render Job made the
  Run fail. Report-specific machine-token shielding now preserves canonical UUIDs and
  16-64 character hexadecimal identifiers that contain `a-f`, while sensitive keys and
  ordinary phone numbers remain redacted. The focused renderer/redaction regression set
  passed 39 tests.
- The full post-fix PostgreSQL integration rerun then passed `104 passed, 1 skipped` in
  278.92 seconds, including the formerly failing Day 7 node. The only skip is the bundled
  HTTP Target journey reserved for the Compose network.
- The Gate/reviewer-consensus slice passed 62 focused unit tests and 8 isolated PostgreSQL
  integration tests covering HumanReview and Day 5 processing.
- Checker-plan compilation passed 62 focused unit tests; 5 isolated Day 2 PostgreSQL
  integration tests also passed after import-order regression coverage was added.
- The HTTP first-flow/onboarding checks passed 101 focused tests and 3 isolated integration
  journeys. The report action view passed 8 focused unit tests and 1 isolated integration
  test.
- The exact-Golden full CTA and same-scope baseline-regression slice passed 71 focused
  unit tests and 2 isolated PostgreSQL integration tests. The vertical path covered the
  first report, CTA, candidate execution, and a persisted `PASS_TO_PASS` Comparison with
  the baseline ID and exact harness; Python compilation and `git diff --check` also passed
  at that checkpoint.
- Alembic completed a fresh `base -> head -> base -> head` round trip at
  `b4d9e7a1c206`, and `alembic check` reported no model drift. The isolated PostgreSQL
  container used by the audit was removed afterward.
- The isolated Compose + Playwright suite passed both browser journeys (`2 passed`) and
  automatically removed its dedicated containers, networks, volumes, and images.

These focused counts overlap and must not be summed. The clean application release section
records the `0ab6b159...` image-attested evidence; the source checkpoint separately records
the newer committed-source full-suite, migration, and browser results.

## Fix log (local Meituan smoke)

- **2026-08-07**: Day 5 `render_report` failed closed on HTTP Targets whose
  auto-generated RubricVersion lacked `config.dimensions`
  (`DAY5_CONTRACT_ERROR: report RubricVersion dimensions are invalid`). Fixed by
  emitting dimensions at Rubric generation time and deriving them from criteria
  for older frozen Rubrics. Regression: `tests/unit/test_rubric_dimensions.py`.
  Re-verified local Meituan LIVE_HTTP Run `2524ae54-e101-4461-b890-925d559929fb`
  reached `COMPLETED` with report decision `NO_GO`
  (`ad2be157-045a-41e4-8243-0b65176362ad`). This remains a connectivity / harness
  smoke, not a product-GO claim for MeituanAI.

## P0 usability verification (2026-08-09)

This slice changes navigation and local Demo orchestration only; it does not add a
product-effectiveness measurement or relax a Human Gate.

- `/ui/projects` derives one resumable next action from persisted Spec, Golden Set,
  Target, Run, and Report state. An APPROVED Golden Set links directly to Target setup.
- The landing page can start a Faulty → Good local comparison with one form submission.
  The application reuses only a prior formal publication whose Fixture, Golden checksum,
  HUMAN approval audit, exact Demo Targets, manifest, publication audit, and physical
  report Artifacts all pass strict validation. The Web flow cannot submit or impersonate
  the fixture reviewer.
- Quick Runs freeze typed continuation and experience provenance, use the existing
  PostgreSQL lease queue and state machines, and are explicitly rejected by formal sample
  publication and Day 7 evidence export. No share is created automatically.
- Run pages continue past capture completion and only auto-open a report after the server
  revalidates checksum and ownership. Quick reports disclose that they are local
  experience output, not formal release evidence.

Verification completed with the provider and host-policy environment explicitly isolated
from the developer `.env`:

- The full unit suite passed: `895 passed, 2 skipped`. Both skips are directory-symlink
  hardening checks that the Windows process cannot execute without symlink permission.
- The full PostgreSQL integration suite passed: `100 passed, 1 skipped`. The skipped test
  requires the bundled HTTP Target available only inside the Compose network. The passing
  suite includes the existing formal Day 7 and sample-publication contracts, project
  recovery, report follow-through, and one complete strict receipt → 40-case Faulty →
  40-case Good → validated comparison-report journey.
- The vertical Quick Demo test verifies that Project, Golden Set, and Target counts do not
  change; exactly the two requested experience Runs are added; no additional formal sample
  publication or ReportShare is created; and formal publish/export both reject the Quick
  chain.
- `alembic upgrade head` and `alembic check` completed at `b4d9e7a1c206`; Python bytecode
  compilation, `docker compose config --quiet`, and `git diff --check` also passed.

No external-user task-completion time, usability rate, or reduced-step percentage has been
measured. Those product-level usability outcomes remain `NOT_MEASURED` until the documented
external-user protocol is actually run.

## Guided HTTP Agent verification (2026-08-09)

This P0 slice adds a one-page local path for an operator-owned, allowlisted HTTP Agent.
It does not remove or impersonate any Human Gate and does not broaden the Target URL
policy. An already APPROVED Golden Set is selected once; the operator supplies an
authorized test Endpoint and explicitly confirms the frozen plan. AgentProof then runs a
single Dry Run, persists the continuation in the existing PostgreSQL lease queue, creates
the formal Run only after the Target reaches READY, and follows the ordinary
Checker/Judge/diagnosis/report pipeline.

Implementation-contract verification:

- No database schema or Job-kind extension was introduced. The durable launch reuses the
  existing `execute_case` Job kind with a typed `launch_guided_run` operation.
- Guided states move only through the explicit state machine. The final receipt is frozen
  before the TargetVersion becomes READY; later launch progress is stored only on the
  non-versioned Job.
- The authorization binds Project, Golden Set checksum, Target endpoint fingerprint,
  limits, Gate policy, and Judge choice through a canonical SHA-256. Same-ID tampering of
  limits, Gate policy, or Judge selection is rejected before an external Target call.
- HTTP headers and URL use the existing header and SSRF validators. Invocation revalidates
  DNS/SSRF policy, rejects redirects, and accepts only restricted `env:` Secret references;
  the form does not accept or re-display a plaintext credential.
- Golden review is continuous on one page, but case review and checksum approval remain
  two distinct human POSTs with the existing state-machine transitions and audit records.
- The guided page originally defaulted to one formal Case. The current follow-up freezes
  an explicit `SMOKE` (one evidence-compatible Case) or `FULL` (every approved Golden
  Case) command. Guided budget enforcement now uses measured `total_tokens`; a Dry Run
  without token telemetry fails closed. Concurrency remains fixed at the implemented
  value of one.

Verification used only synthetic data, an isolated PostgreSQL test database, a Template
CaseGen provider, and either the offline Judge or an HTTPX-mocked external Judge. No
provider credential or real user record was used:

- Full unit suite: `948 passed, 2 skipped`. Both skips are Windows directory-symlink
  hardening checks unavailable without symlink permission.
- All PostgreSQL integration tests, executed in bounded environment-isolated groups:
  `103 passed`. The bundled HTTP Target case was run separately on the Compose-only
  `demo-target` network; the evaluator self-test ran with its synthetic image identity
  isolated from the deployment image identity.
- The new vertical test covers Project/Spec creation, normalization and human Spec
  confirmation, 30-case generation, continuous review plus separate checksum approval,
  HTTP Target creation, one real Dry Run dispatch, durable launch, one formal Run, all
  evaluation stages, and a checksum/scope-validated Report. The Target intentionally
  returns no internal Trace: AgentProof's persisted request/response Artifact supplies E2
  evidence only to final-output Checkers; tool, approval, permission, and state Checkers
  remain `TRACE_MISSING`.
- The external-Judge branch freezes a keyless descriptor in API/Runner, calls an
  HTTPX-mocked OpenAI Responses provider only from the control path, validates strict
  Structured Output plus frozen Evidence IDs, persists one JudgeResult, and produces a
  `NEEDS_REVIEW` report because calibration is `NOT_MEASURED`.
- Provider, model, Prompt, schema, adapter contract, and normalized endpoint hash are bound
  into the evaluator fingerprint. A runtime endpoint mismatch is rejected before the
  mocked transport is called. Rendered Compose verification confirms API/Runner receive
  the same non-secret descriptor while only `worker-control` receives the provider key.
- Alembic completed a full `base -> head -> base -> head` round trip; `alembic check`
  reported no model drift at `b4d9e7a1c206`.
- The isolated Playwright Compose suite passed `2` browser journeys; its dedicated
  containers, networks, volumes, and images were removed by the test harness.
- `docker compose up --build -d --wait` rebuilt the local development stack. API,
  control worker, runner, and scheduler used the same local image; readiness and
  `/ui/test-my-agent` both returned HTTP 200, and recent application logs contained no
  error or traceback event.

No external-user completion time, usability rate, Agent quality percentage, or
Judge-human agreement was measured by this slice. Those outcomes remain `NOT_MEASURED`.
