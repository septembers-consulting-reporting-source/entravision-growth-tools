# Verification

Checked December 14, 2026 on Python 3.14, against this exported source tree. This is component verification, not production release or verification inside Entravision's host.

| Check | Result |
|---|---|
| Estimate package, 25 check files | All check files passed across the initial run and one environment retry; two checks skipped |
| Estimator URL safety test | Initial run could not bind a local test socket in the sandbox; rerun outside the sandbox passed |
| PDF rendering | Skipped: Playwright not installed in the verification interpreter |
| Optional real city file | Skipped: no real city file configured |
| Optimization context | 4 tests passed |
| Optimization negatives | 24 tests passed |
| Campaign dependency contract | 8 tests passed |
| Custom connector storage and loader | 30 tests passed |
| Campaign management component functions | 45 checks passed |
| Original host integration | 4 management checks unverified: original app rail, route, deployment asset manifest and request account-ID handling depend on the excluded `portal/app.py` |
| Live launch, OAuth and platform connections | Not run; requires Entravision's host, accounts and credentials |
| Complete original application gate | Not run; this repository is a scoped integration kit |

The original management test file is retained. Running it directly expects the original host and reports four missing-host errors. The component runner explicitly identifies those host checks as UNVERIFIED and runs the remaining component functions; it does not treat them as passed.

Reproduce the component checks from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 scripts/verify_components.py
PYTHONDONTWRITEBYTECODE=1 python3 portal/lms_estimate/tests/run_all.py
```

The estimate gate needs permission to bind a local loopback socket for its synthetic slow-response test. Playwright plus Chromium is required for PDF verification. No live advertising changes were made by these checks.

Source integrity is recorded in SOURCE_MANIFEST.json. Known credential filename patterns are excluded. A scan for common private key and provider token formats found no matches. Customer references were replaced with generic examples in the files marked in the manifest. This scan is not a claim that arbitrary secrets can be detected with certainty.
