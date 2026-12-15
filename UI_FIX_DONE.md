# Cockpit UX fixes for Issue #281

- Classic Intent serves its target list from the existing ontology catalog on the isolated Cockpit.
- Start Continuous Run carries the selected BLUEZONE or SPARK profile into the launcher. Switching profiles applies that profile’s prompt, shape and delivery defaults and clears the previous starting point.
- The static Planner topology carries an EXAMPLE badge. The plans registry shows recorded plan states.
- Header destinations wrap into view. The Lab split stacks below 1360px and its tables support horizontal scrolling and keyboard focus.
- The Benchmark ledger names the selected profile and scopes its rows and counts to that hardware and model.

## Verification

- `npm run build` passed with TypeScript and Vite. The patch includes the missing optional validator for the existing `tier1_decode_tok_s` field that blocked the starting build. The five Cockpit npm scripts passed all 24 tests. The frontend package has no general `test` script.
- Offline Chromium at 1280×800 and 1440×900 passed the six regression checks using the built SPA. Classic Intent fetched the real catalog with HTTP 200 and no console errors. The other Studio reads and Lab data used fixtures.
- The offline Cockpit suite passed all 79 tests with `TMPDIR=/tmp`. With pytest fixtures under `/var/tmp`, two path-redaction assertions failed on both the patch and the starting commit `d3f545aa9`.

```bash
env -u BLUEZONE_LIVE -u COCKPIT_UI_AUDIT_URL TMPDIR=/tmp COCKPIT_TEST_BUILT_SPA=1 \
  PLAYWRIGHT_BROWSERS_PATH=/home/tcpuser01/.cache/ms-playwright \
  /home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" \
  tests/factory/test_cockpit*.py tests/factory/test_factory_cockpit_http.py tests/factory/test_cc_factory_cockpit.py
```

Port 19210 and the protected live run were untouched.
