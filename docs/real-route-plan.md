# REAL-ROUTE plan: production per-app system-audio filtering

Status: plan only (2026-10-19). Nothing here opens `Config.ROUTING_HOST_GATE_OPEN`
(`scarecrow/config.py:225`, still `False`). The gate flip is a separate owner
decision after the hardware run in M6.

## 1. Where the code actually stands

The TASKS row says three pieces are missing. The current tree already has all three
in some form:

| Row claim | Current tree |
|---|---|
| No system-capture `PassiveSourceClock` producer | `scarecrow/sys_audio.py:370` `bind_source_clock` builds one; `capture_executor/monitoring.py:529` binds it for `sys`. `system_audio_writer.py:179` calls `clock.acknowledge(...)` after each archive write, so writer-acknowledged envelopes are real, not stubbed. The `scarecrow/tap_routing.py` module docstring ("the actual clock producer ... remain absent") is stale. |
| No real CATap readback mints `catap-readback` | `tap_routing_binding.py:353` `verify_production` reads, sets, and reads back `tdsc` on the owned tap through `LazyCoreAudioTapAPI`, checks aggregate topology (`acom`, `tap#`) and mints a `catap-readback` `BindingReceipt` only when `_declared_native_api` holds. |
| `observed_inventory` has no caller | `tap_routing_owner.py:278` `_prepare_inventory` builds it with `strict_process_observations` and the HAL/workspace subscriptions. |

So the gap is not new CoreAudio code. These are the gaps that keep every path
unreachable:

1. **No qualification producer.** Production code never assigns
   `owner._qualified_app_audio_route = "same-tap"` or `owner._routing_candidate_id`.
   Only tests do (`tests/test_routing_activation.py:364,405`,
   `tests/test_capture_controls.py:605`). Every production path checks this first and
   returns `unavailable` without it: `OwnerTapRouting.reconcile` (`tap_routing_owner.py:177`),
   `admit_owner_boundary` (`routing_activation.py:382`) and `_routing_details`
   (`capture_executor/controls.py:411`).
2. **Inventory bootstrap deadlock.** `app_routing_available()` (`controls.py:57`)
   needs `gate AND _app_inventory.has_provider`. The default `AudioAppInventory()` has no
   provider. The real provider is only swapped in inside `_prepare_inventory`, which
   runs only after qualification and only for a non-All reconcile. The Mac UI hides
   Only/Except while availability is false. Even with the gate open, the user can
   never pick an app, so the provider never gets installed.
3. **No real-hardware evidence** that setting `tdsc` with bundle IDs on an existing,
   live, mic-clocked tap actually filters audio. The README C2.3 list is still pending:
   include/exclude, self playback, helper and conferencing identities, relaunch,
   same-tap and acoustic checks.
4. **The host gate stays closed.** That is intentional.

Already safe, no work needed:

- **All → Only mid-recording.** A recording that starts in All has no boundary
  (`legacy_unqualified`). Changing the routing fields calls
  `OwnerTapRouting.preferences_changed` → `install_boundary`
  (`system_routing_boundary.py:513`), which installs a strict, baseline-restorable
  boundary and fences system audio until readback is admitted. It never records All
  under an Only label.
- **Only → All restore when no filter was ever attempted.** This goes through
  `baseline_restore_reason` (`capture_executor/routing_restore.py:51`), so the
  "Use all apps" click un-fences mid-recording.

## 2. Interim UX (gate closed)

**M0: done, merged.** ROUTING-DEAD-END (`5d2364cd`, in `main`) did the following:

- added `app_routing_available` to the controls snapshot (false in production);
- made the Mac Audio controls offer All only;
- made the app drop a filter queued before readback;
- made a saved Only/Except show "MIC ONLY / System audio off: app filtering unavailable"
  with a one-click "Use all apps" in the popover and on the capture screen.

Tests: `tests/test_capture_routing_availability.py` and
`native/ScarecrowMacTests/ScarecrowCaptureRoutingDeadEndTests.swift` (6 tests).
Saved prefs are never rewritten. INV-6 holds: the fence stays visible and never
silently becomes All.

Residuals:

