# Contributing to foldsim

This page says how to make a change to foldsim and how to report a result.
It assumes you have built foldsim as in [README.md](README.md) and read
[docs/getting_started.md](docs/getting_started.md). The documentation index
is [docs/README.md](docs/README.md).

## 1. What a change may be

foldsim compiles any SystemVerilog design into a simulator. A change must
keep it that way:

- **Generic code only.** No code specific to one target design. A target
  keeps its own glue (its wrapper, the classes it folds, its image flow and
  host runtime) in its own repository; see the end of [README.md](README.md).
- **Real fixes and real features.** Fix a defect at its cause, or add a
  feature a hardware simulator needs. Do not add a special case, a
  workaround or a mode whose only purpose is to make one design or one test
  pass.
- **Exact by construction.** A folded simulator must equal the unfolded RTL
  on every target cycle. A change that trades exactness for speed or area is
  not accepted.
- **The code wins over the docs.** When you change behaviour, update the
  document that describes it in [docs/](docs/README.md) in the same change.

## 2. Branches and commits

- Branch from `main`. Name the branch by the kind of change:
  `feature/<topic>`, `fix/<topic>`, `docs/<topic>` or `exp/<topic>` for an
  experiment that may never land.
- Keep one topic per branch. Merge it into `main` with a merge commit whose
  subject says what the branch brings, as in
  `Merge fix/uram-read-copies: an ultra RAM read through several ports is one copy per read port`.
- **Commit subjects** name the area, then the change in plain words, in the
  style of the history (`git log --oneline`):
  - `shell: a drain-then-reset the host can ask of the kernel`
  - `fold-static: an ultra RAM read through several ports is one copy per read port`
  - `flow/v80: per-SLR pblocks, impl strategy, stop-after and synthesis pre-hook`
- **Commit identity.** Author and committer are you, under your real name
  and one stable email address. Set them once with `git config user.name`
  and `git config user.email`, and use the same address for every commit.
  Add a `Co-Authored-By:` trailer when a tool or another person wrote part
  of the change.
- **Never rewrite published history.** Add a new commit instead of
  amending one that others may have.
- **Comments and messages name what they mean.** Do not write internal task,
  ticket or session names, personal paths or dates of incidents into code,
  comments, test names or commit messages.
- **Submodule bumps** of `third_party/beacon` are their own commit, with the
  old and new commit in the subject, as in
  `third_party/beacon: a0b0fd7 -> f28fec7 (beacon-validate-rom requires numpy)`.

## 3. Tests to run before a change

Every change runs the three suites from [README.md](README.md), step 5:

```sh
ninja -C build check-foldsim check-foldsim-shell check-beacon
```

Read the summary, not only the exit code. Tests that need a tool you do not
have (Verilator, `tclsh`, a TOML reader, SciPy, numpy) are reported
*unsupported*, not failed. A change is tested only when the suites it
touches ran. `check-foldsim-shell` exists only when CMake found Verilator
(`shell/CMakeLists.txt`).

Then, by the area you changed:

| You changed | Also run | Add a test in |
|---|---|---|
| A pass in `lib/Transforms` or its options in `include/foldsim/Passes.td` | The demo gate (below) | `test/Transforms` (`foldsim-opt` and `FileCheck`) and, if the simulator's behaviour changes, `test/Simulation` |
| The driver `tools/foldsim/foldsim.py` or the manifest reader `foldsim_manifest.py` | The demo gate | `test/Driver`; a new or changed option's help text must keep `test/Driver/help.test` passing |
| The image flow (`tools/foldsim/foldsim_flow.py`, `tools/foldsim/flow/`) | — | `test/Driver` (the `flow-*.test` files) |
| The kernel shell `shell/rtl` | `check-foldsim-shell`, and the Beacon screen of the kernel (§4) | `shell/test` or `test/Simulation` |
| The cost or fit model (`foldsim_cost.py`, `foldsim_storage.py`, `foldsim_fit_bound.py`, ...) | — | `test/Driver` (the `cost-*.test` files) |

The demo gate, from [README.md](README.md), step 6:

```sh
cd examples/picorv32-array
./fetch.sh                         # PicoRV32 at a pinned commit, into upstream/ (unmodified)
RISCV_PREFIX=riscv64-unknown-elf- ./gate.sh ../../build/bin out 100000
```

