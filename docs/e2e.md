# Local browser E2E

The browser suite is an explicit, local-only Compose check. Each invocation creates a uniquely named Compose project, PostgreSQL/Artifact volumes, application image tag, dynamic loopback Gateway port, and a database named `agentproof_test_e2e`. It removes the dedicated containers, networks, volumes, and locally built images after the run. It never touches the regular `agentproof` development stack, supplies an API key, connects to a production target, reads real user data, or attests a Human Gate.

The script also prepares one disposable 30-case Golden fixture for the guided HTTP journey. Its Project, cases, actor ID, audit actions, and returned provenance are explicitly marked `TEST-ONLY / NON-HUMAN / NON-PUBLIC`; review-like transitions are `SYSTEM` authored, `human_attested=false`, and `publication_eligible=false`. It deliberately does not emit the production `golden_set.approved` human-audit event. The fixture only unlocks a formal Run inside the disposable E2E database and must never be cited as a real maintainer review, formal Demo evidence, or public sample-report publication.

## One-time setup

From PowerShell at the repository root:

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-e2e.txt
.\scripts\test-e2e.ps1 -InstallBrowser
```

The separate `requirements-e2e.txt` keeps Playwright out of the application image even though the current Dockerfile installs `requirements-dev.txt`. `-InstallBrowser` installs Playwright's pinned bundled Chromium without the legacy headless-shell download and then runs the suite. The tests select Playwright's `chromium` channel, which uses that bundled Chrome-for-Testing build in modern headless mode. Later runs can use:

```powershell
.\scripts\test-e2e.ps1
```

The script pins the base Compose file plus `tests/e2e/docker-compose.e2e.yml`, overrides database/provider/Target allowlist settings with the built-in local Demo values, clears `OPENAI_API_KEY` for child processes, and uses the documented non-secret local value `agentproof-local-e2e-share-signing-key-public-not-secret-v1`. It also labels code/image provenance as `e2e-unversioned-development`, rather than inheriting ambient release attestations. It builds the unique shared application tag once, starts every application role from that exact image ID, verifies both application and digest-pinned PostgreSQL/Gateway container identities, waits for role-aware readiness, creates and validates the non-human test fixture, launches the browser headlessly, and runs `tests/e2e`. Cleanup runs after success or failure; only host-side failure traces and screenshots under `test-results/e2e` remain.

An already-installed branded browser may be selected with `-Browser chrome` or `-Browser msedge`. The default bundled Chromium is the reproducible path.

## Failure semantics

Browser tests do not skip when the browser or Compose stack is missing. The entry script fails with setup guidance. Direct collection of `tests/e2e` also fails unless `AGENTPROOF_E2E=1`, so an absent browser cannot be reported as a passing E2E run. Unit tests remain independent:

```powershell
.venv\Scripts\python.exe -m pytest tests/unit
```

Failure traces and screenshots are retained under `test-results/e2e`.

## Covered journey

- keyboard-accessible homepage to the new-project wizard;
- labelled synthetic Project fields and draft Spec persistence at its canonical URL after reload;
- empty Run center accessibility and deterministic enforcement of its unmet formal-run prerequisites;
- stable sample-report accessibility plus `no-store`, no-referrer, MIME-sniffing, indexing, and restrictive CSP headers;
- `/ui/test-my-agent` selects the exact disposable Golden fixture and configures `http://demo-http-target:8081/invoke` through the real Compose DNS path;
- the real Runner performs the single-case Dry Run, the durable guided launch creates a formal one-case `SMOKE` Run, and the Control worker completes rule checking, attribution/aggregation, and Report v0.2 generation;
- a browser reload recovers from the PostgreSQL receipt, follows the Run, and opens only the checksum-valid report;
- the report visibly preserves `SMOKE`, one selected case, and the 30-case Golden denominator.

The report assertion accepts either a currently valid published synthetic sample or the explicit “unavailable” state. It never substitutes invented report metrics.
