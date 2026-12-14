"""Offline component checks. Host integration is explicitly outside this gate."""
from pathlib import Path
import os
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
HOST_CHECKS = {
    't_manage_campaign_is_on_the_rail_under_google_ads',
    't_the_manage_page_is_its_own_route_not_studio',
    't_manage_static_bundle_is_on_the_deployed_manifest',
    't_a_google_ads_request_never_carries_a_formatted_account_id',
}

def main():
    failures = 0
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    for name in ['test_optimization_context.py', 'test_optimization_negatives.py',
                 'test_cm_fence.py', 'test_round299.py']:
        result = subprocess.run([sys.executable, str(ROOT/'tests'/name)], cwd=ROOT, env=env)
        failures += result.returncode != 0
    scope = runpy.run_path(str(ROOT/'tests/test_manage_campaign.py'), run_name='handoff_component_checks')
    passed = 0
    for name, fn in sorted(scope.items()):
        if not name.startswith('t_') or not callable(fn):
            continue
        if name in HOST_CHECKS:
            print('UNVERIFIED receiving host integration:', name)
            continue
        try:
            fn()
            passed += 1
        except Exception as exc:
            failures += 1
            print('FAIL', name, type(exc).__name__, str(exc))
    print(f'Management component checks passed: {passed}; host checks unverified: {len(HOST_CHECKS)}')
    print(f'Component failures: {failures}')
    return 1 if failures else 0

if __name__ == '__main__':
    raise SystemExit(main())