- **M0b: done (2026-10-19).** `CaptureControlsMixin.update_capture_preferences`
  raises `ValueError("app filtering is unavailable; choose All")` when the change sets
  `routing_mode` to `include`/`exclude` or writes a non-empty bundle list and the owner
  has no app inventory provider. Production has no provider while the gate is closed
  (the only installer, `_prepare_inventory`, needs the never-set same-tap
  qualification), so this is the closed gate's refusal. Keying on the provider rather
  than `app_routing_available()` keeps the guarded intent tests, which inject a
  provider with the gate closed, reachable. **M3 must keep "provider only when the gate
  is open"** or this refusal weakens.
  - Gain-only changes, clearing a list, and `routing_mode: all` are accepted even while
    the stored mode is a filter, so the reset path and gain edits keep working.
  - An existing saved file is never rewritten.
  - This closes the hole for older Mac builds without the availability flag and for any
    other bridge client.
  - Tests: `tests/test_capture_routing_availability.py` (refusal for each filter shape
    with the store untouched; gain and list-clear edits on a saved include; open gate
    with a provider accepts) and the updated
    `tests/test_tap_routing_owner.py::test_production_default_does_not_load_framework_or_promote_fixture`.
    Existing intent tests that save filters now inject `filterable_inventory()`
    (`tests/_native_runtime_support.py`).
  - No Swift change: the current Mac UI never sends a filter while the flag is false,
    and older clients show the refusal through the generic command-error path.
- **Owner action:** the owner's existing include file still needs one click on
  "Use all apps" (by design; we do not touch `.state/capture-preferences.json`).
- **iOS:** has no routing controls (`native/ScarecrowiOS` has no routing fields).
  Nothing is needed there.

## 3. Milestones to make filtering real

Order: de-risk on hardware first (M1). Do not wire the seam before we know macOS
honors the filter. Every Python milestone runs
`SCARECROW_TEST_PYTHON=$PWD/.venv/bin/python bash scripts/run_test_suite.sh` and, where
Swift changes, the headless `native_mvp_gate.py mac` lane. No XCUITest and no screen
capture.

### M1: Host routing spike (answers "does it work at all?")

**Status (2026-10-20): PASSED on the owner's Mac.** macOS 27.0.1, SDK 27.0: include,
exclude and restore of bundle IDs on the live tap read back as written and audibly
changed routing; settle at most 0.1 s; no mic dropout; `processRestoreEnabled` true,
mute 0. Receipt: `.logs/real-route/app-routing-probe-20261020T120157Z-44642.json`
(main checkout). M2 to M5 are a go. The probe was built 2026-10-19 and is run once,
with the owner present:

```
uv run python scripts/hw_app_routing_probe.py --i-understand
```

Run it from the repo root with Scarecrow not recording. The invoking terminal needs
System Audio Recording permission, and the run is audible for about a minute (much of that
is compiling two disposable tone apps). Optional: start a browser tab or a call playing
audio first, so the receipt records which bundle IDs they report. `--player afplay`
uses `afplay` on a generated WAV instead of the tone apps (a bare CLI, so it probably
reports no bundle ID, itself a finding). The receipt lands in `.logs/real-route/` and
the run ends with a PASS or FAIL line per exit criterion.

How the probe maps to the spec below:

- **Players:** two disposable background apps (`player` at 719 Hz, `other` at 1237 Hz)
  with their own bundle IDs, built with `xcrun swiftc` in the scratch dir. The IDs are
  not assumed: each is read back from `strict_process_observations` by the child's PID.
  If a player reports no HAL bundle ID, the include/exclude steps are skipped and the
  identity criterion fails.
- **Grading is per tone band, not broadband RMS.** Other system audio would pollute RMS,
  so each step checks the FFT amplitude at each player's frequency (present at least
  0.015, absent at most 0.002, the same thresholds as the owner qualifier). RMS is still
  recorded. Because both tones play at once, `include(other)` expects the other tone
  present and the player tone absent, a stricter check than "noise floor".
- **Per step:** set via `CATapRoutingBinding.verify_production` (the production
  copy/set/readback path), then an independent read of `tdsc`; 3 s of tap audio;
  settle time (first 0.1 s window after which every tone stays in its expected state);
  mic callback gaps (over `max(0.1 s, 5 callback periods)`) and PortAudio status flags.
  A 1 s stream-startup wait (recorded as `startup_mic`, not graded) and then a 3 s
  baseline with no tone playing run first. `processes` must read back empty only in
  All mode (what production checks); on include/exclude it is recorded as data.
- **Also recorded:** every HAL process row (PID, bundle ID, output active) before
  playback and during each step, dotted-prefix app/helper relations among them, the
  `processRestoreEnabled` / mute readback, and SDK evidence (macOS and SDK versions,
  `CATapDescription.h` hash and which properties it declares, pyobjc version, repo
  commit).
- **Safety:** refuses without `--i-understand`; refuses if a live recording exists or
  liveness cannot be proven (`scripts/active_recordings.py` logic); the original tap
  description is restored and the aggregate destroyed in a `finally` that also covers
  Ctrl-C and SIGTERM; the scratch dir is removed on every exit path.
