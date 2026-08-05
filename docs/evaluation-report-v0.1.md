# AgentProof evaluation report v0.1

Date: 2026-08-05

This report separates implementation verification from product-effectiveness metrics.
No production trace, real user record, plaintext secret, or fabricated human label was
used.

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
