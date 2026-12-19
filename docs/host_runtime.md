# The host runtime

A foldsim [kernel](glossary.md#kernel) is driven from the host through its
AXI4-Lite control registers. The host loads the target's inputs, starts it,
waits for it, reads results back, and recovers the kernel when a run goes
wrong. This document describes what the repository provides for that host
side:

- the register map, as a C header (`shell/include/foldsim_regs.h`);
- an in-process emulator of the kernel in Verilator (`shell/emul`);
- the normative DRAM timing model that the kernel's memory endpoint
  implements (`shell/model`);
- an example host program that runs the same protocol on the card and in the
  emulator (`examples/picorv32-array/host`).

A production host runtime for a real target (Vortex's) lives in that target's
own repository, not here. It uses the same header, the same emulator and the
same protocol. This document describes the protocol from the files in this
repository.

See [shell.md](shell.md) for the register map in full and
[v80_bringup.md](v80_bringup.md) for running on the card.

## Contents

- [Transports](#transports)
- [Register access](#register-access)
- [The run protocol](#the-run-protocol)
- [Timeouts and recovery](#timeouts-and-recovery)
- [The in-process emulator](#the-in-process-emulator)
- [The DRAM timing model](#the-dram-timing-model)
- [The example host](#the-example-host)

## Transports

A host reaches the kernel's registers through a *transport*. The example host
defines the interface as `pico::Transport` in
`examples/picorv32-array/host/pico_host.h`:

| Method | Meaning |
|---|---|
| `init()` | Open the device, or build the emulated kernel. |
| `reg_write(off, v)`, `reg_read(off, &v)` | One 32-bit register access at a byte offset. |
| `runs_on_its_own()` | Whether the kernel runs between accesses (the card) or only while the host accesses it (the emulator). |

The example has three transports, one per build
(`examples/picorv32-array/host/pico_host.cpp`):

| Build define | Transport | Reaches |
|---|---|---|
| `PICO_HOST_VRT` | `VrtTransport` | The [V80](glossary.md#v80) through [SLASH](glossary.md#slash)'s VRT library: `vrt::Device(bdf, vbin, /*program=*/true)`, then `vrt::Kernel(*device, "foldsim_afu_0")` and its `read` / `write`. |
| `PICO_HOST_EMUL` | `EmulTransport` | The kernel in Verilator, in-process (`foldsim_emul`). |
| (neither) | a mock in `test_pico_host.cpp` | A model of `foldsim_ctrl`'s register block, with no Verilator at all. |

The card transport also sets the kernel clock. It reads the rate the image
was timed for (`getMaxFrequency`), asks for it (or a lower `PICO_CLOCK_HZ`),
and steps the request down until the clock wizard's rate is not above it. If
the image does not come up, it *parks* the clock at 50 MHz, below any image's
timing, until the next load (`VrtTransport::park`).

## Register access

- **Word registers.** Every register is 32 bits at a byte offset. The byte
  bits of an address and the write strobes are not decoded
  (`shell/rtl/foldsim_ctrl.sv`).
- **Unknown offsets read zero.** A host can probe for a register that older
  kernels lack. For example, `VMEM_BYTES_HI` reads 0 on a kernel without it.
- **Avoid `0x040`–`0x0BF`.** On the V80, the PCIe block's MSI-X table answers
  those offsets of the first kernel's BAR, so the kernel never sees them
  (`shell/include/foldsim_regs.h`).
- **64-bit counters.** Read high, low, high again; if the two high words
  differ, read low again. `Host::counter` in
  `examples/picorv32-array/host/pico_host.cpp` does this for `TCYCLES` and
  `HCYCLES`.
- **The control port always answers.** If the control endpoint does not
  answer within `CTL_TIMEOUT` (4,096) host cycles, `foldsim_afu_reset`
  answers instead: a read returns `0xFFFFFFFF` and `RST_STATUS` bit 13
  (`FOLDSIM_RST_STATUS_CTL_LOST`) is set. A host that reads all ones should
  check that bit.
- **RST block reads have no side effects.** A host may poll `RST_STATUS` at
  any time (`shell/rtl/foldsim_regs.vh`).

## The run protocol

The sequence below is the one `pico::Host` follows
(`examples/picorv32-array/host/pico_host.cpp`), with the steps a target that
uses virtual memories adds from the register contract
(`shell/include/foldsim_regs.h`, `shell/test/foldsim_vport/tb.sv`).

```mermaid
sequenceDiagram
    participant H as Host
    participant K as Kernel registers
    H->>K: read ID (0x464F4C44), VERSION (8)
    H->>K: read RST_ID at 0x1000 (FRST: drain-then-reset present)
    H->>K: write MEM_BASE_LO / _HI, CTRL = 1
    opt virtual memories (VMEM_BYTES != 0)
        H->>K: VMEM_ZERO = 0, VMEM_BASE_LO (move)
        H->>H: clear the region in device memory
        H->>K: VMEM_ZERO = 1, VMEM_BASE_HI (on)
    end
    H->>K: CMD RESET (CMD_DATA = reset cycles), wait STATUS.BUSY = 0
    loop each input word
        H->>K: wait STATUS.FULL = 0, CMD DCR_WRITE
    end
    H->>K: CMD START
    loop poll
        H->>K: read STATUS (BUSY, MEM_ERR), TCYCLES_LO (progress)
    end
    loop each result
        H->>K: CMD DCR_READ, wait STATUS.RSP, read DCR_RSP
    end
```

### 1. Open

1. Read `ID` and check it is `FOLDSIM_ID` (`0x464F4C44`). Read `VERSION`
   and check it is the `FOLDSIM_VERSION` the host was built with (8).
2. Read `RST_ID` at `0x1000`. If it is `FOLDSIM_RST_ID` (`0x46525354`), the
   kernel has the drain-then-reset. A kernel without it reads `FOLDSIM_ID`
   there; do not write the RST block on such a kernel.
3. Write `MEM_BASE_LO` and `MEM_BASE_HI`: the device address of target
   address 0. The example uses `0x4000000000`, which is also the reset value
   (`pico::kMemBase`, `mem_base` in `foldsim_ctrl`).
4. Optionally set the memory model: `MEM_CLOCK`, `MEM_TIMING(i)`,
   `MEM_GEOM`, `MEM_QUEUE`, `MEM_WMARK`, `MEM_REFI`, `MEM_RFC`. They take
   effect at the next target reset. See [the DRAM timing
   model](#the-dram-timing-model) for where the values come from.
5. Write `CTRL` = 1 so the target runs.
6. If `VMEM_BYTES` (with `VMEM_BYTES_HI`) is not zero, place the virtual
   memories' region. Allocate that many bytes of device memory, 4 KiB
   aligned. Write `VMEM_ZERO` = 0. Write `VMEM_BASE_LO`: this is a move, and
   `STATUS` bit 4 (`VMEM_MOVE`) stays set until the controllers have finished
   with the old region. Clear the new region. Write `VMEM_ZERO` = 1 to say it
   is zero. Write `VMEM_BASE_HI`: the simulator may now use the memories.
7. Queue a reset: `CMD_ADDR` = the refresh mode (`FOLDSIM_MEM_REFRESH_OFF`,
   `_BANK` or `_ALL`), `CMD_DATA` = the reset's target cycles, `CMD` =
   `FOLDSIM_CMD_RESET`. Wait for `STATUS` bit 0 (`BUSY`) to clear.

### 2. Load and start

Queue each input as a `FOLDSIM_CMD_DCR_WRITE` (`CMD_ADDR` the address,
`CMD_DATA` the value). Before each, wait for `STATUS` bit 1 (`FULL`) to clear:
a write of `CMD` to a full queue is dropped. Then queue
`FOLDSIM_CMD_START`.

The commands apply to the target one per target cycle, in order. `BUSY`
covers every queued command, the start until the target answers it, the
target's own `busy` output, and memory traffic in flight. When `BUSY` reads
0, every effect of what the host asked for has happened.

### 3. Wait

Poll `STATUS`:

- `BUSY` clear: the run is over.
- `MEM_ERR` (bit 3) set: the memory endpoint saw a burst it does not
  support; stop.

Track progress by `TCYCLES_LO`, not by wall time. `pico::Host::poll` reads it
every 64 polls and fails if it has not moved for `timeout_s` (30 s), or if
the wait has lasted `max_s` (600 s) in all. On the card it sleeps 50 µs
between such checks; in the emulator it does not, because the kernel only
runs while the host accesses it.

### 4. Results

For each result, queue a `FOLDSIM_CMD_DCR_READ`, wait for `STATUS` bit 2
(`RSP`), and read `DCR_RSP`. Queuing a read clears `RSP`, so its response is
the next one. The performance counters (`TCYCLES`, `HCYCLES`, `MSTALL`,
`FINISH(c)`) and the telemetry windows can be read at any time. Host cycles
over target cycles is [H](glossary.md#h).

## Timeouts and recovery

A run can hang: the target may stop advancing, a memory controller may stop
answering, or the host may be killed mid-run. The target reset command does
not help then, because it is a token the target must take. The kernel's
[drain-then-reset](glossary.md#drain-then-reset) does
(`shell/rtl/foldsim_afu_reset.sv`; see
[shell.md](shell.md#the-drain-then-reset)).

To run one:

1. Read `RST_STATUS` and note `COUNT` (bits 31:16).
2. Write `RST_CTRL` = `FOLDSIM_RST_GO` (bit 0).
3. Poll `RST_STATUS` until `COUNT` has moved. A sequence takes at most a few
   times 2^20 host cycles (`TIMEOUT`, `SETTLE_CYCLES`); `RST_CYCLES` reports
   how long the last one took.
4. Act on the outcome:

| Outcome | Meaning (`shell/rtl/foldsim_regs.vh`) | Next step |
|---|---|---|
| `DONE` | Drained, reset and reopened. | Place and clear the virtual memories' region again (the reset cleared it), reset the target, run again. |
| `DONE` with `DIRTY` | Answers were dropped or write beats filled to drain a stuck master. | Load a new image before the next run. |
| `DONE` with `ACTIVE` | The kernel kept issuing after its reset; it runs on. | As `DONE`. |
| `REFUSED` | A master did not drain; nothing was reset; the masters stay quiesced. `RST_REFUSED` names them. | A design load is not safe while `DRAINED` (bit 5) is low. Check again later or retry. |
| `UNSETTLED` | Reset, but the kernel did not go quiet; its masters stay isolated. | A design load is safe; the kernel is not clean. A new `RST_CTRL` GO resets it again, still isolated. |

The watchdog can make hangs visible without a host-side timer: write a limit
to `RST_WDOG` bits 15:0, in units of 65,536 host cycles without a target
cycle. `RST_STATUS` bit 6 then rises once the target has stalled that long.
Clear it with `RST_CTRL` bit 1. The watchdog only reports; it never resets.

Before a design load over the kernel, park it instead: write `RST_CTRL` =
`FOLDSIM_RST_PARK` (bit 2). The same sequence runs but ends after the kernel's
reset with its masters still isolated (`DONE` and `ISOLATED`, bit 7). The
load's own reset (`ap_rst_n`) does not drain, and whatever the kernel still
has in flight then, or issues on its way through that reset (a virtual
memory's controller reads), reaches an interconnect that is
being reconfigured and is never answered. On an XRT card the gates and the
controllers then wait for good; on the V80 a direct HBM port
(`m_axi_hbm_<p>`) with a cut transaction stays wedged until the card's static
shell is reset. Parked, the gates answer the kernel through the load. After
the load, the next `RST_CTRL` GO resets the kernel again behind the gates,
then closes and reopens them.

A host should therefore:

1. At open, read `RST_STATUS`; if `ISOLATED` is set (the last host parked
   the kernel, or a sequence ended `UNSETTLED`), run a GO sequence before the
   first run.
2. Park the kernel before it loads a new image itself, and at its own exit,
   in the same process, after the last run (a target that has reported done
   may still have its controllers' traffic in flight). Wait for `COUNT` to move
   and check `DONE`; on `REFUSED` (a master did not drain) do not load.

A host that loads the image when it opens the card (the V80's VRT library
programs the device at open) has no chance to park before that load: parking
at exit is what keeps the next host's load safe.

Direct HBM masters (`hbm_vmem`) need the park on every load, not only on the
U55C. A stopped target keeps issuing the same virtual-memory requests until it
is held in reset, and a reset starts the lanes' zero fill. On the V80, a direct
port (`HBM_AXI_<k>`, static shell) whose transaction is cut off by the load
never answers again until the shell is reset: the next image hangs at "the
region placed" with that master's gate busy. The V80 host programs the image
when it opens, so it cannot run `--park` before the next load as a separate
step. It parks at exit instead, in the same process, after its last run.

When to run a drain-then-reset is the runtime's choice. The sequencer's
design intent is that "a new run or a new image never needs a power cycle"
(`foldsim_afu_reset.sv`): run one on a timeout, and before loading a new
image over a kernel that may still have traffic in flight. The shell's own
reset (`ap_rst_n`, asserted when the kernel clock changes) does not drain;
see [shell.md](shell.md#why-the-kernel-resets-itself) and
[v80_bringup.md](v80_bringup.md).

### The masters' windows

The same block holds a window for each device-memory master `m_axi_mem_<i>`
(`FOLDSIM_REG_MWIN(i)` at `0x1100 + 8 i`, low word then high, 4 KiB
aligned): the master sends every address it computes plus its window. They
are zero when the kernel is configured, so a runtime that never writes them
sees no change, and no reset clears them. `MWIN_INFO` (`0x1020`) says how many
masters have one and which are which: the memory ports' first, then the
virtual memories' region masters, then the rest (the profile ring's).

They exist for cards whose masters reach separate banks at separate
addresses, such as an XRT card's HBM pseudo-channels: bind each region master
to a channel of its own (`gen_platform.py --emit xrt-link`), put a copy of
the region in each such bank, and set each region master's window to its
copy's address minus the region's base, before placing the region. The region
masters' traffic then stays on their own channels instead of queueing on one.
The memory ports' masters share the target's memory, so they stay in one bank.

A kernel built with `[platform] mem_window_stride` comes with its region
masters' windows already set
([hbm_bandwidth.md](hbm_bandwidth.md#default-windows-one-pseudo-channel-per-master-without-the-host)):
`MWIN(i)` reads them. A runtime that leaves them alone clears only the region
it placed; the masters' rows are a window away, and the kernel answers every
row it has not written on chip. Such a runtime must write `VMEM_BASE_LO`
before each clear it declares with `VMEM_ZERO`, as step 6 above does, and
must not read the region back. A runtime that writes the windows itself
clears every copy as before.

## The in-process emulator

`foldsim::foldsim_emul` (`shell/include/foldsim_emul.h`,
`shell/emul/foldsim_emul.cpp`) is the whole kernel, `foldsim_afu`, compiled
by Verilator and driven in-process. A runtime uses it as a transport that
needs no card.

| Method | Meaning |
|---|---|
| `init()` | Builds the model, holds `ap_rst_n` low for 16 cycles, then releases it. |
| `reg_write(offset, value)`, `reg_read(offset, &value)` | One AXI4-Lite access. Returns 0, or -1 if no response came within 1,000 cycles. |
| `mem_write(addr, data, size)`, `mem_read(addr, data, size)` | Device memory, by device address. Sparse; zero where never written. |

**Clocking.** The kernel clock runs only while the host touches a register.
Each access first runs `FOLDSIM_EMUL_MMIO_CYCLES` kernel cycles (250 by
default), the cost of a register access over PCIe. A host that polls a
register is therefore what lets the target run.

**Memory.** Every AXI4 master of the kernel is served: the memory ports'
masters, then the virtual memories'. Each request is accepted and answered in
order on its port after `FOLDSIM_EMUL_MEM_LATENCY` cycles (100 by default).
The direct HBM masters (`m_axi_hbm_<p>`: direct static ports and virtual
memories' lanes) are served too: in their own `hbm_clk`, whose edges are
interleaved by time with the kernel's (`FOLDSIM_HBM_MHZ` against
`FOLDSIM_KERNEL_MHZ`), or on the kernel's edge with `FOLDSIM_HBM_KCLK`; 256
bits either way. Their
latency is the same time as the kernel masters'. A write reaches HBM at its
B and a read takes it at its AR. A byte of HBM never written reads as garbage,
as on the card, where the host never clears the direct apertures.

**Environment variables** (all read in `shell/emul/foldsim_emul.cpp`):

| Variable | Effect |
|---|---|
| `FOLDSIM_EMUL_MMIO_CYCLES` | Kernel cycles per register access (default 250). |
| `FOLDSIM_EMUL_MEM_LATENCY` | Memory latency in cycles (default 100). |
| `FOLDSIM_EMUL_STALL` | Stressed memory: percent of cycles AWREADY, WREADY and ARREADY are low, and answers are held back at random. |
| `FOLDSIM_EMUL_MEM_JITTER` | Stressed memory: each answer up to this many cycles later than the latency (still in order per port). |
| `FOLDSIM_EMUL_STALL_FROM` | Stress only masters from this index up. |
| `FOLDSIM_EMUL_SEED` | The stress's random seed (default 1). |
| `FOLDSIM_EMUL_HBM_ZERO` | 1: direct HBM never written reads as zero instead of garbage. |
| `FOLDSIM_EMUL_MEM_GARBAGE` | 1: device memory never written reads as garbage instead of zero, for the masters `m_axi_mem_<i>` and the host. Only what the host cleared or the kernel wrote is then defined: the model for masters behind windows the host does not clear. |
| `FOLDSIM_EMUL_TRACE` | File: which classes finish a thread, one byte per kernel cycle. |
| `FOLDSIM_EMUL_AXI_TRACE` | File: one line per AXI request and response. |
| `FOLDSIM_EMUL_REG_TRACE` | File: every register access of the host. |
| `FOLDSIM_EMUL_VCD`, `_VCD_FROM`, `_VCD_DEPTH` | A waveform, in a build with `--trace`. |

With stressed memory, a write reaches memory only at its B, and a read takes
memory's contents when its AR is taken. A design that relies on memory being
faster, readier or more eager than AXI promises fails there. The lit tests'
stressed AXI memory (`test/Simulation/Inputs/axi_stress_mem.sv`) behaves the
same way. [verification_guide.md](verification_guide.md) describes
stressed-memory runs.

**Building it.** The emulator includes `Vfoldsim_afu.h`, so it is compiled
together with the Verilated kernel. It needs `FOLDSIM_MEM_MASTERS` from the
generated `foldsim_kernel.vh`, and `FOLDSIM_VMEM_COUNT` and
`FOLDSIM_VMEM_MASTERS` when the kernel has virtual memories, and
`FOLDSIM_HBM_MASTERS` with `FOLDSIM_HBM_MHZ` and `FOLDSIM_KERNEL_MHZ` (or
`FOLDSIM_HBM_KCLK`) when it has direct HBM masters, as compile
definitions. On exit it prints each virtual memory master's reads and writes.

**Two copies.** `tools/foldsim/flow/emul/foldsim_emul.cpp` and `.h` are an
older copy installed with the flow scripts. It is in namespace `vortex`, and
it has no stressed memory. The example host's `build.sh emul` builds with
that copy; `shell/emul` is the current one.

## The DRAM timing model

The kernel's memory endpoint times every target memory access as a DRAM
channel's banks. Its C++ twin in `shell/model` is the normative model: the
RTL (`shell/rtl/foldsim_mem_bank.sv`) makes the same decisions, and the
shell's unit test compares them cycle for cycle
(`shell/test/foldsim_mem/main.cpp`).

`shell/model/dram_timing.h` (namespace `foldsim::dram_timing`):

| Item | Meaning |
|---|---|
| `Standard` | `HBM2`, `HBM3`, `GDDR6`; `parse_standard` reads the name. |
| `hbm_bus_timing`, `hbm_array_timing`, `gddr6_bus_timing`, `gddr6_array_timing` | Each standard's timings as a data sheet gives them: bus timings in DRAM clocks, array timings in nanoseconds. Names are Ramulator's. |
| `geometry(Standard)` | Pseudo-channels, bank groups, banks, row bursts, row visit, two-clock ACT and read-to-write extra, as `geometry_t`. These match the fields of `MEM_GEOM` and `MEM_T_RTW_EXTRA`. |
| `clocks(Standard, data_rate)` | Every timing in DRAM clocks at a data rate, with Ramulator's JEDEC rounding (`jedec_clocks`). |
| `refresh(Standard, data_rate)` | `REFI`, `RFC` and per-bank `RFCPB` in clocks. |

`shell/model/dram_bank_model.h` (namespace `foldsim`):

| Class | Role |
|---|---|
| `DramBankModel` | One channel as a reservation-based bank model. Each request is scheduled once, at the first clocks every constraint allows. Read and write buffers with a write drain between watermarks. Optional refresh. |
| `DramBankSim` | The model behind a host simulator's DRAM interface: one channel per memory bank. |
| `DramBankAxi` | The model as one AXI4 memory port, as `foldsim_mem` is: read slots, outputs from registered state; single-beat transactions, or (`Config::bursts`, as `foldsim_mem` with `SPEC` 0) AXI4 INCR bursts timed beat by beat. |

A runtime that wants a particular memory computes the clocks with
`dram_timing::clocks` and `dram_timing::refresh` at the configured data rate
and writes them to `MEM_TIMING(i)`, `MEM_CLOCK`, `MEM_GEOM`, `MEM_REFI` and
`MEM_RFC` before the target's reset. Without that, the kernel's reset values
model HBM2 at 800 MT/s behind a 400 MHz core (`MEM_T_RESET` and the reset
block of `foldsim_ctrl`).

## The example host

`examples/picorv32-array/host` runs the PicoRV32 array's V80 image
(`pico_v80.toml`) and checks it against a golden run of the unfolded RTL.

| File | Role |
|---|---|
| `pico_host.h`, `pico_host.cpp` | The protocol (`pico::Host`: `open`, `run`, `check`) over a `Transport`; the `VrtTransport` and `EmulTransport` builds. |
| `test_pico_host.cpp` | The protocol against a mock kernel: a run that matches passes; a wrong result fails; a full queue is waited out; a target that stops advancing, or never finishes, is stopped; a kernel that is not a foldsim simulator is refused. |
| `golden_tb.sv` | The unfolded design in Verilator, writing `golden.txt`. |
| `mkload.py` | The workload binary as `load.hex`: one CSR write per line. |
| `build.sh` | Builds and runs the golden, the mock test, the emulator build and the VRT build. |
| `examples/picorv32-array/host/v80/v80_pcie.h` | Finds the first V80 on the PCI bus (`discover_v80_bdf`). |

The program takes `--load`, `--golden`, `--timeout-s`, `--max-s` and
`--reset-cycles`. It prints each result against the golden value, the wall
time, the target and host cycles of the run, and `PASSED` or `FAILED`. The
card build reads `VRT_VBIN_PATH` (the image) and `VRT_DEVICE_BDF` (or finds
the first V80).

`pico::Host` does not use the drain-then-reset: at a timeout it reports the
error and stops. Its card transport parks the clock only when the image does
not come up. A production runtime adds the recovery described in
[Timeouts and recovery](#timeouts-and-recovery).