- **Files:** `scripts/hw_app_routing_probe.py` (flow and CLI),
  `scripts/app_routing_probe_host.py` (real CoreAudio, players, capture),
  `scripts/app_routing_probe_eval.py` (tone analysis and criteria),
  `tests/test_hw_app_routing_probe.py`.
- **Exit status:** 0 all PASS, 1 a criterion failed, 2 refused (no `--i-understand`),
  3 refused (recording live), 130 interrupted.

Original spec:

- **New file:** `scripts/hw_app_routing_probe.py`, an opt-in diagnostic in the style of
  `scripts/hw_mic_recovery_reliability.py`. It is not a gate.
- **What it does:**
  - Runs while Scarecrow is **not** recording (INV-9: no second tap during capture).
  - Creates its own mic+tap aggregate through `audio_tap.create_mic_tap_aggregate`.
  - Binds `CATapRoutingBinding(LazyCoreAudioTapAPI())`.
  - Plays a generated tone through a bundled player (for example, QuickTime Player
    opening a scratch `.m4a`).
  - For All / include(player) / include(other) / exclude(player) / restore-All, it does
    the following:
    - sets `tdsc`;
    - reads it back;
    - measures the tap stream's RMS for 3 s;
    - times how long the change takes to settle;
    - watches for stream glitches or callback gaps on the mic side.
- **Also records:**
  - which bundle ID `strict_process_observations` reports for browser and conferencing
    audio (for example, a Chrome or Safari tab playing audio, and Zoom), and whether an
    app-level bundle ID matches its helper processes;
  - whether `processRestoreEnabled` and mute behavior read back as written.
- **Output:**
  - a JSON receipt under `.logs/real-route/`;
  - scratch audio in a `scratch-dir` that is deleted on exit;
  - nothing written to the recordings library.
- **Gates:** the run is audible and needs System Audio Recording permission for the
  invoking terminal or Python host, so it needs the owner's OK to run once. It is
  otherwise agent-runnable.
- **Exit criteria:**
  - Include and exclude change measured RMS as expected (tone present vs. at the
    noise floor).
  - Readback equals what was written.
  - The mic stream has no dropout.
  - If any of these fail, stop and re-plan. M2–M5 assume they pass.
- **Source rule:** CATapDescription field semantics come from `_DESCRIPTION_FIELDS`
  (`tap_routing_binding.py:81`) and the macOS SDK headers, not from memory. The probe
  logs the SDK header version it ran against.
- **Headless test:** `tests/test_hw_app_routing_probe.py` imports the script with an
  injected fake API. It checks that the script refuses to run without `--i-understand`,
  writes only under `.logs/` and scratch, and always tears down the aggregate on
  error. The runner discovers it as `tests/test_*.py`.

### M2: Same-tap qualification producer (core milestone)

**Status (2026-10-20): implemented; the gate stays closed.**

