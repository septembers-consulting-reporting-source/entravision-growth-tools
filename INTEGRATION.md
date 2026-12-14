# Integration guide

## Boundary

The source snapshot is `83825b263b8bee684dd6fcf36ec6a3d198586c47`. The package retains original module paths. Entravision supplies its application entry point, sign in, tenant routing, page shell, persistence configuration, secret storage and OAuth callbacks. `portal/app.py`, `portal/main.py` and `src/main.py` are deliberately outside this handoff. Production deployment scripts, billing entry points, customer exports, credentials and Git history are not included.

The estimate core is designed to run independently. The campaign management, optimization and connection screens still use host adapters. Importing their source is not sufficient to register a working application.

## Estimate builder

`portal/lms_estimate` owns the forecast, category matching, geography, saved estimate contracts, render and operation builder. Its core uses the Python standard library. PDF rendering additionally requires Playwright and Chromium.

`portal/lms_host.py` exposes `register(host)`. The host supplies Flask routing, team authorization, CSRF checks, page rendering, account resolution and storage. Its injectable adapters include `VOLUME_FETCH`, `FORECAST_FETCH`, `SEND_READS`, `RESULTS_READ` and `TIME_ZONE_READ`. `portal/lms_google.py` demonstrates the Google implementations. Use the connection table in the estimate HANDOFF for geography and library data maintenance.

For a local dry run that sends nothing:

```sh
python3 portal/lms_estimate/forecast.py portal/lms_estimate/data/ford_dealers_la.json
python3 portal/lms_estimate/push.py portal/lms_estimate/data/ford_dealers_la.json --tier 5000 --customer 123-456-7890
```

The Ford file is a sample estimate, not an advertiser account export.

## Campaign management and launch

`portal/cm_host.py:HostServices` defines the shared services. Its default implementation delegates to September's adapters. Implement or replace the authorization, account lookup, database, platform search, write guard, audit and follow up services for Entravision. `portal/studio_host.py` is the larger reference adapter; it is not an Entravision application bootstrap.

`portal/campaign_management/build` owns build documents, compilation, acceptance, send records and readback. `portal/lms_send.py` and `portal/lms_google_send.py` own estimate send orchestration and the platform writer. Preserve version approval, confirmation, live switches, write fencing, readback and uncertain result handling. Search campaigns are built paused. A successful create is not a claim that ads are serving.

Set `SEPT_CONTROL_PLANE=firestore` for the supplied store adapter. Supply your own project and database resources; the source default still supports a legacy sheet mode, so configure this explicitly. Leave `SEPT_WRITE_ENABLED=false` and `LMS_PUSH_LIVE=0` while integrating. Turning them on is a separate operational decision after validating the host and account scope.

## Optimization

`portal/optimization_api.py:make_blueprint(host, db=None, model=None)` supports injected persistence and model implementations. The host must implement scoped authorization and CSRF validation. It also uses studio account and Google search adapters.

Configure `SEPT_OPTIMIZATION_MODEL`, optional `SEPT_OPTIMIZATION_BASE_URL`, and `OPENAI_API_KEY` in Entravision's secret environment. Per feature overrides use `SEPT_MODEL_*`, `SEPT_BASE_URL_*` and `SEPT_API_KEY_*` as implemented in `optimization_provider.py`. No provider keys are included. Preserve evidence checks, proposal review and negative keyword collision checks.

## Runtime dependencies and assets

Use `portal/requirements.txt` for the portal adapters and root `requirements.txt` for pipeline dependencies. These are the source dependency declarations, not a newly locked or independently deployed environment. Some shared analytics dependencies may be unnecessary for an Entravision integration that replaces those adapters.

Serve the supplied `portal/static` assets at the paths expected by your host. Preserve Turbo form/frame behavior when adapting the UI. The repository includes source adapters for integration, not deployment automation.

Before live use, exercise the entire estimate, approve, validate, send, readback and manage flow in Entravision's own environment, including account access denial, CSRF rejection, expired authorization, retries and uncertain send recovery. No live platform writes were made while preparing this handoff.
