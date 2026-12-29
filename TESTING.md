# Running and diagnosing desktop widget tests

Run the normal suite with `python -m pytest -q`. `pytest.ini` selects
`--capture=sys`: Python output is still captured, and test failures, warnings,
exceptions and tracebacks remain visible. Native output is passed through.
No tests are skipped, retried, or isolated by this setting. Normal cyclic garbage
collection remains enabled.

## Windows Tcl/Tk startup investigation

The local validation runtime is CPython 3.12.14, Tcl/Tk 8.6, pytest 9.1.1,
pygame 2.6.1 (SDL 2.28.4). Repeated startup with pytest's default native file
descriptor capture (`fd`) intermittently reports missing Tcl library files or
`invalid command name "tcl_findLibrary"`. The referenced files exist and can be
read outside the failing startup. Explicit Tcl library paths did not resolve it.

The diagnostic `tests/tk_startup_probe.py` creates and destroys one plain Tk
root per pytest case, without the player, services, image objects, worker threads,
timers, configuration, or environment patches. It is an explicit diagnostic,
not an additional default-discovery test module. Run the same 40 cases with:

```text
python -m pytest tests/tk_startup_probe.py --capture=fd -q
python -m pytest tests/tk_startup_probe.py --capture=sys -q
python -m pytest tests/tk_startup_probe.py -s -q
```

During investigation the `fd` run failed one startup (39 passed); `sys` and
no-capture runs each passed all 40. A loop containing 100 plain roots also passed.
Separate 80-cycle probes passed with retained/dropped root references, environment
patching, SDL initialization/shutdown, and an artwork worker. A 20-test unittest
run repeating the two relevant artwork cases also passed. This identifies the
native capture/Tcl interaction as the startup trigger in this environment,
independent of application test order or resource teardown. It does not prove the
internal native-handle defect or its presence in other Python/Tk distributions.

Pytest documents the capture difference here:
https://docs.pytest.org/en/stable/how-to/capture-stdout-stderr.html
`fd` redirects native file descriptors; `sys` replaces only Python stdout/stderr.
No existing tests assert native captured output. `--capture=fd` explicitly
overrides the configured default and remains available for reproduction.

## Test cleanup

A separate confirmed fixture problem retained destroyed player roots: a Tcl
variable trace held a Python bound method back to the player. Cancelling the
player's `after()` callbacks and stopping its services did not release that root.
Removing the variable traces before dropping the fixture reference did; a weakref
regression test verifies collection on the GUI thread.

`tests/tk_test_support.py` is test-only cleanup. It drains ttk idle work while
widgets still exist, removes variable traces, calls the real application shutdown,
and joins the scan worker. Fixtures then drop root references and collect on the
GUI thread. Explicit close/restart tests use the same cleanup so they do not leave
intermediate Tcl interpreters retained. Application and lyrics behavior are
unchanged. This also addresses late ttk ThemeChanged events in destroyed windows;
it is not presented as the cause of the capture-dependent startup error.

## Process isolation

The original `.test-dependencies/run_isolated.py` remains unchanged. It collects
the normal suite and runs each test once in a fresh process, reporting every
failure and returning nonzero if any test fails. In the bundled local runtime:

```powershell
& 'C:\Users\luisb\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' .test-dependencies/run_isolated.py
```

That helper retains its existing per-child `gc.disable()` behavior. The normal
single-process suite does not disable GC and is the primary validation path;
isolation is retained for comparison and diagnostics rather than as a requirement.

## Phase 3.1 verification

- Focused artwork, widget-manager, lyrics, overlay and placement tests: 86 passed.
- Complete suite in one process, normal GC enabled: 143 passed in 82.53 seconds.
- Complete suite with the unchanged isolation runner: 143 passed in 244.00 seconds.
- Preserved root-only diagnostic with configured capture: 40 passed.
- `git diff --check`: clean.

The safe capture default removes the need for process isolation in this tested
runtime. Native `fd` capture remains an unresolved runtime interaction, available
through the explicit diagnostic override above. Mixed-DPI physical monitors
still merit a manual smoke test; automated presets cover 150%/200% DPI scaling,
negative coordinates and work-area clamping with controlled monitor inputs.

## Phase 4 verification

- Controls, placement and artwork regressions: 49 passed.
- Complete suite in one process, configured capture and normal GC: 168 passed
  in 117.31 seconds, retaining all 143 baseline tests.
- Complete suite with the unchanged isolation runner: 168 passed in 341.51 seconds.
- `git diff --check`: clean.

The new coverage includes native pointer-generated slider events, release-only
seeking, stale generation rejection, failed seek/volume recovery, fractional
external volumes, hidden subscription cleanup, all layouts, independent instances,
minimized-main-window operation, settings restoration and pending shutdown geometry.
The initial full run exposed two Compact width persistence failures caused by
Canvas's DPI-dependent centimeter default width. The thin progress bar now has
no intrinsic width requirement and expands through the layout instead. Those
failures and the reviewed rejected-volume preview issue have regression tests.

## Phase 5 verification

- Combined metadata, controls, artwork, lyrics, overlay, manager, controller and
  placement regressions: 155 passed in 147.91 seconds.
- Final focused metadata coverage, including the subsequent whitespace-title
  regression: 21 passed in 29.65 seconds.
- Complete configured single-process suite, normal GC: 189 passed in 152.47
  seconds, retaining all 168 baseline tests.
- Complete suite using the unchanged isolation runner: 189 passed, zero failed
  in 452.39 seconds.
- `git diff --check`: clean; the new files also have no trailing whitespace.

Metadata coverage includes stopped/empty and paused semantics, active queue tag
refresh without a generation change, rapid/stale track snapshots, missing and
whitespace-only tags, measured long-text ellipsis, stable dimensions across all
layouts, typography/alignment, settings and unknown-option persistence, independent
instances, lock/background-off recovery, manual resizing, negative monitor
coordinates, disconnected monitors, DPI scaling, tiny work areas, subscriptions,
pending callback cleanup, five-widget coexistence, minimized-main-window behavior,
and restart/shutdown geometry flushing.

Test-first failures exposed first-map rendering that waited for a resize delay;
resize rendering now coalesces on Tk idle, with no continuous timer. Independent
review identified saved geometry being clamped using the pre-placement monitor's
DPI. A destination-DPI regression reproduced the enlargement; restoration now
establishes the destination before sizing. A whitespace-only-tag regression also
confirmed that the unchanged-source guard must include the filename fallback.
All three cases pass without changing controller, service or test infrastructure.

Physical mixed-DPI transitions, monitor reconnects and installed-font/glyph
fallback remain manual smoke-test items. The previously documented native `fd`
capture/Tcl issue remains a runtime diagnostic limitation, not a new failure or a
requirement to isolate this suite.
