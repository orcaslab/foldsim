# Results

This page lists the verified results of the release: the Vortex GPU folded
at 4, 8 and 16 SMs and run on the AMD Alveo [V80](glossary.md#v80), the
Verilator [gates](glossary.md#gate) of the release compiler, and the test
suites. Every number says where it ran:

| Label | Meaning |
|---|---|
| **V80 card** | The FPGA image ran on a V80 card under [SLASH](glossary.md#slash). |
| **Verilator gate** | The folded simulator and the unfolded RTL both ran in Verilator, with the shell emulated in-process (`shell/emul/foldsim_emul.cpp`). |
| **Vivado** | A number from Vivado's implementation reports (routed timing). |
| **Compiler** | A number `foldsim-fold-static` printed (`lib/Transforms/StaticFold.cpp`). |

The terms: [II](glossary.md#ii) is the compiler's host cycles per target
cycle, [H](glossary.md#h) is the measured one, and
[card H](glossary.md#card-h) is H from the card's own counters.
[EXACT](glossary.md#exact) means the application passed and its instruction
and cycle counts equal those of the unfolded RTL. Speed is
[ns per target cycle](glossary.md#ns-per-target-cycle) = 1,000 × H / f, with
f the kernel clock in MHz. How a gate and a card run work is in
[verification_guide.md](verification_guide.md) and
[v80_bringup.md](v80_bringup.md).

## 1. Summary

| SMs | Kernel clock (Vivado) | II (compiler) | Card H (V80 card) | ns per target cycle (V80 card) | Card result (V80 card) |
|---|---|---|---|---|---|
| 4 | 200 MHz | 128 | 128.00 | 640 | 20/20 EXACT |
| 8 | 195 MHz | 256 | 256.00 | 1,313 | 20/20 EXACT |
| 16 | 100 MHz | 2,240 | 44,713 to 54,392, by application | — (see §4) | 31/32 EXACT |

What the three configurations have in common:
- The target is the Vortex GPU in a 32-bit configuration with its tensor
  core unit. The applications come from the Vortex regression suite:
  `sgemm_tcu` (matrix multiply on the tensor core unit), `sgemm` (matrix
  multiply on the cores) and `demo`.
- The reference is the unfolded Vortex RTL in Verilator. It gives the
  instruction and cycle counts each run must equal.
- The host program is the Vortex runtime's foldsim driver. It lives in the
  Vortex repository, not here (see [host_runtime.md](host_runtime.md)).

Where the state lives differs (see [state_and_memory.md](state_and_memory.md)):
- At 4 and 8 SMs, all simulator state is on chip. The kernel has one memory
  master, for the GPU's own memory.
- At 16 SMs, the class state lives in [HBM](glossary.md#hbm) behind the
  virtual-memory controllers ([vmem](glossary.md#vmem)). This is why its H
  is far above its II (§4).

## 2. 4 SMs

| Item | Value | Where |
|---|---|---|
| II | 128 | Compiler |
| Implementation clock | 5.000 ns, routed with WNS 0.000 ns, TNS 0.000 ns: 200 MHz | Vivado |
| Run clock | 200 MHz | V80 card |
| `sgemm_tcu -m 128 -n 128 -k 128`, 10 runs | 10/10 EXACT: 19,520 instructions, 16,584 cycles | V80 card |
| `sgemm`, 10 runs | 10/10 EXACT: 43,392 instructions, 40,102 cycles | V80 card |
| `sgemm_tcu` 1024³ | PASSED: 7,404,032 instructions, 6,619,301 cycles | V80 card |
| Card H over the 1024³ run | 1,784,591,925 host cycles / 13,942,122 target cycles = 128.00 | V80 card |
| ns per target cycle | 1,000 × 128.00 / 200 = 640 | V80 card |

The card H equals the II: the simulator never waited for memory.

## 3. 8 SMs

| Item | Value | Where |
|---|---|---|
| II | 256 | Compiler |
| Implementation clock | 5.000 ns, routed with WNS −0.108 ns | Vivado |
| Run clock | 195 MHz: the routed design re-timed at 5.128 ns, where it meets timing | Vivado |
| `sgemm_tcu -m 128 -n 128 -k 128`, 10 runs | 10/10 EXACT: 19,520 instructions, 11,812 cycles | V80 card |
| `sgemm`, 10 runs | 10/10 EXACT: 43,392 instructions, 41,514 cycles | V80 card |
| `sgemm_tcu` 1024³ | PASSED: 7,406,592 instructions, 5,082,107 cycles, kernel time 6,680 ms | V80 card |
| Card H over the 1024³ run | 2,067,920,344 host cycles / 8,077,814 target cycles = 256.00 | V80 card |
| ns per target cycle | 1,000 × 256.00 / 195 = 1,313 | V80 card |

The image was implemented for 200 MHz and missed it by 0.108 ns. It was
run at the clock its routed timing meets, 195 MHz. The clock changes the
speed, not the result: the simulation is cycle-exact at any kernel clock.

## 4. 16 SMs

| Item | Value | Where |
|---|---|---|
| II | 2,240 | Compiler |
| Implementation clock | 10.000 ns, routed with WNS +0.024 ns, 0 routing errors: 100 MHz | Vivado |
| Run clock | 100 MHz | V80 card |

The card series, 32 runs:

| Application | Runs | Result | Instructions, cycles | Card H range | Where |
|---|---|---|---|---|---|
| `sgemm_tcu` 16×16×32 | 10 | 10/10 EXACT | 143, 5,619 | 45,312 to 45,527 | V80 card |
| `sgemm_tcu` 128³ | 10 | 10/10 EXACT | 19,520, 10,489 | 54,059 to 54,392 | V80 card |
| `sgemm` | 10 | 10/10 EXACT | 43,392, 42,033 | 44,713 to 44,740 | V80 card |
| `sgemm_tcu` 32×32×32 | 1 | 1/1 EXACT | 572, 5,622 | 45,520 | V80 card |
| `demo` | 1 | froze: the launch timed out | — | — | V80 card |
| **Total** | 32 | **31/32 EXACT** | | | |

How to read this:
- **Card H.** It is the host-cycle counter divided by the target-cycle
  counter (`FOLDSIM_REG_HCYCLES_*`, `FOLDSIM_REG_TCYCLES_*` in
  `shell/include/foldsim_regs.h`), over the whole run from the kernel's
  reset. The target-cycle counter therefore also counts the cycles before
  and after the application, so it is larger than the application's cycle
  count.
- **H is 20 to 24 times II.** The 16-SM simulator keeps its class state in
  HBM. Every frame reads and writes that state through the virtual-memory
  controllers, and the frame waits for them. The Verilator gate of the same
  netlist (§5) has the same H with a fixed 100-cycle memory latency, so the
  gap comes from the simulator's memory traffic, not from the card. See
  [limitations.md](limitations.md).
- **ns per target cycle.** The 4- and 8-SM figures come from the
  `sgemm_tcu` 1024³ run. The 16-SM series did not include that run, so
  the table gives no figure. Applied to the card H of the series above, the
  formula gives 447,000 to 544,000 ns per target cycle at 100 MHz.
- **The `demo` freeze.** The run stopped at the host's launch timeout and
  did not finish. Its cause is not yet diagnosed. The other 31 runs of the
  same image are EXACT.

## 5. Verilator gates of the release

These gates ran the release compiler and kernel shell against the unfolded
RTL. Both sides are Verilator; the shell runs in the in-process emulator.
Each pair is (instructions, cycles), and the simulator's must equal the
reference's.

| SMs | Application | Reference | Simulator | H | Result | Where |
|---|---|---|---|---|---|---|
| 4 | `sgemm_tcu -m 128 -n 128 -k 128` | 19,520, 16,584 | 19,520, 16,584 | 128.02 | EXACT | Verilator gate |
| 4 | `sgemm` | 43,392, 40,102 | 43,392, 40,102 | 128.01 | EXACT | Verilator gate |
| 8 | `sgemm_tcu -m 128 -n 128 -k 128` | 19,520, 11,812 | 19,520, 11,812 | 256.02 | EXACT | Verilator gate |
| 8 | `sgemm` | 43,392, 41,514 | 43,392, 41,514 | 256.01 | EXACT | Verilator gate |
| 16 | `sgemm_tcu` 16×16×32 | 143, 5,619 | 143, 5,619 | 44,149.14 | EXACT | Verilator gate |

Notes:
- The 4- and 8-SM gates ran the netlists and kernels that the release code
  generates. Their cycle counts equal the card runs of §2 and §3.
- The 16-SM gate ran the netlist and kernel of the card-tested 16-SM image
  of §4, with the emulator's memory latency at 100 cycles
  (`FOLDSIM_EMUL_MEM_LATENCY`, whose default in `shell/emul/foldsim_emul.cpp`
  is 100). It took 146,971 s of wall time. An AXI protocol check of its
  trace found 0 violations in 91,006,213 requests.
- An H a little above II, such as 128.02 for II 128, is within the H
  check: `tools/foldsim/foldsim_h_check.py` accepts an H up to 1 % above
  the larger of II and the compiler's projection (`--tol 0.01`). With
  virtual memories, as at 16 SMs, it reports the bound and does not
  enforce it, because HBM stalls depend on the workload and the latency.
  See [verification_guide.md](verification_guide.md).

## 6. Test suites at the release commit

| Suite | Result | Where |
|---|---|---|
| `check-foldsim` | 345 of 345 tests passed | lit, with Verilator |
| `check-foldsim-shell` | every shell test bench PASSED | Verilator |
| `check-beacon` | 28 of 28 tests passed | lit |
| README quick start, steps 5 and 6, from a clean clone | completed without error: `check-beacon` 28 of 28, `check-foldsim` 344 passed and 1 unsupported, the shell benches PASSED, the demo in 14 s | Verilator |

How to run them is in [getting_started.md](getting_started.md) and
[CONTRIBUTING.md](../CONTRIBUTING.md).

## 7. What these results do not show

- **No release 16-SM image on the card yet.** The 16-SM card results in §4
  come from an image built before the last shell changes of the release
  (the drain-then-reset on every master). A 16-SM image of the release
  kernel is being implemented and has not run on the card. See
  [limitations.md](limitations.md).
- **No speed-up claim against other simulators.** This page reports what
  ran and how fast. It does not compare with software RTL simulation or
  other FPGA simulators.
- **Correctness at these sizes only.** The numbers hold for these
  configurations and applications. A new configuration needs its own gate
  and card run.