- `scarecrow/tap_route_qualification.py` holds `qualify_same_tap` (plus an optional
  `cfg=` keyword so the owner's config supplies the gate) and `candidate_id`
  (SHA-256 over length-prefixed tap UUID, aggregate UID, generation and build id,
  cut to 40 hex characters; the build id is `scarecrow-<__version__>`).
- `OwnerTapRouting` gained `clear_qualification`, `qualify` and `requalify_in_place`.
  `CaptureExecutor._make_aec` clears first, then binds and qualifies the new handle.
- Clearing sites: `_make_aec`, start (and failed-start cleanup), `_stop_impl` and
  terminal retirement, topology refresh (start and rollback), input-switch rebuild
  (start and discard), AEC tier 1 (clear, then re-qualify the same handle), tier 2
  (clear, re-qualify through `_make_aec`, clear again on failure), segment rotation
  (clear, then re-qualify the same handle) and `close_capture_controls`.
- Known limits, both fail closed. Rotation and tier 1 keep the tap, so they
  re-qualify it, but a tap whose `tdsc` is already filtered no longer reads as the
  global baseline and stays unqualified for the rest of that recording. An
  input-switch rebuild lets the new AEC allocate its own aggregate, so no handle
  exists at `_make_aec` time. M4 closed that half, and topology refresh now
  re-applies the saved filter too: see the M4 status block.
- Tests: `tests/test_tap_route_qualification.py` (producer, strict fakes) and
  `tests/test_tap_route_clearing.py` (executor rigs).

- **New module:** `scarecrow/tap_route_qualification.py`, so that
  `tap_routing_binding.py` (639 lines) and `capture_executor/monitoring.py` (630 lines)
  stay under 800.
- **Function:** `qualify_same_tap(handle, api, *, capture_generation, build_id)` returns
  `(route, candidate_id)` or `None`. It returns a value only when all of these hold:
  - the host gate is open (checked first, so a gate-closed `main` makes **zero** new
    HAL reads and behaves exactly as today);
  - `_declared_native_api(api)`;
  - `api.supports_bundle_routing()` (macOS 26 or later);
  - the handle is the `MicTapHandle` this process allocated;
  - `aggregate_composition` shows exactly the mic sub-device plus this tap UUID;
  - the tap's initial `tdsc` reads back as the global, empty-exclude description we
    created.
- **Candidate id:** 40 hex characters, derived from tap UUID, aggregate UID, capture
  generation and build id. It matches the `BindingReceipt.candidate_id` checks in
  `routing_activation.binding_reason`.
- **Call site:** `CaptureExecutor._make_aec` (`monitoring.py:532`), next to
  `_tap_routing.bind_existing`, as a two-line call.
- **Clearing:** the route and candidate id are cleared on every tap or aggregate
  teardown, rebuild, rotation, recovery tier and close, before any new handle is bound.
  A stale candidate must never qualify a new tap.
- **Headless tests:** new `tests/test_tap_route_qualification.py`.
  - The gate closed means no API call at all (strict mock).
  - A substituted API method yields `None`.
  - macOS earlier than 26 yields `None`.
  - Topology with two taps, a wrong master, or a foreign tap UUID yields `None`.
  - A readback mismatch yields `None`.
  - Teardown, rebuild, rotation and recovery each clear the route. Reuse the
    `tests/test_app_aec_routing_teardown_rebuild.py` and
    `test_app_aec_routing_recovery_tiers.py` rigs.
  - The candidate id changes across capture generations.
  - The runner discovers the file; no registration step.

### M3: Production inventory at startup (fixes the bootstrap deadlock)

**Status (2026-10-20): implemented; the gate stays closed.**

- `OwnerTapRouting.install_production_inventory` runs from `bind_runtime` and builds
  the one production inventory through `_build_production_inventory` (observers
  attached with `start(refresh=False)`, no HAL query). It installs only when the
  host gate is open, the bound API reports `supports_bundle_routing()`, the adapter is
  not a fixture, and the owner's inventory has no injected provider; a failed attach
  keeps the provider-less default (filters stay hidden). The lazy swap in
  `_prepare_inventory` is gone: it now only refreshes the installed cache under
  COMMAND admission.
- `app_routing_available()` requires gate, provider and `supports_bundle_routing()`.
- Idle refresh: `refresh_capture_inventory` (registered on the base executor) runs
  inside the calling `capture_snapshot` or `capture_inventory` command's own COMMAND
  lease, only when idle and the cache is not available. No new wire command and no
  dispatch from observer callbacks, which still only invalidate and mark work.
- Wire surface unchanged (`runtime_protocol.py` and `native_bridge/framing.py` not
  edited; the wire-surface check matches).
- Tests: `tests/test_production_inventory_bind.py` (new), extended
  `tests/test_capture_routing_availability.py`; `tests/test_routing_activation.py`
  fixture now installs at bind. `tests/conftest.py` fails any test that reaches the
  real HAL or NSWorkspace observers.
- Known limit (closed 2026-10-20, gap c): the list used to go stale while recording
  in All mode. `refresh_inventory_for_read` (renamed from `refresh_idle_inventory`)
  now runs in an admitted snapshot read while idle or recording, throttled to one
  query per `ACTIVITY_REFRESH_INTERVAL_SECONDS` by `InventoryReadRefresh`
  (`scarecrow/inventory_read_refresh.py`). An activity-only change goes through
  `AudioAppInventory.refresh_activity`, which republishes `output_active` without
  moving revision or generation, so no applied receipt is revoked and no routing
  refresh is requested. A stale or drifted cache is refreshed in full only when
  idle or in All mode with nothing applied; a filtered recording leaves it to the
  observer-requested reconcile (drift the observers missed invalidates and requests
  like them). No CoreAudio output-activity listener exists, so the cadence is read-driven.

- **Install point:** in `CaptureControlsMixin.bind_runtime` (`controls.py:35`), when
  the gate is open and `LazyCoreAudioTapAPI().supports_bundle_routing()`, install the
  production `observed_inventory(strict_process_observations, subscribe_process_list,
  subscribe_workspace, on_change=request_refresh)`. Use `start(refresh=False)` so no
  HAL query runs in the bind path.
- **Retire the old path:** remove the lazy swap in `_prepare_inventory` and keep a
  single construction helper. Do not keep both paths.
- **Idle refresh:** refreshes run only under owner COMMAND admission. Add an admitted
  `refresh_capture_inventory` path to the existing command or poll worker, so the
  picker can list running apps while idle.
- **Availability:** `app_routing_available()` additionally requires
  `supports_bundle_routing()`, so hosts before macOS 26 keep filters hidden even with
  the gate open.
- **Wire format:** check that the snapshot and inventory payloads already flow without
  touching `runtime_protocol.py` or `native_bridge/framing.py`. Both are checked by
  the semantic wire surface (`benchmarks/_pipeline_qualification/wire_surface.json`).
  Comment-only edits pass; if a wire behavior change turns out to be unavoidable, stop:
  regenerating that expected surface needs owner approval.
- **Headless tests:** extend `tests/test_capture_routing_availability.py` and
  `tests/test_audio_app_inventory.py`.
  - Gate closed: `has_provider` is false and no subscribe call happens (strict mocks
    for `subscribe_process_list` and `subscribe_workspace`).
  - Gate open on an injected macOS 26 host: the provider is installed at bind, not at
    reconcile, and availability is true.
  - An injected macOS 25 host gives availability false.
  - An observer callback invalidates the inventory and requests a refresh without
    querying.
  - The idle admitted refresh populates the snapshot.
  - Close unsubscribes, and retained callbacks are fenced.

### M4: End-to-end headless chain at the executor level

**Status (2026-10-20): implemented; the gate stays closed.**

- **Coverage audit (before writing).** `tests/test_tap_routing_owner.py` drives the
  owner with a fixture adapter or a hand-built `SimpleNamespace` owner.
  `tests/test_routing_activation.py` checks provenance, capability decisions and a
  synthetic writer epoch on a fake owner. `tests/test_capture_controls.py` runs the
  Only, recovery and verified-All chain, but forges the receipt by patching
  `binding_reason`, so it never reaches `catap-readback`. None runs a real
  `CaptureExecutor` with the real `SystemAudioWriter` acknowledgement and a native
  receipt, so no test could show `applied` end to end. Several single links already
  had unit coverage (readback mismatch, substituted API, stale context, inactive
  writer barrier); M4 adds only the executor-level versions.
- **New test:** `tests/test_real_route_chain.py` on the native pipeline harness with
  `Config(ROUTING_HOST_GATE_OPEN=True)` (the module default is asserted untouched).
  It covers the Only(app) chain through the writer acknowledgement to `applied`
  include, Only then All restore, every negative below, and the input switch.
- **Test-only provenance seam** (in that module only): the five
  `LazyCoreAudioTapAPI` methods are replaced by an in-memory fake HAL and re-frozen
  into `_DECLARED_API_METHODS`; the harness's stand-in allocator is matched by
  setting `audio_tap._active_mic_tap_handle` when the owner binds a handle.
  `_declared_native_api`, `qualify_same_tap` and `verify_production` run unmodified,
  and the substituted-API case proves a further override still loses provenance.
- **Negative cases:** no qualification, gate closed, substituted API, inventory
  revision bump, preferences revision bump, capture generation bump, writer thread
  dead, readback mismatch, and restoration failure (readback mismatch and a failing
  setter). Each leaves the strict boundary fencing system audio, `applied` and
  `receipt` empty, and a visible error.
- **Input-switch fix (M2 follow-up).** The switch commit now clears, binds and
  qualifies the replacement AEC's own aggregate, and the rollback path does the same
  for the restarted old AEC (stopping an AEC destroys its aggregate, so its restart
  allocates a new one). With a strict boundary present it also requests a refresh so
  the next poll re-applies the saved Only/Except filter to the new, fresh tap;
  without that request the new tap would stay global while the fence stayed up.
  Rotation and tier 1 clear then re-qualify the kept tap against the last
  verified filter (owner decision (a), below). Topology refresh now does the same: after commit it requests a refresh
  only when the new tap qualified and a strict boundary exists
  (`_request_routing_refresh_if_qualified`, shared with the input-switch path), so a
  saved filter is re-applied and a closed gate adds no work. The strict fresh
  system source no longer needs `boundary.fresh_proof()` there: like startup, topology
  resumes from a proof only for the legacy injected-provenance fixture (which still
  raises when the proof is missing). Owner-admitted intake (provenance None) binds
  the fresh source and leaves it fenced until the post-commit refresh re-admits it.
  Before this fix a strict topology refresh always aborted. Rotation already tolerates
  a missing proof and is unchanged.
- **Docs and gate:** stale docstrings in `tap_routing.py` and
  `OwnerTapRouting.reconcile` now name the M2 producer. The chain test
  `test_filter_failure_fences_system_audio_and_never_applies_all` is in the INV-6
  `gate_test` list.
- **Merge note:** the chain test runs on top of M3. With the gate open it uses the
  production inventory installed at bind (observers and the process listing are
  injected); it adds a stand-in provider only where the gate is closed.

- **Executor test:** one test drives a fake-HAL `CaptureExecutor` with an injected
  `Config(ROUTING_HOST_GATE_OPEN=True)` instance (never the module default) through:
  - start in All;
  - Only(app) → boundary installs;
  - reconcile → readback;
  - `admit_owner_boundary` → writer barrier → real `SystemAudioWriter` acknowledgement;
  - `_routing_details` reports `applied` for `include`.
- **Native provenance in tests:** a test-only seam marks the fake API as native. It must
  live in the test module, not production, and must not weaken `_declared_native_api`.
- **Negative cases,** each of which must leave system audio fenced with a visible
  error and never `applied` All:
  - no qualification;
  - gate closed;
  - substituted API;
  - inventory revision bump mid-reconcile;
  - preferences revision bump;
  - capture generation bump;
  - writer thread dead;
  - readback mismatch;
  - restoration failure.
- **Coverage audit:** first check the existing coverage in
  `tests/test_tap_routing_owner.py` (20 tests), `tests/test_routing_activation.py` (22)
  and `tests/test_capture_controls.py`. Add only the missing executor-level path.
- **Stale docstrings:** fix the docstrings in `tap_routing.py` and
  `tap_routing_owner.reconcile` ("Phase 2 does not set this capability") to name the
  M2 producer.
- **INV-6 gate test:** add one gate test to the INV-6 `gate_test` list if it proves the
  "filter failure fences, never All" rule end to end.

### Owner decision (a): rotation and AEC tier 1 with a filter applied

**Status (2026-10-20): decided by the owner: Option 1, keep qualification;
implemented.**

- **Before the decision.** Segment rotation (every `SEGMENT_DURATION_SECONDS`, 60 min by default)
  and an AEC tier-1 restart keep the same tap and aggregate, but
  `requalify_in_place` clears qualification and re-runs `qualify_same_tap`, whose
  last check wants the untouched global baseline. A tap that is filtered no longer
  reads that way, so it stays unqualified, the old receipt's candidate id no longer
  matches, and system audio stays fenced (picker: failed) until Stop. The user
  cannot recover mid-recording: switching back to All also needs a qualified tap.
  Only an input switch or topology rebuild (a new tap) re-qualified.
- **Fixed regardless (2026-10-20).** A rotation on a tap that is back at the
  baseline (Only, then All) used to leave the new segment's writer fenced for the
  rest of the recording, because nothing requested the re-admitting reconcile.
  A committed rotation now calls `_request_routing_refresh_if_qualified`, as
  topology refresh and input switch do. Gate closed: no request, no HAL call.
- **Option 1 (chosen): keep qualification for the same tap.** In
  `requalify_in_place`, accept a tap whose `tdsc` reads back exactly the
  description this process last verified (`_expected_binding`: same tap UUID,
  bundle set and exclusive flag), with the aggregate composition re-checked (mic
  plus this tap only) and every other `qualify_same_tap` check unchanged. The
  candidate id is unchanged by construction (generation only moves at start), so
  the old receipt must not be trusted on its own: the change also clears the
  receipt and requests a refresh, so a new reconcile re-verifies the readback and
  re-admits through the new segment writer's acknowledgement. System audio is
  fenced only from the rotation until that reconcile (one poll). Tests: a filtered
  recording crosses a rotation and is re-applied, fenced in the gap, never All; a
  `tdsc` that differs from the last verified one stays unqualified; a different
  tap UUID stays unqualified; tier 1 behaves the same; gate closed makes zero HAL
  reads.
- **As built.** A successful reconcile records a `VerifiedDescription` (tap UUID,
  bundle ids, exclusive). `requalify_in_place` passes it to `qualify_same_tap`
  only while the filter is non-baseline and a receipt is held; `tdsc` must match
  it exactly with restore on and mute off, and the process list must stay empty.
  On success the receipt is dropped and a refresh requested, so the fence holds
  until the next poll's reconcile. A second rotation before that reconcile finds
  no receipt and fails closed. Tests: `tests/test_real_route_rotation.py` and the
  `VerifiedDescription` cases in `tests/test_tap_route_qualification.py`.
- **Option 2 (not chosen): keep fail-closed.** No code change. M6 step 14 then passes only if
  the UI names the failure at the rotation, and long filtered recordings lose
  system audio after the first hour. README and the picker would need to say so.

### M5: Picker identities and UX (Mac, CLEAR)

**Status (2026-10-20): implemented; the gate stays closed. Browser and conferencing
helpers are not yet observed on hardware (M6 verifies Chrome, Zoom, Meet).**

- **Grouping, derived from data.** The HAL observation has no path, so
  `scarecrow/app_bundle_resolver.py` adds one: libproc `proc_pidpath` gives the
  executable path, the outermost `*.app` component names the containing bundle, and
  its `Contents/Info.plist` gives the row's bundle id and display name (read once
  per bundle per pass, best effort). `strict_process_observations` attaches
  `app_bundle_id` and `app_name` to each `AppObservation`; an injected API gets no
  resolver unless it supplies one, so tests never touch real processes. No helper
  bundle id is listed anywhere. The wire files are untouched (the wire-surface
  check matches); the new `name` and `helper_bundle_ids` keys ride inside the
  existing inventory app dicts.
