# Running an image on the V80

This document covers the card side: what to check before a run, how an image
is programmed and opened, the rules that keep a hung kernel from taking the
host down, and how to recover a kernel with the
[drain-then-reset](glossary.md#drain-then-reset).

It assumes an image built as in [flow_guide.md](flow_guide.md). The host
software that drives a run is described in [host_runtime.md](host_runtime.md),
and the register map in [shell.md](shell.md).

## What runs where

```mermaid
flowchart LR
  subgraph Host
    R["runner / host runtime"] --> VRT["VRT library (libvrt)"]
    VRT --> D["vrtd daemon + SLASH driver"]
  end
  subgraph V80["V80 card"]
    S["static shell<br/>(flash: PCIe, NoC, HBM, clocks)"]
    subgraph RP["dynamic region (reconfigurable partition)"]
      K["foldsim_afu_0<br/>(the kernel: shell/rtl + simulator)"]
    end
  end
  D -- "PCIe: design write,<br/>clock, AXI-Lite registers" --> S
  S -- "AXI-Lite control" --> K
  K -- "AXI4 masters via NoC" --> HBM["HBM"]
```

- The [static shell](glossary.md#static-shell) of [SLASH](glossary.md#slash)
  is in the card's flash. It owns PCIe, the [NoC](glossary.md#noc), the HBM and
  the clocks.
- The image (`.vbin`) holds the dynamic region, which is the
  [RM](glossary.md#rm) (reconfigurable module). foldsim's kernel is the
  instance `foldsim_afu_0` inside it.
- The host reaches the kernel through SLASH's VRT library and its daemon
  `vrtd`. Nothing of SLASH is in this repository. The example host
  `examples/picorv32-array/host/pico_host.cpp` (class `VrtTransport`) shows the
  calls foldsim needs.

## What the SLASH shell does not protect

An XRT shell on an Alveo card puts AXI firewalls around the user partition: a
hung partition answers with an error, and the driver resets it. The SLASH
compute shell gives a hung kernel none of that. Four facts follow, and every
rule below rests on them:

1. **No firewall or timeout on the control path.** The host's AXI-Lite path
   to the kernel's `s_axi_control` has no firewall and no timeout. A host read
   that the kernel never answers never completes. On the host, that becomes a
   PCIe completion timeout, which can reset the host machine.
2. **The DFX decoupler covers only the direct HBM ports, and only at
   start-up.** It sits on the region's direct HBM AXI ports and is held only
   until the device finishes its first configuration (end of startup). Nothing
   drives it at a design write.
3. **The region's NoC connections are never decoupled.** The kernel's memory
   ports (the `MEM` and `MEM_SLR*` tags), the other NoC masters and the host
   control path enter the NoC through units inside the region. A design write
   rebuilds them; whatever they still owed is lost.
4. **The shell's clock changes reset the kernel without draining it.** Every
   change of the kernel clock pulses the kernel's `ap_rst_n`. `vrtd` changes
   the clock at a design write, when a client that loaded a design exits, and
   when a device is opened (the VRT `Device` constructor programs the clock even
   without programming the image). A kernel with AXI transactions in flight is
   reset under them.

The kernel side is fixed in foldsim: the drain-then-reset quiesces and
isolates every master before it resets the kernel, and it never takes
`ap_rst_n` (below). The shell-side protections (a software-controlled
decoupler, a firewall in the static region, NoC isolation) need a new static
shell in flash; see [limitations.md](limitations.md).

## Card checks

Before any run, check:

1. **The card is on the bus.** `vortex::discover_v80_bdf()` in
   `examples/picorv32-array/host/v80/v80_pcie.h` scans
   `/sys/bus/pci/devices` for the SLASH control function (vendor `0x10ee`,
   device `0x50c1`) and returns its bus and device in the `01:00` form VRT
   takes. An empty answer means no card: stop.
2. **The host uses the system VRT.** `examples/picorv32-array/host/build.sh`
   builds the VRT host against `/usr/include/vrt` and `/lib/x86_64-linux-gnu`
   only, with `CPATH`, `LIBRARY_PATH` and `PKG_CONFIG_PATH` unset, and checks
   that `ldd -r` shows only those libraries and no undefined symbol. Its usage
   line:

   ```
   host/build.sh <foldsim bin> <work dir> [vrt|emul|test|golden|all]
   ```

3. **The image's clock.** The image was implemented at a clock; it may run at
   that clock or lower, never higher ([timing_closure.md](timing_closure.md)).
4. **The state of the kernel already loaded.** If the last run on the card
   ended in a timeout, a crash or a killed process, its kernel may still have
   transactions in flight. Run the drain-then-reset on it before anything
   else (below).

## Programming and opening

`VrtTransport::init()` in `examples/picorv32-array/host/pico_host.cpp` does the
card side of an open:

1. `vrt::Device(bdf, vbin, /*program=*/true)` writes the image. The image path
   comes from `VRT_VBIN_PATH`, the card from `VRT_DEVICE_BDF` or
   `discover_v80_bdf()`.
2. `getMaxFrequency()` reads the clock the image was timed for. A requested
   clock (`PICO_CLOCK_HZ`) must be in (0, that rate].
3. `setFrequency()` sets the kernel clock. The clock wizard settles on the
   nearest rate it can reach, which may be a step above the request; the loop
   lowers the request until the clock reads at or below the limit, and fails
   otherwise.
4. On any failure, `park()` sets the clock to 50 MHz: an image that does not
   come up stays loaded, clocked below any image's timing.
5. `vrt::Kernel(device, "foldsim_afu_0")` opens the kernel's registers.

`Host::open()` in the same file then talks to the kernel through its
registers (`shell/include/foldsim_regs.h`):

| Step | Register | Check or value |
|---|---|---|
| Identify | `FOLDSIM_REG_ID` (0x000) | must read `FOLDSIM_ID`, `0x464F4C44` |
| Version | `FOLDSIM_REG_VERSION` (0x004) | must equal `FOLDSIM_VERSION` (6) |
| Device memory | `FOLDSIM_REG_MEM_BASE_LO/HI` (0x0C0/0x0C4) | the device address of target address 0 (`0x4000000000` for the V80's `MEM` tag) |
| Run | `FOLDSIM_REG_CTRL` (0x008) | bit 0: the target runs |
| Reset the target | `FOLDSIM_REG_CMD` (0x018) | queue `FOLDSIM_CMD_RESET` with the reset cycles in `CMD_DATA`, then wait until `STATUS` bit `FOLDSIM_STATUS_BUSY` clears |

The offsets 0x040 to 0x0BF are empty on purpose: on the V80 the PCIe block's
MSI-X table sits at that offset of the BAR the first kernel is mapped at and
answers those accesses itself (`foldsim_regs.h`, header comment).

## Running and timeouts

A run is a series of commands (`FOLDSIM_CMD_DCR_WRITE`, `FOLDSIM_CMD_DCR_READ`,
`FOLDSIM_CMD_START`) and status polls. `Host::poll()` in `pico_host.cpp`
stops on three conditions:

- `FOLDSIM_STATUS_MEM_ERR`: the memory endpoint reports an error.
- No progress: the target-cycle counter `FOLDSIM_REG_TCYCLES_LO` has not moved
  for `timeout_s` (default 30 s). Progress, not wall time, is the measure.
- Too long: `max_s` (default 600 s) of wall time, progress or not, for a target
  that runs but never finishes.

The counters `FOLDSIM_REG_TCYCLES_*` (target cycles) and
`FOLDSIM_REG_HCYCLES_*` (kernel-clock cycles) give the card's
[H](glossary.md#h): host cycles per target cycle. [results.md](results.md)
reports it per image.

## The card runner

A card runner is the script that runs a series of applications on one image
and records each result. Runners belong to the target project (they know its
applications and its references), not to this repository. Whatever the
target, a runner should follow this sequence:

```mermaid
sequenceDiagram
  participant R as Runner
  participant K as Loaded kernel
  participant C as Card (vrtd)
  R->>C: card on the bus? (10ee:50c1)
  R->>K: kernel from a run that may have hung?
  K-->>R: RST_ID = FRST: drain-then-reset, read outcome
  R->>C: program the image (once per series)
  R->>C: set the clock at or below the timed rate
  loop each application
    R->>K: open (ID, VERSION, MEM_BASE, CTRL, target reset)
    R->>K: run, poll STATUS with a progress timeout
    alt timeout or error
      R->>K: drain-then-reset, record the outcome
    end
    R->>R: compare with the reference (EXACT or not)
  end
```

- Serialize access to the card: one runner, one process, at a time.
- Program once per series. Each design write is a risk (stop rules below).
- Record for each application the result, the counters and the kernel clock
  the host read back.

## Stop rules

These rules exist because a wrong card action can reset the host machine, not
just fail a run.

1. **Never program over a hung kernel.** A design load over masters with
   transactions in flight is what resets the host
   (`shell/rtl/foldsim_afu_reset.sv`, header comment). First run the
   drain-then-reset and read its outcome. Program only after `DONE` or
   `UNSETTLED` (the masters are then quiet or isolated). After `REFUSED`, a
   master is still busy: a design load stays unsafe while
   `FOLDSIM_RST_STATUS_DRAINED` is low.
2. **Stop all card actions after the first design-write error.** When a
   design write fails (an `EIO` from the write), do not retry, do not open the
   device, do not read registers. The region is in an unknown state, and any
   further access may hang the host. Investigate first; recovery may need a
   cold power cycle of the card.
3. **Do not read a kernel that may be dead through a path that has no
   timeout.** A host read that never completes can reset the host (fact 1
   above). foldsim kernels with the drain-then-reset answer every access
   themselves (next section); older kernels and other kernels may not.
4. **Do not open the device just to look.** Opening a VRT device sets the
   kernel clock, which resets the kernel without draining it (fact 4 above).
   On a kernel without the drain-then-reset this can turn a stuck kernel into a
   worse state.

## Recovery: the drain-then-reset

The drain-then-reset is the kernel's own reset, asked for by the host, that is
safe for the device memory's interconnect whatever the kernel is doing: a
stuck target or a stuck memory controller included
(`shell/rtl/foldsim_afu_reset.sv`, module `foldsim_afu_reset`). It is the
host's answer to a hung kernel, instead of a power cycle.

It has three parts:

- **A gate on every AXI master**, `shell/rtl/foldsim_axi_drain.sv` (module
  `foldsim_axi_drain`), between the kernel's master and the interconnect. Its
  modes are PASS, QUIESCE, ABSORB and CLOSE.
- **A receiver per gate**, `shell/rtl/foldsim_drain_rx.sv`, that registers
  the gate's status on the sequencer's side, so a gate may sit an SLR away.
- **The sequencer**, `foldsim_afu_reset`, which also sits on the host's
  control port: the 32 bytes at 0x1000 are its registers, everything else goes
  through to the control endpoint.

Nothing in the three modules has a reset. The shell's `ap_rst_n` pulses at
every clock change, and a sequence and the masters' isolation must outlive it.

### The registers

From `shell/include/foldsim_regs.h` and `shell/rtl/foldsim_regs.vh`:

| Offset | Name | Access | Meaning |
|---|---|---|---|
| 0x1000 | `FOLDSIM_REG_RST_ID` | read | `FOLDSIM_RST_ID` = `0x46525354` (ASCII `FRST`). A kernel without the block reads `FOLDSIM_ID` here. |
| 0x1004 | `FOLDSIM_REG_RST_CTRL` | write | bit 0 `FOLDSIM_RST_GO`: start a sequence; bit 1 `FOLDSIM_RST_WDOG_CLEAR`: clear the watchdog; bit 2 `FOLDSIM_RST_PARK`: the sequence ends with the masters isolated (park before a load and at the host's exit). |
| 0x1008 | `FOLDSIM_REG_RST_STATUS` | read | the outcome (next table) |
| 0x100C | `FOLDSIM_REG_RST_WDOG` | read/write | [15:0] the watchdog limit, in units of 65,536 host cycles without a target cycle (0: off); reads [31:16] the count now |
| 0x1010 | `FOLDSIM_REG_RST_GATES` | read | the masters gated |
| 0x1014 | `FOLDSIM_REG_RST_BUSY` | read | bit *g*: master *g* has transactions in flight (`m_axi_mem_g`; `m_axi_hbm_p` at bit 24 + *p*) |
| 0x1018 | `FOLDSIM_REG_RST_REFUSED` | read | `RST_BUSY` as it was when the last sequence was refused |
| 0x101C | `FOLDSIM_REG_RST_CYCLES` | read | host cycles the last sequence took |

Every read of the block is free of side effects: a status query never starts,
stops or clears anything. Only writes of `RST_CTRL` and `RST_WDOG` act. The
map is fixed, so a runner, a runtime or a daemon may rely on it.

On a kernel without the block, the two words a host writes fall on read-only
registers (`RST_CTRL` on `VERSION`, `RST_WDOG` on `STATUS`), so a write there
does nothing. Read `RST_ID` first all the same.

`FOLDSIM_REG_RST_STATUS` bits:

| Bit | Macro | Meaning |
|---|---|---|
| 0 | `FOLDSIM_RST_STATUS_BUSY` | a sequence runs |
| 1 | `FOLDSIM_RST_STATUS_DONE` | the last sequence drained, reset and reopened the kernel |
| 2 | `FOLDSIM_RST_STATUS_REFUSED` | a master did not drain; nothing was reset; the masters stay quiesced |
| 3 | `FOLDSIM_RST_STATUS_UNSETTLED` | reset, but the kernel did not go quiet; its masters stay isolated |
| 4 | `FOLDSIM_RST_STATUS_DIRTY` | answers were dropped or write beats filled: load a new image before the next run |
| 5 | `FOLDSIM_RST_STATUS_DRAINED` | now: no master has a transaction in flight |
| 6 | `FOLDSIM_RST_STATUS_WDOG` | the watchdog fired (sticky) |
| 7 | `FOLDSIM_RST_STATUS_ISOLATED` | the masters are isolated |
| 11:8 | `FOLDSIM_RST_STATUS_STEP(s)` | the sequence's step |
| 12 | `FOLDSIM_RST_STATUS_ACTIVE` | the kernel still issued requests when the sequence closed (DONE all the same) |
| 13 | `FOLDSIM_RST_STATUS_CTL_LOST` | a host access the control endpoint never answered was answered here (sticky) |
| 31:16 | `FOLDSIM_RST_STATUS_COUNT(s)` | sequences ended (DONE, REFUSED or UNSETTLED) |

### The sequence

A write of `RST_CTRL` bit 0 starts it. The steps (`S_*` in
`foldsim_afu_reset`, with their `STEP` values):

| Step | `STEP` | What happens |
|---|---:|---|
| QUIESCE | 1 | No new AR or AW leaves any master; what is in flight finishes. All drained: HOLD. Not within `TIMEOUT` (2^20 host cycles): REFUSED, nothing reset, the gates keep quiescing. |
| HOLD | 3 | Host accesses to the control endpoint are held; the one in flight finishes. |
| RESET | 4 | The kernel's reset (`core_reset`) for at least `RESET_CYCLES` (64) host cycles, and the virtual memories' pools' hard reset. The gates now answer the masters in the interconnect's place. |
| SETTLE | 5 | The kernel comes out of reset; its controllers finish their reset drains against the gates. Quiet: CLOSE. Still issuing after `SETTLE_CYCLES` (2^20): CLOSE anyway, with `ACTIVE` set. |
| CLOSE | 6 | The gates finish what they took and take nothing new. Not within `SETTLE_CYCLES`: UNSETTLED, the masters stay isolated. |
| REOPEN | 7 | The masters are on the interconnect again: DONE. |

A gate in QUIESCE never withdraws an offered VALID, and it lets writes already
begun finish (`foldsim_axi_drain.sv`, header). Two fallbacks keep a stuck
master from holding the interconnect: a burst the master does not finish is
finished by the gate with no byte enabled, and R or B beats the master does
not take are taken and dropped. Either sets `DIRTY`.

While a sequence runs, the virtual memories' `zero` input is held low
(`foldsim_afu.sv.in`): a controller would otherwise write zeros over its image
after the reset. The host places and clears the virtual-memory region again
after the reset ([host_runtime.md](host_runtime.md)).

### Using it

1. Read `RST_ID` (0x1000). If it is not `0x46525354`, the kernel has no
   drain-then-reset: do not program over it while it may be hung; a cold power
   cycle of the card is the safe way out.
2. Read `RST_STATUS` and keep its `COUNT` (bits 31:16).
3. Write `FOLDSIM_RST_GO` (1) to `RST_CTRL` (0x1004). A write while a sequence
   runs is ignored.
4. Poll `RST_STATUS` until `COUNT` moves. Reads are free of side effects.
5. Act on the outcome:

| Outcome | Next |
|---|---|
| `DONE` | The kernel is reset and its masters are back on the interconnect. A new run or a new image is safe. |
| `DONE` + `DIRTY` | Safe to program; load a new image before the next run, since the kernel's AXI side lost answers. |
| `UNSETTLED` | The masters stay isolated: a design load is safe, the kernel is not clean. A new sequence resets the kernel again, still isolated. |
| `REFUSED` | A master did not drain (`RST_REFUSED` names it). Nothing was reset. A design load is unsafe while `DRAINED` is low. Wait and retry; if a memory never answers, the interconnect itself is stuck. |

Park before every load, including the next host's. The VRT library programs
the image when the host opens the card, so the host that ran last must park
the kernel at its exit, in the same process: write `FOLDSIM_RST_PARK` (4)
instead of GO and wait for `COUNT` to move (`DONE` with `ISOLATED`). A kernel
with direct HBM ports (`m_axi_hbm_<p>`) needs this most: a load that cuts a
transaction on one leaves that port of the static shell wedged until the shell
is reset, for every later image. At open, a host that finds `ISOLATED` set
runs a GO sequence before its first run
([host_runtime.md](host_runtime.md#timeouts-and-recovery)).

### The control port always answers

`foldsim_afu_reset` answers the host's control port in every state, so a host
access always ends:

- While the kernel is in reset (any reset), a read returns all ones.
- An access the control endpoint leaves unanswered for `CTL_TIMEOUT` (4,096)
  host cycles is answered by the sequencer: a read returns all ones and
  `RST_STATUS` bit 13 is set.

This is what makes rule 3 above safe for foldsim kernels.

### The watchdog

`RST_WDOG` counts host cycles since the target last finished a cycle (the
first memory port's reset token taken, `progress` in `foldsim_afu.sv.in`).
Past the limit it sets the sticky `WDOG` bit. It only reports; it never resets
anything. Clear it with `RST_CTRL` bit 1.

### Tests

`test/Simulation/afu-drain-reset.test` runs the three modules in Verilator
against stressed AXI4 memories: sequences with traffic running, slow and
reordered answers, shell resets at random, a gate in its own clock, and the
REFUSED, mid-burst, stuck-response, watchdog and dead-endpoint scenarios.
Mutants of the gate (`test/Simulation/Inputs/drain_mutants.py`) must fail it.
`test/Driver/flow-vport-direct.test` checks that the kernel source list carries
the three files and that the kernel elaborates with them;
`test/Driver/flow-endpoint-slr.test` checks that the floorplan pins the PC
demux's gates (`drain_m0..3`) beside the demux.

## What recovery cannot fix

The drain-then-reset needs a live control port and an interconnect that
answers. It cannot help when:

- the host-control path in the shell (outside the kernel) is itself stuck;
- a memory never answers a request already on the NoC (the sequence is then
  REFUSED);
- an access arrives while the region is being reconfigured.

In those cases, a cold power cycle of the card is the way back. The shell-side
fixes are listed in [limitations.md](limitations.md).

## Related documents

- [host_runtime.md](host_runtime.md): the host runtime's open, timeout and
  close sequence, and the in-process emulator.
- [shell.md](shell.md): the kernel shell and its full register map.
- [results.md](results.md): the card results.
- [limitations.md](limitations.md): what still needs a new static shell.
