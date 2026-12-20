# foldsim documentation

These documents describe foldsim as of this release. Each one names the
files it describes, so you can go from a statement to the code. New to
foldsim? Read [getting_started.md](getting_started.md), then
[architecture.md](architecture.md). Terms are defined in
[glossary.md](glossary.md).

## 1. Users: running foldsim

| Document | Covers |
|---|---|
| [getting_started.md](getting_started.md) | Build foldsim against CIRCT, run the tests, and fold and gate the PicoRV32 demo end to end. |
| [driver_reference.md](driver_reference.md) | The `foldsim` command line: classes and fusion, copies, the source list, the manifest, the outputs and exit codes. |
| [flow_guide.md](flow_guide.md) | From a simulator to a V80 image: `foldsim_flow.py`, the platform descriptor, the V80 hooks, floorplan and memory ports. |
| [cards.md](cards.md) | What every card shares and what is per card (V80 with SLASH, U55C with Vitis), and an XRT (U55C) image from build to run. |
| [hbm_bandwidth.md](hbm_bandwidth.md) | How virtual memories reach HBM on each card, what limits a controller, pools and K, per-channel masters on XRT cards, and reading the telemetry to find the bound. |
| [verification_guide.md](verification_guide.md) | How a simulator is shown exact: the Verilator gate, the H check, stressed memory, and how to read a gate log. |
| [profiling.md](profiling.md) | Profiling the target out of band (`-DFOLDSIM_PROFILE=ON`, `foldsim --profile`): events and observers, sampling and the stream, traces, triggers, asserts and prints, snapshots and replay, the simulator's self-profile, the host tools, and what it costs. |
| [porting_a_design.md](porting_a_design.md) | What a design must provide to be folded, the black-box and memory rules, and the common failure messages. |

## 2. Architecture: how it works

| Document | Covers |
|---|---|
| [architecture.md](architecture.md) | The FAME-5 model: classes, copies, threads, static schedules, II and H, the token fabric and hierarchical folding. |
| [passes.md](passes.md) | Each pass in the order the driver runs it, with its options, invariants and tests, and the helpers of the static fold. |
| [state_and_memory.md](state_and_memory.md) | Where simulated state lives (registers, LUTRAM, block and ultra RAM, HBM) and the virtual-memory controllers and static ports. |
| [shell.md](shell.md) | The kernel shell in `shell/rtl`: the register map, control and memory endpoints, the token plumbing and the drain-then-reset. |
| [multi_slr.md](multi_slr.md) | Folding across SLRs: SLR groups, registered crossings, SLL budgets, the floorplan and the SLR checks. |

## 3. Tooling: estimates before Vivado

| Document | Covers |
|---|---|
| [cost_model.md](cost_model.md) | The cost model and fit gate: the resources priced, the per-SLR verdict, the calibration files. |
| [beacon_integration.md](beacon_integration.md) | How foldsim uses Beacon for logic depth and area, and the 12-level screening rule. |
| [timing_closure.md](timing_closure.md) | What the V80 images taught about timing and routing, and when a fix belongs in the flow or the compiler. |

## 4. Platform: V80 and SLASH

| Document | Covers |
|---|---|
| [v80_bringup.md](v80_bringup.md) | Running an image on the V80: card checks, programming, the stop rules, and recovery with the drain-then-reset. |
| [host_runtime.md](host_runtime.md) | The host side: the in-process emulator, the DRAM timing model, register access and a runtime's run sequence. |
| [cpu_backend.md](cpu_backend.md) | The CPU backend: a design's classes compiled into a C++ simulator (one compiled copy per class) and its host behind the emulator's interface. |
| [fsim.md](fsim.md) | fsim: a cycle-based RTL simulation engine on the CPU backend, a model with typed ports for a C++ harness (in place of Verilator). |

## 5. Results and reference

| Document | Covers |
|---|---|
| [results.md](results.md) | Verified results for 4-, 8- and 16-SM Vortex, each number labelled V80 card, Verilator gate or Vivado. |
| [limitations.md](limitations.md) | Known limits and open issues, and what to do about each today. |
| [glossary.md](glossary.md) | The terms these documents use, each tied to the code that defines it. |
| [CONTRIBUTING.md](../CONTRIBUTING.md) | Branches, the tests to run, the Beacon and lint rules, commit identity, and how to report a result. |

The repository's [README.md](../README.md) is the entry point: what foldsim
is, the quick start and the basic command line.
