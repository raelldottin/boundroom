# Performance analysis, December 2026

This report analyses where Boundroom's supervisor spends its time, using Brendan Gregg's methods: the USE method for the machine, workload characterization, CPU profiles, and a check of how cost grows with input size. It found one cost that grew with the queue and the handoff directory together, and fixed it. One `run_next --dry-run` on Gymphant's queue now retires 62% fewer instructions, and the worst case went from quadratic to linear.

It is a snapshot of `main` at `da00f47`. The fix is the pull request that adds this page.

## Headline

| Workload (Gymphant's queue: 842 slices, 875 handoffs) | Before | After | Change |
| --- | ---: | ---: | ---: |
| `run_next.py --dry-run` | 5.23G instructions | 1.96G | −62% |
| `build_context.py --slice-id …` | 4.62G | 2.12G | −54% |
| `operator_status.py` (control: doesn't read handoffs) | 1.87G | 1.86G | −1% |

Each figure is the median of 5 runs, before and after interleaved. Every set of 5 was within ±4% of its median.

How the previous-handoff lookup grows with the number of slices it tries:

| Slices tried | Files opened, before | CPU, before | Files opened, after | CPU, after |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 3,873 | 1.02 s | 875 | 0.24 s |
| 11 | 17,364 | 4.95 s | 875 | 0.18 s |
| 51 | 77,324 | 17.94 s | 875 | 0.19 s |

## Method

**Metric.** The owner's machine was saturated throughout: a load average of 100 to 400 on 18 cores, from iOS simulator and `xcodebuild` work in other repositories. Wall time swung by a factor of ten between identical runs, so it can't compare two versions. Instead, the report uses **instructions retired**, which `/usr/bin/time -l` reads from the CPU's counters for a process. That count doesn't depend on how long the process waits for a core. Git subprocesses count separately, and they were measured on their own.

**Workload.** Gymphant's real queue and handoff directory: a `git clone --shared` of Gymphant at `3f3511b3`, whose synced supervisor matches Boundroom's `main`. The supervisor commands ran read-only (`--dry-run`) in that clone.

**Tools.** Only the standard library and the operating system, because nothing else is approved on the machine:

- `cProfile` for CPU profiles;
- `python -X importtime` for import costs;
- a `git` wrapper on `PATH` that logged every git call with its duration;
- a Python audit hook that counted the files opened.

## USE method: the machine

| Resource | Utilization | Saturation | Errors |
| --- | --- | --- | --- |
| CPU (18 cores) | 100% | Run queue 100 to 400 deep. A Boundroom process had about 20 involuntary context switches for each voluntary one. | none |
| Memory (48 GB) | `run_next` peaks at 75 MB RSS | none seen | none |
| File system | `open()` took 0.6 to 2.3 ms each, mostly off-CPU | none recorded (no `fs_usage` without root) | none |

The CPU saturation comes from outside Boundroom and inflates every wall-clock figure on this machine, including the local gate. It is the reason the suite's timing-sensitive tests flake locally and pass in CI. The cost of opening a file is the finding that matters here: at 1 to 2 ms an open, a process that opens thousands of files pays seconds for it.

## Workload characterization

Where `run_next --dry-run` spent its time before the fix:

| Where | Share | What |
| --- | ---: | --- |
| `build_context.find_previous_handoff` | 56% of wall time | 4,499 handoff files opened, 2,625 schema validations |
| `policy.git_dirty_paths` | 19 to 33% | three git calls. `git ls-files --others` dominates, because it walks the untracked tree. |
| Imports | about 1.2G instructions | pydantic, plus building the contract models |
| Everything else | small | loading and validating the queue, rendering the prompt |

### Finding 1: the previous-handoff lookup reread the directory for every slice it tried (fixed)

`find_previous_handoff` looks for the latest handoff of the slice's dependencies, then of each earlier slice in queue order, until one has a handoff. For each slice it tried, `policy.latest_handoff_for_slice` reopened and parsed every handoff file. A legacy handoff fails validation and is then opened a second time to check the legacy format. Gymphant has 1,872 such re-reads in a single run.

The cost was therefore (slices tried) × (handoffs). The slices tried can be as many as the slices before the current one. That cost grows with both queue size and handoff count, which AGENTS.md asks a change to call out.

**Fix.** `policy.HandoffIndex` reads the directory once, keeping each file's parsed JSON under its `slice_id`. It checks a slice's candidates only when that slice is looked up: first against the legacy keys, which every handoff valid against today's schema also has, and only then against the schema. `find_previous_handoff` builds one index for all the slices it tries. `latest_handoff_for_slice` keeps its signature and its result.

**Result.** It returns the same handoff as before. `test_handoff_lookup_cost.py` keeps a copy of the original scan and compares the two over 60 generated directories:

- valid, legacy, invalid and broken files;
- files that aren't objects;
- numeric slice ids;
- equal timestamps;
- timestamps with colons that make two sort keys equal.

The cost is pinned by a test that counts the files opened and requires each handoff file to be opened exactly once, however many slices the lookup walks back through.

**One behaviour change.** A handoff file that can't be decoded used to raise out of the lookup and stop the run. That covers a file that isn't valid UTF-8 (`UnicodeDecodeError`) and one with an integer of over 4,300 digits (`ValueError`). The code's own comment says one bad handoff mustn't do that. Such a file is now skipped, like a file that isn't valid JSON.

### Finding 2: three git calls to find dirty paths (not changed)

`git_dirty_paths` runs `git diff`, `git diff --cached` and `git ls-files --others`. A single `git status --porcelain -z --no-renames --untracked-files=all` would do the same work in 15 to 25% fewer instructions (1.22 to 1.28G against 1.44 to 1.67G in git). The untracked-tree walk dominates either way.

It was left alone. This function feeds the scope gate, and `git status` and `git diff` read some configuration differently, for example how submodules are reported. A saving of about 8% of a run isn't worth a possible change in what the gate sees.

### Finding 3: imports (not changed)

Importing `run_next` costs about 1.19G instructions, against 0.16G for an empty interpreter. Most of it is pydantic and building the contract models, which every run needs to validate its queue. The only part that could be deferred is `urllib.request` with `ipaddress`, about 0.12G. It is the Hindsight client's HTTP opener in `memory.py`, which the egress guard's tests replace. Changing a security path for about 5% wasn't worth it.

## The gate

`make reusable-check` took 123 to 155 s on CI's Linux runners and 295 s on macOS (run 47599918472). Of that, about 148 s is the test suite, 3,655 tests under xdist. The longest local tests run whole consumer syncs and the mutation harness's toy project (`test_boundroom_sync.py` 11g and 11i, `test_mutate_harness.py`). On this machine those durations are inflated by the load and can't be compared with CI's. CI doesn't record per-test durations, so the gate's critical path couldn't be measured. Adding `--durations` to the gate's pytest call would make it visible.

## Reproducing

```sh
git clone --shared <gymphant> gym && cd gym
# Overlay the Boundroom version under test:
rsync -a <boundroom>/automation/{supervisor,context}/ automation/
/usr/bin/time -l <boundroom>/.venv/bin/python automation/supervisor/run_next.py --dry-run > /dev/null
```
