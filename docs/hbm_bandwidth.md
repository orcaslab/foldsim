# HBM bandwidth: how virtual memories reach device memory, and what limits them

A simulator that keeps state in HBM ([virtual memories](glossary.md#vmem),
[state_and_memory.md](state_and_memory.md#in-hbm-virtual-memories)) is exact
whatever the memory does: a slot whose row has not come back waits in a
bubble. How many bubbles it takes is a matter of bandwidth and latency. This
guide explains where a controller's traffic goes on each card, what bounds
it, which options change that, and how to read the kernel's counters to see
which bound a run hits.

The measured numbers here are examples, each with its card and shell named.
Your design's will differ.

## Contents

- [The path from a controller to HBM](#the-path-from-a-controller-to-hbm)
- [What limits a controller](#what-limits-a-controller)
- [Per-member beats](#per-member-beats)
- [More controllers: pools and K](#more-controllers-pools-and-k)
- [XRT cards: one pseudo-channel per master](#xrt-cards-one-pseudo-channel-per-master)
- [Lanes: one controller over several channels](#lanes-one-controller-over-several-channels)
- [Read ids on single-thread ports](#read-ids-on-single-thread-ports)
- [Reading the telemetry](#reading-the-telemetry)
- [Defaults per card](#defaults-per-card)
- [Tests](#tests)

## The path from a controller to HBM

Each virtual memory, group or pool has one controller in the kernel
(`foldsim_vmem`, `foldsim_vport_ctl`, `foldsim_vmem_group`,
`foldsim_vmem_pool`; [shell.md](shell.md#virtual-memory-controllers-and-static-ports)).
A controller issues AXI bursts on a 512-bit master `m_axi_mem_<i>` in the
kernel clock. `flow/v80/vmem_ports.py` gives each controller its own master
while masters remain (32 in all), and shares masters beyond that
([flow_guide.md](flow_guide.md#the-virtual-memories-masters)).

| Card | Where a master goes | Example of the raw rate |
|---|---|---|
| V80 | the NoC into HBM (`sp=...:MEM`), one 32 GB window shared by every master | all masters busy, asl12 shell: 56 GB/s read in total |
| U55C | the platform's HBM switch into the pseudo-channels it is linked to (`sp=...:HBM[k]`) | one pseudo-channel: 12.1 GB/s (`xbutil validate -r mem-bw`) |

On the V80 every master sees the whole window. On the U55C a master is fast
only into its own pseudo-channel, so how the masters are linked matters
([below](#xrt-cards-one-pseudo-channel-per-master)).

## What limits a controller

A controller's traffic per frame is bounded by the first of these:

1. **Its master's data path.** A master moves at most one 512-bit beat (64
   bytes) per host cycle on R and one on W. A row of `B` bits costs
   `ceil(B / 512)` beats.
2. **Reads in flight.** A controller's reads go out on one AXI id and come
   back in order. With `L` host cycles of round trip and `n` reads in flight,
   it cannot exceed `n / L` reads a host cycle. The controllers keep up to
   `VMEM_OUTSTANDING` reads in flight (128 unless `foldsim --hbm-round-trip`
   sets it; `foldsim_afu.sv.in`); the platform's side of the port must accept as many (on an XRT card,
   `flow/xrt/package_xo.tcl` asks for 64).
3. **The memory behind the master.** The pseudo-channel or NoC path it
   reaches, shared with the other masters there.
4. **The controller's own rate.** A controller takes one read and one write
   a host cycle. A group or pool takes its members' requests round robin from
   FIFOs, still one a host cycle.

A frame's length in host cycles is at least its busiest controller's beats
(bound 1). That is the first number to compute for a design.

## Per-member beats

A group or pool keeps every member's rows at the width of its widest member.
With the static-port controller (`--vmem-controller vport`), each request of
a member moves only that member's own beats, `ceil(member bits / 512)`, not
the whole row (`foldsim_vport_ctl` `VAR_LEN`, in `foldsim_vmem_pool` and
`foldsim_vmem_group`). The rest of a row is padding that is never read or
written. Nothing more needs enabling. The default controller (`foldsim_vmem`)
keeps whole rows, because its host cache holds whole rows.

Example (V80, asl9 shell, 100 MHz): a design of 16 leaves, each with four
narrow virtual memories and one 1600-bit memory in one pool. Before, every
narrow access moved the 1600-bit row's 4 beats. Host cycles per target cycle
at 16 leaves went from 301.8 to 158.8, with every run exact.

## More controllers: pools and K

`--vmem-group` decides which memories share a controller
([state_and_memory.md](state_and_memory.md#sharing-controllers-groups-and-pools)).
For bandwidth, the pool forms matter:

| Value | Controllers |
|---|---|
| `pool` | One pool per read-during-write order, for every virtual memory of the design. |
| `pool:K` | K pools per order; the memories given out by load (largest first, to the least loaded). |
| `pool:K~` | K pools for the busiest order, and for each other order its share of the busiest's load, rounded up (at least one). |
| `slr`, `slr:K`, `slr:K~` | The same per SLR group and order (needs `--slr-groups`). |

A memory's load is its entries a frame times its beats, times its weight from
`--vmem-weights` (a JSON object by port `vm<k>` or memory name; default 1).
Without weights, every memory counts as accessed once per instance a frame.
Measured accesses (from a trace or a profile) give a much better split when a
few memories carry most of the traffic.

**Choosing K.**

1. Compute each pool's beats a frame for K = 1, 2, 3, ... (the driver prints
   the pools it made; the load is entries x beats x weight).
2. Stop when the busiest pool's beats no longer fall: one memory's beats
   cannot be split over pools, so the busiest single memory is a floor.
3. Use `~` when the orders' loads are uneven: it keeps one controller for an
   order that is nearly idle instead of K.

Each pool is a controller and a master. Area grows with K, and so does the
master count, which is at most 32 in all.

Example (V80, asl9 shell): the 1600-bit design above with `--vmem-group
pool:4` (four masters instead of one) went from 158.8 to 146.1 host cycles a
target cycle. Example (V80, a 16-SM GPU design, measured weights):
`slr:3~` made 6 controllers instead of `slr:3`'s 12. The busiest pool dropped
from 284.5M to 101.3M beats per run, which is the floor of its two widest
memories.

## XRT cards: one pseudo-channel per master

On a U55C, a master linked to `HBM[0]` reaches only that 512 MB
pseudo-channel at its full rate. If every master is on `HBM[0]`, every
controller queues on one pseudo-channel. Two pieces fix that:

- **The link.** `gen_platform.py --emit xrt-link` keeps the memory ports'
  masters on `HBM[0]` (they share the target's memory) and gives each
  virtual-memory region master a pseudo-channel of its own
  ([cards.md](cards.md#3-the-connectivity)).
- **The masters' windows.** The region is one address range, but each region
  master now reaches a different bank. Each master `m_axi_mem_<i>` adds a
  host-written, 4 KiB aligned offset, `MWIN(i)`, to every address it sends
  (`foldsim_afu_reset`, registers `MWIN_INFO` at `0x1020` and `MWIN(i)` at
  `0x1100 + 8i`). The host puts a copy of the region in each region master's
  bank and sets the window to the copy's address minus the region's
  ([host_runtime.md](host_runtime.md#the-masters-windows)). The windows are
  zero after configuration, so a host that never writes them, such as the
  V80's, sees no change (unless the kernel was built with
  [default windows](#default-windows-one-pseudo-channel-per-master-without-the-host)).

Example (U55C, 16 leaves of the design above, 5 region masters): host
cycles a target cycle at 16 leaves went from 684 (all masters on `HBM[0]`) to
267 (each region master on its own pseudo-channel), 24 of 24 runs exact.

## Default windows: one pseudo-channel per master without the host

The windows also help where every master reaches all of memory, as on the
V80: region masters that share one pseudo-channel queue behind each other's
mixed reads and writes there. Windows a pseudo-channel apart give each
controller's master a channel of its own. A host that cannot be changed
never writes the windows, so the kernel can be built with them:

```toml
[platform]
mem_window_stride = 0x4000_0000   # region master j at first + j x stride (bytes, 4 KiB aligned)
mem_window_first  = 0x4000_0000   # optional, default 0
```

`foldsim_flow.py kernel-vh` writes `FOLDSIM_MEM_WINDOW_FIRST` and
`FOLDSIM_MEM_WINDOW_STRIDE` (and `FOLDSIM_MEM_WINDOW_MASTERS` when some
master keeps window 0, below); `foldsim_afu` gives them to `foldsim_afu_reset`
(`MWIN_DEFAULT`), whose window registers then hold `first` + *j* · `stride`
for region master *j* (window `FOLDSIM_MWIN_PORTS` + *j*) from the moment the
kernel is configured. No reset changes them, `MWIN(i)` reads them back, and a
host that knows the windows can still write them. The memory ports' masters
and the profile ring's keep window 0. Without the keys nothing changes.

Master *j*'s rows are then at `VMEM_BASE` + `first` + *j* · `stride` + the
controller's offset, where the host neither clears nor looks. That is correct
only when the kernel never depends on what memory held there:

- A region master gets its window only when every controller on it answers
  never-written rows on chip, one bit per row: `known_zero` 1 and `kz_shift`
  0 in `foldsim_sim.json` (`--vmem-known-zero-bits` large enough). With a bit
  per block of rows, one written row sends the reads of the block's other
  rows to memory. A master with a controller that does not keeps window 0:
  its rows stay in the region the host clears, as without the keys, and the
  other masters keep their places, `first` + *j* · `stride`.
  `FOLDSIM_MEM_WINDOW_MASTERS` has a bit per region master with a window,
  `kernel-vh` names the masters without one, and `MWIN(i)` reads 0 for them.
- Both controllers make a never-written row's first write whole: the bytes
  its mask leaves out are written as zeros, so byte-masked memories
  (`mask_width` above 1) need nothing more. `foldsim_vmem` does it in its
  write buffer; `foldsim_vport_ctl` (`--vmem-controller vport`, pools and
  groups included) writes all the beats of the request with every strobe
  set. A pool member's rows are its own and always of its own beats, so the
  beats a later read fetches are the ones that first write covered.
- `FOLDSIM_VMEM_KNOWN_ZERO` must not be 0.
- Nothing else may be in the region or read it: static ports and fixed
  engines on the region masters and `s28` region controllers have no such
  bits, and a snapshot readout (`--snapshot-port`) has the host read the rows
  back from where it placed the region.

`kernel-vh` refuses the keys with a message naming the first of the last two
it finds, a value that is not 4 KiB aligned, a kernel without region masters
or with none left that can have a window, and a stride smaller than the
region when there are several masters.

Two things the flow cannot check are the host's:

- The host must follow the region protocol of
  [shell.md](shell.md#virtual-memory-region-protocol): each time it says the
  region is zero (`VMEM_ZERO` = 1), a write of `VMEM_BASE_LO` or a reset of
  the kernel came since the last run, because only those clear the
  controllers' bits, and `VMEM_ZERO` is 1 before the simulator's first
  request. A host that clears the region in place and writes `VMEM_ZERO`
  alone, or runs with `VMEM_ZERO` = 0 on a region it cleared, reads rows
  from the windows that it never cleared.
- The windows must point at memory the host uses for nothing else: it does
  not know that the kernel writes there. On the V80 the region is in the
  32 GB HBM window at `0x40_0000_0000` and a pseudo-channel is 1 GiB, so
  `first` and `stride` are multiples of 1 GiB that keep
  `VMEM_BASE` + `first` + *j* · `stride` inside it and off the target's
  memory and the profile ring.

Measured on the V80 card, design H (4 `foldsim_vport_ctl` controllers on 4
NoC region masters, 100 MHz, one bitstream; host cycles per frame):

| Leaves | All masters in one pseudo-channel | Windows 1 GiB apart |
|---|---|---|
| 16 | 146.2 | 64.4 |
| 8 | 76.1 | 44.2 |
| 1 | 45.7 | 37.6 |

All runs were exact, also with the windows set and no host write into the
windowed channels (stale rows of earlier runs there), which is the case the
default windows rely on. Those runs set the windows from the host; the
default windows give the same addresses.

## Lanes: one controller over several channels

Lanes and everything on direct HBM masters (the `[platform]` keys `hbm_direct`,
`hbm_vmem`, `hbm_vmem_lanes`, `hbm_mhz`, `hbm_clock`, `hbm_kernel_width`,
`hbm_vmem_windows`; the same-clock crossing; the SLASH linker's clock-converter
root, `hbm_port_root=cdc`) are built only with `cmake -DFOLDSIM_HBM_LANES=ON`.
Without it the flow refuses those keys by name ("... which this foldsim is
built without (set -DFOLDSIM_HBM_LANES=ON)") and its outputs are the NoC
path's. Windows, per-member beats, pools, PARK and the stray-answer gate stay
on in every build: they are faster at every load.

- Turn it on for a design with heavy HBM load: design H (the 4-SM GPU with
  its state in HBM) runs 2.1x faster on direct lanes at 16 leaves.
- Leave it off for light load: one leaf (count 1) is about 11 % slower on
  lanes, whose clock crossing and HBM round trip only bandwidth hides.
- On the V80 it needs the asl12 shell (the SLASH linker that binds kernel
  masters to HBM ports).

A master that reaches one pseudo-channel is held to that channel's rate,
and under load to far less. Reads queue in the memory, and the round trip
grows with them. One controller on one channel stays latency-bound however
many reads it keeps in flight. Lanes spread one controller's rows over
several channels instead.

With `[platform] hbm_vmem` (a list of HBM channels free for them), every
`foldsim_vport_ctl` controller (`--vmem-controller vport` with
`--vmem-group`: a pool, or a memory alone) stripes its rows over its own
direct masters `m_axi_hbm_<p>`, its *lanes*, in place of its `m_axi_mem`
master. Beat *j* of a row goes to lane *j* mod *N*, each lane on a channel of
its own, and the answers come back in request order. The flow chooses each
controller's lane count from the members' requests
([flow_guide.md](flow_guide.md#inputs-the-manifest)): a narrow member whose requests are
one beat keeps one lane, and whole rows take up to a lane per beat
(`hbm_vmem_lanes` caps it).

On an XRT card, the lanes need three more manifest settings and a host step:

- `hbm_clock = "kernel"` and `hbm_kernel_width = 512`: the lanes are 512-bit
  masters in the kernel's clock, packaged as any master; the card's HBM
  switch converts them to the pseudo-channel's width. (The default width,
  256, is for the V80's SLASH linker, whose interconnect converts the clock
  only.)
- `hbm_vmem_windows = true`: every lane's region starts at 0, and the lane's
  window (`MWIN`, numbered after the `m_axi_mem` masters' windows) moves it
  into a buffer in the lane's own bank. `hbm_vmem` then only says how many
  channels the lanes may use; the link decides which.
- The link: `gen_platform.py --emit xrt-link --hbm-masters <lanes>` gives
  each lane the next pseudo-channel after the region masters'.
- The host gives each lane a buffer in its bank (at least the region's size,
  4 KiB aligned) and writes that buffer's address to the lane's window. A
  lane zero-fills its own region, so the buffer needs no copy
  ([cards.md](cards.md#6-run)).

Example (U55C, the 16-leaf design above, `pool:4` controllers on 7 lanes,
`HBM[1]` to `HBM[7]`, one read id): host cycles a target cycle went from 267
to 74 at 16 leaves and from 146 to 59 at 8 leaves, 12 of 12 runs exact. At 1
leaf it went from 44.7 to 49: a run that small is latency-bound, and a
striped row waits for its slowest lane.

## Read ids on single-thread ports

A controller can spread its reads over several AXI ids
(`foldsim_vmem` `READ_IDS`). On the U55C, each kernel port into the HBM
switch is single-thread: a read on another id waits there for every read of
the last. Set `[platform] mem_read_ids = 1` for such a platform, so each
controller's reads go out in one ring on one id. The kernel's
`C_M_AXI_MEM_READ_IDS` defaults to it.

Example (U55C, the 5-region-master design above): host cycles a target cycle
at 16 leaves went from 267 to 256 (4 %). That design's bound was each
channel's round trip under load, which lanes address.

## Reading the telemetry

Every count below is a register read; [shell.md](shell.md#register-map) has
the offsets.

- **H.** `HCYCLES` / `TCYCLES`: host cycles per target cycle. This is the
  number to lower. Compare it only between images at the same kernel clock.
  HBM's latency is fixed in nanoseconds, so a latency-bound design's H rises
  with the clock. Across clocks, compare target cycles a second (the clock
  over H). Example (V80, a 16-SM GPU image): at 53 and 75 MHz, H was 15.0k
  and 20.5k, but target cycles a second rose only 3 to 4 %.
- **A controller's counters.** Write the controller's index to
  `VMEM_TEL_SEL`, wait a few cycles, then read `VMEM_TEL(0..6)` (48 bits
  each). Controllers are numbered as `foldsim_kernel.vh` lists them: the
  memories (or groups and pools), then the static ports, then the fixed
  engines.

  | Counter | `foldsim_vmem` | `foldsim_vport_ctl` (and pools, groups of `--vmem-controller vport`) |
  |---|---|---|
  | 0 | reads taken | reads taken |
  | 1 | writes taken | writes taken |
  | 2 | reads answered on chip | reads answered as zero (rows not written since the zero fill) |
  | 3 | row fetches (AR) | host cycles a read waited for AR |
  | 4 | write-backs (AW) | host cycles a write waited for AW |
  | 5 | host cycles with no room for the simulator | host cycles with no room for the simulator |
  | 6 | host cycles with a read on AXI | host cycles with a read on AXI |

- **A memory port's AXI counters.** `MEM_AXI(p, i)`: AR, R, AW, W and B
  handshakes, host cycles with no R while reads are out, and host cycles
  with R offered and not taken.

How to tell the bounds apart, for the busiest controller over a run of `C`
host cycles:

| What you see | The bound |
|---|---|
| Its beats (reads x beats + writes x beats) close to `C` | the master's data path: split the controller (more pools, a larger K) or narrow its rows |
| Counter 6 close to `C`, beats far below `C` | reads in flight against the round trip: latency-bound. More reads in flight or more masters help; a faster memory does not |
| Counter 5 (no room) large, counter 6 small | the controller's request rate or its FIFOs; a group's members waiting on each other |
| Several controllers latency-bound on one pseudo-channel (XRT) | the masters share a bank: link them apart (`xrt-link`) |
| One controller latency-bound alone on its channel | the channel's round trip under load: lanes (`hbm_vmem`) |

Example (U55C, the 5-master design above): the busiest master moved about
2.4 GB/s against the 12.1 GB/s of one pseudo-channel, with a read on AXI
nearly every cycle. That run was latency-bound, not bank-bound.

## Defaults per card

| | V80 | U55C (XRT) |
|---|---|---|
| Per-member beats | with `--vmem-controller vport` | the same |
| Controllers | one per memory, or as `--vmem-group` says | the same |
| Masters | NoC masters, one per controller up to 32 | the same masters, packaged with 64 transactions in flight |
| Link | all masters on the NoC window | `xrt-link`: memory ports on `HBM[0]`, each region master on its own pseudo-channel; or all on `HBM[0]` |
| Windows | zero, or the region masters' defaults (`mem_window_stride`) | set by the host for the per-channel link and for lanes |
| Lanes | `hbm_vmem`, direct HBM ports | `hbm_vmem` with `hbm_clock = "kernel"`, `hbm_vmem_windows = true`, `xrt-link --hbm-masters` |
| Read ids | all of the id width's | `mem_read_ids = 1` |

## Tests

- `test/Simulation/vmem-pool.test`: every burst a pool issues has its
  member's beats, at latencies 1 to 600 with stalls.
- `test/Simulation/static-vmem-pool.test`: `--vmem-group pool`, and `slr:2~`
  with weights, exact with the FIFOs held full.
- `test/Driver/vmem-group.test`: the driver's pool forms and refusals.
- `test/Simulation/afu-mwin.test`: the windows on every master's addresses,
  and their defaults.
- `test/Driver/flow-mem-windows.test`: `mem_window_stride`, what it is
  refused for, masters that keep window 0, and the generated top's windows
  and addresses.
- `test/Simulation/vport-ctl.test`, `vmem-pool.test`, `vmem-controller.test`
  (`+stale`): byte-masked first writes over memory that was never cleared.
- `test/Driver/flow-xrt-link.test`: the per-channel connectivity, lanes
  included.
- `test/Simulation/vport-lanes.test`: a controller on 1 to 4 lanes against
  a reference memory, with stalls and resets in flight.
- `test/Driver/flow-vmem-lanes.test`: lane counts, the lanes' windows,
  `hbm_vmem_windows` and `mem_read_ids`.
- `test/Simulation/vmem-controller.test`: a controller on one read id.