- **Real-process check (read-only, 2026-10-20).** The resolver, run on live Signal
  and Slack pids, maps Signal's `Signal Helper` and `Signal Helper (Renderer)`
  processes (the M1 receipt's `org.whispersystems.signal-desktop.helper` and
  `.helper.Renderer`) to `org.whispersystems.signal-desktop`, and Slack's helpers
  (`com.tinyspeck.slackmacgap.helper`) to `com.tinyspeck.slackmacgap`. Signal's
  parent id was never observed in the HAL list, so the row's id comes from the
  bundle, not from an observed process.
- **Routing set.** One picker row is the top-level app. Preferences keep only the
  top-level id. `AudioAppInventory.routing_bundle_ids` expands it inside
  `compile_description` to that id plus every observed helper bundle id (and is
  fenced to the inventory revision); the tap readback compares the full set. A
  helper that appears later changes the next description through the existing
  process-list refresh. `_routing_details` publishes the pick through
  `selection_from_routing`, because the Mac wire validator requires the applied
  selection to equal the saved one. A partial readback is shown as raw ids, never as
  the app applied. A group with any process of our own bundle is unselectable, and
  its ids join the self set.
- **Picker UX (CLEAR 2, 4, 7, 12).** One status line: "App selection applied",
  "Updating app selection…", or "App selection failed: system audio off" (the old
  "active" and "failed; system audio unavailable" wording is gone from the Mac app,
  tests and the UI-test source). Failure alone uses the error color. The echo note
  is one line replacing the old one: "Playback left out of system audio may echo
  into the microphone." Rows show the app name, with the bundle id only when no name
  is known, and "includes N helpers". Missing selections, unknown activity and
  unavailable rows still show. Activity is worded "at last check". (Gap c, later:
  every snapshot read now re-checks activity, idle or recording, and the line reads
  "Activity updates when you press Refresh.", since the Mac re-reads only on
  Refresh, a control change or a reconnect.)