Every line must say `MATCH`, and `II = 6` must not change unless your change
is meant to change the schedule. For a larger design, gate it the same way
with `tools/foldsim/foldsim_gate.py`, with stalls and bubbles; see
[docs/verification_guide.md](docs/verification_guide.md).

## 4. Beacon and lint rules

**Beacon, before and after every RTL change.** foldsim's own RTL (the shell
in `shell/rtl`) and every simulator it generates are screened for logic
depth with [Beacon](docs/beacon_integration.md) before synthesis:

- Screen the generated simulator or the kernel before the change and after
  it, and compare the end points by logic level.
- An end point at **12 levels or more** is a finding. Fix it (pipeline,
  retime, register the crossing), or accept it in writing with its reason
  and its evidence, for example an out-of-context Vivado run that closed
  timing at the target clock.
- A change must not add an end point at 12 levels or more without such a
  reason.

This rule is a review rule. No foldsim tool refuses a netlist for its depth
(`kZeroLinkLevels = 12` in `lib/Transforms/StaticFold.cpp` limits only one
scheduling choice, on foldsim's own estimate). Beacon reports depth; the
reviewer applies the rule. The commands are in
[docs/beacon_integration.md](docs/beacon_integration.md).

**Screen before Vivado.** A design does not go to Vivado before its checks
pass: the Verilator gate, Beacon, the fit gate and the SLR checks
([docs/cost_model.md](docs/cost_model.md),
[docs/multi_slr.md](docs/multi_slr.md)). Vivado is for winners, not for
finding bugs.

**Lint.** The shell's tests lint their modules with Verilator `-Wall`
(`--lint-only -Wall` in `shell/test/Makefile`) and build the C++ test
benches with `-Wall -Wextra -Werror`. A shell change keeps them clean: no
new warning, and no `lint_off` without a comment that says why.

**AXI.** A shell change keeps the AXI rules listed in
[docs/shell.md](docs/shell.md): an offered VALID is never withdrawn, nothing
on the AXI side of a controller is reset with transactions in flight, and
every SLR crossing is flop to flop.

## 5. How a result is reported

A result is a number with its origin. Report it so that anyone can find the
log it came from:

- **Say where it ran.** Every number carries one label:
  - **V80 card**: the image ran on a card;
  - **Verilator gate**: folded simulator against unfolded RTL in Verilator;
  - **Vivado**: from the implementation reports;
  - **Compiler**: printed by `foldsim` or `foldsim-opt`.
  An estimate (cost model, Beacon) is labelled as an estimate and is never
  reported as a measurement.
- **Take numbers from the logs.** Copy them from the gate log, the card
  run's output or the Vivado report. Do not retype them from memory.
- **Give the whole set:** the design and its configuration, the commit of
  foldsim and of the target, the [II](docs/glossary.md#ii), the measured
  [H](docs/glossary.md#h), the kernel clock and whether routed timing met it,
  [ns per target cycle](docs/glossary.md#ns-per-target-cycle), and for each
  application the reference and simulator counts and the number of runs
  (for example `10/10 EXACT`).
- **Report failures too.** A run that froze, timed out or did not match is
  part of the result. Give its count next to the passes, as in `31/32 EXACT`.
- **Clocks.** An image runs at the clock its routed timing met. If that is
  below the clock it was built for, say so and give both.
- **Last known good.** For each configuration, keep the last image that
  passed on the card as the [last known good](docs/glossary.md#lkg). A new
  image replaces it only when it is EXACT on the card and at least as fast
  in ns per target cycle.
- **Update the docs.** Released results go in
  [docs/results.md](docs/results.md), and new limits in
  [docs/limitations.md](docs/limitations.md).

## 6. Card safety

Before you run anything on a V80, read
[docs/v80_bringup.md](docs/v80_bringup.md). In short: never program over a
hung kernel, drain and reset it first with the
[drain-then-reset](docs/glossary.md#drain-then-reset); and stop every card
action after the first failed design write.

## 7. License

foldsim is under the Apache License v2.0 with LLVM Exceptions (`LICENSE`).
By contributing you agree that your contribution is under the same license.