- **Tests.** `tests/test_audio_app_grouping.py`, `tests/test_app_bundle_resolver.py`
  and a helper case in `tests/test_real_route_chain.py` (include and exclude);
  Swift: `ScarecrowCaptureRoutingPickerTests`, a mounted-popover test in
  `ScarecrowCaptureRenderTests` and a wire-validation test in
  `ScarecrowCaptureColdStartRoutingTests`. No XCUITest ran;
  `ScarecrowMacVisibleJourneys.swift` has the new status strings but was not run.
- **Left for M6:** real Chrome, Zoom and Meet grouping; whether an audio helper
  that starts after the pick is routed in time (the next process-list refresh
  re-applies, but the interval is unmeasured).

- **Grouping (original spec):** use M1's helper findings to decide how one picker row maps to bundle
  IDs. For example, does "Google Chrome" need its helper bundle IDs, and do Zoom and
  Teams helpers play the call audio? Grouping, if needed, lives in Python
  (`audio_app_inventory.py`, 449 lines), so the readback compares the full set. The Mac
  picker only shows rows.
- **Picker states:** the picker keeps showing missing selections, unknown activity and
  unavailable rows (README contract). Add an "applied / updating / failed (system audio
  off)" status line, using the existing `_routing_details` states.
- **AEC disclosure:** filtering changes the AEC reference. Show a one-line note in the
  filter popover: unselected playback may echo into the mic.
- **CLEAR:** read `~/.agent/skills/clear/SKILL.md` before any UI change.
- **Headless tests:**
  - Python grouping tests in `tests/test_audio_app_inventory.py`;
  - Swift view-model and render tests in `ScarecrowCaptureRenderTests.swift` and
    `ScarecrowCaptureColdStartRoutingTests.swift` for the applied, updating, failed and
    helper-grouped rows.
  - No XCUITest.

### M6: Owner hardware run (justifies opening the gate)

Owner runbook with exact commands and three added steps (rotation, late helper):
`docs/real-route-m6-runbook.md`.

- **Setup:**
  - an installed **candidate build** whose only difference from `main` is
    `ROUTING_HOST_GATE_OPEN = True`, built from a local, unpushed branch;
  - host on macOS 26 or later (current host: 27.0.1);
  - System Audio Recording permission granted to Scarecrow.
- **Duration:** about 90 minutes, attended. The recordings go to the owner's library,
  so the owner chooses when to run it.
- **Evidence:** each step records a pass/fail line in `.logs/real-route/owner-run.json`
  with the recording id. Audio checks use `scripts/analyze_capture_quality.py` RMS on
  `audio_sys` spans where a tone is involved.

| # | Step | Pass when |
|---|---|---|
| 1 | Fresh All recording, no filter | Unchanged from today; no inventory dependency |
| 2 | Only = conferencing app (Zoom or Teams call), Music playing | `audio_sys` holds call audio; Music tone absent (at the noise floor); UI shows applied |
| 3 | Except = Music during the same call | Call present, Music absent |
| 4 | Scarecrow's own playback (any in-app audio) | Never captured in any mode |
| 5 | Browser call (Meet in Chrome or Safari): Only = browser | Call audio captured, so helper identities resolve |
| 6 | Quit and relaunch the filtered app mid-recording | Routing holds by bundle ID after the PID changes, or fences visibly; never All |
| 7 | App launched after recording start appears in the picker | Inventory updates live |
| 8 | Only → All mid-recording | Same-tap restoration readback; system audio resumes; no new tap (INV-9) |
| 9 | Mic or device change (AirPods connect) with a filter active | Tap rebuild re-qualifies and re-applies, or fences visibly |
| 10 | Revoke System Audio Recording mid-filter, then relaunch | MIC ONLY fence with a reason; never silent All |
| 11 | Relaunch Scarecrow with a saved Only | Filter applied at start before system frames are admitted |
| 12 | Speakers, no headphones: call plus excluded Music | Mic transcript has no excess echo vs. All baseline (subjective plus AEC residual metric) |
| 13 | Stop, then Batch B processes the recording | `archive_spans.json` shows the routing-revision context change; no unknown spans beyond the policy switch |

All 13 must pass. Any "fences visibly" outcome counts as a pass only if the UI named
it.

### M7: Gate flip (owner decision, separate commit)

- **One commit:** set `ROUTING_HOST_GATE_OPEN = True`, plus `CHANGELOG.md` (minor bump),
  the README "App-audio routing" paragraph, and the INV-6 and INV-9 rationale text
  ("global production host gate remains false" → accepted on <date>, run receipt path).
- **No mixing:** not part of any milestone above and not bundled with code changes.
- **Rollback:** revert that one commit. M0's dead-end UX takes over again automatically.

## 4. Constraints carried through every milestone

- **Hard limits:** do not touch real recordings or `.state/capture-preferences.json`;
  no XCUITest or screen capture before M6.
- **Wire-checked files:** `runtime_protocol.py`, `native_bridge/framing.py`,
  `scarecrow/__init__.py`, `meeting_types.py` and `mic_speaker_defaults.py` are covered
  by the semantic wire surface. Comment-only edits pass; wire behavior changes fail
  until `benchmarks/_pipeline_qualification/wire_surface.json` is deliberately
  regenerated. No milestone plans to change their wire behavior, and any need to do so
  becomes an owner question.
- **File size:** 500-line target, 800 ceiling. `recorder.py` is at 791 and gets no
  additions (the system path lives in `sys_audio.py` and executor modules anyway).
- **Test registration:** `scripts/run_test_suite.sh` discovers every `tests/test_*.py`;
  check the file-count delta in its summary line.
- **Documentation:** each milestone updates the README routing paragraph where behavior
  changes and adds a HISTORY entry (main checkout).

## 5. Effort

| Milestone | Agent effort | Notes |
|---|---|---|
| M0b server refusal | done | Shipped 2026-10-19 |
| M1 host spike | 1 day + one short attended permission/audio OK | Go/no-go for the rest |
| M2 qualification producer | 2 days | Biggest wiring risk: clearing across rebuild, rotation and recovery |
| M3 startup inventory | 1–1.5 days | |
| M4 executor chain | 1–1.5 days | Smaller if existing tests already cover most links |
| M5 picker and helpers | 1–2 days | Depends on M1 helper findings |
| M6 owner run | ~90 min attended + 1–2 days fix buffer | |
| M7 gate flip | 0.5 day | Owner-authored |

Total remaining: about 7.5–10.5 agent-days plus two attended sessions (M1 permission/audio OK, M6
run). The range depends mainly on M1:

- If bundle routing on a live tap does not filter, or helpers do not match, M2–M5
  change shape (for example, a per-app tap design, which INV-9 currently forbids), and
  this plan is re-cut.
- If M1 passes cleanly, expect the low end.
