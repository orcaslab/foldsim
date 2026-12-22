# State and memory

A folded simulator keeps the state of many target instances in one physical
[copy](glossary.md#copy) of their [class](glossary.md#class). Where that state
lives decides most of a fold's area, whether it fits the FPGA, and how fast it
runs. This document explains the places state can live, how the compiler
chooses among them, and the hardware that moves state to and from device
memory.

Readers should know [FAME-5](glossary.md#fame-5): one copy simulates its
instances in turn, one [thread](glossary.md#thread) per instance, so every
register of the class exists once per thread. See
[architecture.md](architecture.md) for the model and
[shell.md](shell.md) for the kernel modules named here.

## Contents

- [What state a fold has](#what-state-a-fold-has)
- [The places state can live](#the-places-state-can-live)
- [On chip: stores and their kinds](#on-chip-stores-and-their-kinds)
- [Paged state and state in RAM](#paged-state-and-state-in-ram)
- [In HBM: virtual memories](#in-hbm-virtual-memories)
- [Sharing controllers: groups and pools](#sharing-controllers-groups-and-pools)
- [Static ports, engines and rings](#static-ports-engines-and-rings)
- [Choosing the state home](#choosing-the-state-home)
- [The region in device memory](#the-region-in-device-memory)
- [Tests](#tests)

## What state a fold has

A copy of a class holds, per instance:

- **Register stores.** Each target register becomes a store with one entry
  per instance, read combinationally into a read register
  (`tools/foldsim/foldsim_storage.py`, module docstring).
- **Memory stores.** Each target memory becomes a store of the target's depth
  times the instances.
- **Links.** Values that pass between classes are held in link memories
  between their producer and reader (see [architecture.md](architecture.md)).

A fold also keeps pipeline stores for folded fixed-latency pipelines, and the
per-instance read buffers of memories kept off chip.

## The places state can live

```mermaid
flowchart TB
    subgraph chip["On chip (the V80 dynamic region)"]
        ff["Flip-flops<br/>(registers)"]
        lr["LUTRAM<br/>(distributed)"]
        br["Block RAM<br/>(RAMB36)"]
        ur["Ultra RAM<br/>(URAM288)"]
    end
    subgraph dev["Device memory (HBM)"]
        vm["Virtual memories<br/>rows per instance"]
        pg["Pages off chip,<br/>link streams, ring images"]
    end
    ff --- lr --- br --- ur
    ur -.->|"--state auto relieves<br/>an over-full pool"| vm
    br -.-> pg
```

| Place | Read | Capacity per primitive | Notes |
|---|---|---|---|
| Flip-flops | any, combinational | one flop a bit | The default for small state. Costly in LUTs for wide or deep threading. |
| [LUTRAM](glossary.md#lutram) (distributed) | combinational | a LUT: 64 × 1 (SLICEM) | One write port; one LUT per read port. |
| [BRAM](glossary.md#bram) (block) | registered | RAMB36: 512 × 72 … 32K × 1, or half (18K) | Two ports (a write and a read). |
| [URAM](glossary.md#uram) (ultra) | registered | URAM288: 4K × 72 | Two ports, as block RAM. |
| [HBM](glossary.md#hbm) | registered, long latency | the device memory | Through a kernel controller; a late read is a bubble. |

The table follows `tools/foldsim/foldsim_storage.py`. Its constants
(`REGION`, `URAM`, `WRITE_PORTS`, `BLOCK_STATE_GAP`) are the numbers the cost
model uses; see [cost_model.md](cost_model.md).

## On chip: stores and their kinds

### The rules a kind must meet

A store can take a kind only if the kind meets its ports and its read latency
(`tools/foldsim/foldsim_storage.py`):

- **Read latency.** A register store reads combinationally. It can live in
  block or ultra RAM only if it is read a host cycle early, which needs a
  *state gap* of 4 (`BLOCK_STATE_GAP`). A memory the target reads
  combinationally takes neither block nor ultra RAM.
- **Read ports.** Read ports beyond the kind's are copies of the RAM, each
  with the write and one read, as Vivado builds them. `foldsim-fold-static`
  makes this explicit for ultra RAM: `splitUltraReadPorts` in
  `lib/Transforms/StaticFold.cpp` gives an ultra RAM with more than one read
  port one copy per read port. Without it, Vivado silently ignores
  `ram_style "ultra"` for a memory read twice and builds it in block RAM.
  The cost model prices the same copies, so the build matches the count.
- **Write ports.** Write ports beyond the kind's would need slots of several
  host cycles. `foldsim_storage.py` reports the [II](glossary.md#ii) floor
  this sets (`ii_floor`).

### Choosing a kind

| Option | Effect |
|---|---|
| `--storage <model>:<store>=<kind>,...` | Fixes a store's kind (`registers`, `distributed`, `block`, `ultra`: a Vivado `ram_style`). `<store>` is a memory by name, `regs`, or `regs>=<width>` (`foldsim-fold-static`'s `storage` option, `include/foldsim/Passes.td`). |
| `--storage auto` | With `--copies auto`: a kind per store, chosen with the fold degree against the V80 region (`foldsim_storage.py`). |
| (no rule) | The pass's default rules. |
| `--memory-registers auto\|off\|REGEX` | Keeps memories as registers, a register an entry (`foldsim-memories-to-registers`). `auto` picks those cheaper so, such as an associative table read at every entry. |
| `--block-state-depth N` | With `--registered-state`: thread state of models of at least N threads asks for block RAM (`foldsim-compose`). |
| `--block-state-width N` | With `--block-state-depth`: only thread state of at least N bits asks for block (or ultra) RAM; narrower state keeps the default storage (`foldsim-compose`). |
| `--block-state-budget N` | With `--block-state-depth`: the thread state takes at most N RAMB36 in block RAM, counted in threading order; the stores of at least 72 bits past it ask for ultra RAM, narrower ones stay in block RAM (`foldsim-compose`). |
| `--link-block-depth N`, `--link-ultra-depth N` | With `--static`: a link memory at least N deep that is its reader input's only source and is never forwarded becomes a block (or ultra) RAM, its output register the read register. |

`assign` in `foldsim_storage.py` picks a kind per store. It first takes the
cheapest kind of each store, pricing every resource by its share of the
region. Then, while a resource is over capacity, it makes the moves that
relieve it at the least price, never pushing another resource over. A point
that still exceeds a capacity does not place.

### Why the kind matters for routing

`foldsim_storage.py` also estimates routability. It fits Vivado's initial
global routing utilization against a routing load
`L = LUTs + 24 RAMB36 + 26 URAM288` and how densely the placement may pack it
(`congestion`, `ROUTE_LIMIT` = 31.65 %). Moving state out of LUTs into block
RAM is not free of routing: each RAM carries its signals. See
[cost_model.md](cost_model.md).

## Paged state and state in RAM

Two on-chip schemes keep a copy's per-instance register state in RAM rows
instead of flops.

**Paged register state** (`--page P|MODEL:P,...`, `foldsim-fold-static`'s
`page` option). A copy of several instances keeps its registers in one page
RAM per region. It moves one instance's state in and out P host cycles at a
time, double-buffered: pages are read into a fetch buffer over the P slots
before the state pass, and the next state is written back from a write-back
buffer. The frame is then at least P × threads. `--page auto` picks the
paging that fits the V80 region at the shortest frame
(`choose_pages` in `tools/foldsim/foldsim_degree.py`). `--page-rows` and
`--page-memories` let memories page as rows too. With pages off chip,
`--page-hbm-window K` keeps an on-chip window of K instances' pages per copy.

**State in RAM** (`--state-in-ram CLASS[:MIN_BITS[:P|auto]],...`). The
written register bits of an instance are kept in a RAM of a row per instance
(times P, plus a pass), in 72-bit columns with a mask lane as write enable.
With P = 1, the row is read in place two host cycles ahead and written a host
cycle after the state pass (a state gap of 4).

## In HBM: virtual memories

A *virtual memory* is a target RAM whose rows for every instance are kept in
device memory, behind a kernel controller, instead of on chip
(`--virtual-memories REGEX`, with `--static`). The memories must be
registered-read in the target. A slot whose read is not back waits in a
bubble.

### The port contract

The simulator talks to each virtual memory `k` through a `vm<k>` port
(`foldsim_afu.sv.in`, macro `FOLDSIM_VMEM`):

| Signal | Direction | Meaning |
|---|---|---|
| `rd_valid`, `rd_inst`, `rd_row` | to controller | A read of instance `rd_inst`, row `rd_row`. |
| `wr_valid`, `wr_inst`, `wr_row`, `wr_data`, `wr_mask` | to controller | A write. |
| `rsp_valid`, `rsp_inst`, `rsp_data` | from controller | A read's row, tagged with its instance, in any order across instances. |
| `free` | from controller | Room in the request queue. The simulator issues only when `free` allows. It is 0 until the runtime places the region. |

The controller keeps the RAM's semantics: a read observes every earlier write
of its row. `RDW_READ_FIRST` sets the order of a read and a write in the same
host cycle.

### The controller: foldsim_vmem

`foldsim_vmem` (`shell/rtl/foldsim_vmem.sv`) keeps one RAM's rows for every
instance behind a 512-bit AXI4 master.

- **Layout.** Row `row` of instance `inst` lives at
  `base + ((row * INSTANCES + inst) << log2(ROW_BYTES))`. `ROW_BYTES` is a
  power of two. A row of at least 64 bytes is one burst that never crosses
  4 KiB. A smaller row shares a 64-byte line with other rows: it is read as
  the whole line and written with its own byte strobes.
- **Pipeline.** Requests flow in order through four stages (X, Y, Z, R): the
  registered inputs and cache tags; the match against the cache and the write
  buffer; a write-buffer slot; and the answer, from the cache or buffer, or a
  read queued for AR.
- **Read after write.** AXI orders no read after a write. Each write has a
  sequence number, and a hazard table indexed by a hash of the row keeps the
  newest write's number. A read waits for the B of the newest write it
  depends on before it goes to AR.
- **Host cache.** With `CACHE_ROWS` > 0, a direct-mapped, write-back cache of
  rows in block RAM. Set per memory with `--vmem-cache-rows N|auto`; `auto` is
  a sixteenth of the memory's rows, at least 256, within
  `--vmem-cache-budget` (120 RAMB36 by default, `VMEM_CACHE_BUDGET` in
  `foldsim_storage.py`).
- **Write buffer forwarding.** With `FORWARD` (default, `--vmem-forward 1`), a
  read may be answered from the write buffer.
- **Known-zero rows.** With `KNOWN_ZERO`, one bit per row (or per block of
  2^`KZ_SHIFT` rows) says whether the row was written since the reset. While
  the host says the region is zero (`VMEM_ZERO`), a read of an unwritten row
  is answered on chip with zeros. `--vmem-known-zero-bits N` bounds the bits.
- **Reset.** A reset takes no request, drops reads not yet on AR, sends every
  write already taken to the cache or memory, writes back every dirty line
  and invalidates the cache. `free` returns only once memory has answered
  every transaction.
- **Region move.** A move ends use of the old region as a reset does, but the
  simulator keeps its state. The new base takes effect once everything in
  flight has been answered.

### Choosing which memories go to HBM

| Option | Effect |
|---|---|
| `--virtual-memories REGEX` | The registered-read memories whose names (or `<class model>:<name>`) match. |
| `--vmem-auto-bits N` | With `--static`: every registered-read memory of at least N bits. |
| `--vmem-auto-instance-bits N` | As above, by one instance's image (rows × width), so the same memories are virtual at every instance count. |
| `--vmem-cost` | A memory the rules pick stays on chip where its threaded image there costs fewer LUTs than as a virtual memory. |
| `--vmem-merge-lanes` | Arrays a front end split from one target RAM (byte lanes, ways) are one virtual memory. |
| `--vmem-row-bytes-min BYTES` | The smallest row in device memory (default 1: rows below 64 bytes share lines). |

### Controller kinds

`--vmem-controller {vmem,vport,s28}` chooses the kernel's controller of each
virtual memory, group or page engine:

| Value | Controller | Behaviour |
|---|---|---|
| `vmem` (default) | `foldsim_vmem` | Host cache, write buffer, hazard table, known-zero bits. |
| `vport` | `foldsim_vport_ctl` around a `foldsim_vport` | One AXI id, in order, counter fences instead of hazard tables and write buffers, a zero fill of the image after a reset instead of known-zero bits. Rows of at least 64 bytes. |
| `s28` | A type adapter per memory (`foldsim_vmem_adapter`), a local switch per class (`foldsim_vmem_lsw`), a central switch per domain root (`foldsim_vmem_csw`), built into the simulator per SLR group; one region controller per group in the kernel | The request and response words are laid out in `shell/rtl/foldsim_vmem_s28.vh`. |

The region controller of the `s28` path is not part of `shell/rtl` at this
commit, and `foldsim_afu.sv.in` does not instantiate one.
`test/Simulation/static-vmem-s28.test` runs the simulator-side units against a
behavioural region controller in its test bench.

## Sharing controllers: groups and pools

A controller per memory is simple but large. `--vmem-group` shares them:

| Value | Module | What shares a controller |
|---|---|---|
| `copy` | `foldsim_vmem_group` | A class copy's virtual memories of the same row size and read-during-write order. |
| `N` | `foldsim_vmem_group` | At most N of them. |
| `auto[:M]` | `foldsim_vmem_group` | M controllers in all (default 32), spread by expected accesses (`--vmem-weights JSON`, else instances). |
| `slr[:K]` | `foldsim_vmem_pool` | With `--slr-groups`: one controller (or K) per SLR group and read-during-write order, for the memories of every class in it. |
| `pool[:K]` | `foldsim_vmem_pool` | The same pools without SLR groups: one (or K) per read-during-write order for every memory. |
| `slr:K~`, `pool:K~` | `foldsim_vmem_pool` | K pools for the busiest group and order, each other its share of the busiest's load, rounded up. |
| (absent) | `foldsim_vmem` | A controller per memory. |

In every case the simulator's `vm<k>` ports are unchanged and each memory
keeps its own part of the controller's region.

**Groups** (`shell/rtl/foldsim_vmem_group.sv`). A copy evaluates one instance
a host cycle but may access every member memory in it. The controller takes
one read and one write a host cycle, so each member's requests wait in a FIFO
and leave round robin. A member's `free` is twice its free FIFO entries less
one; the simulator decides on the `free` it saw and issues four host cycles
later. Member `m`'s row `r` is the controller's row `MROW[m] | r`.

**Pools** (`shell/rtl/foldsim_vmem_pool.sv`). The members may differ in class,
instance count, rows, data and mask widths. Each has a descriptor: instance
bits `MIW` (the top `MTW` a tag of its own), row bits `MAW`, data bits `MDW`,
mask bits `MMW` and its block's first row `MBASE`. Member `m`'s row `r` of
instance `i` is the controller's row `MBASE[m] | (i << MAW[m]) | r`. The
compiler places the blocks largest first so they are aligned and disjoint.
With `--vmem-controller vport` a member's request moves only its own beats,
not the widest member's row. The memories go to pools by load (entries a
frame x beats x `--vmem-weights`); [hbm_bandwidth.md](hbm_bandwidth.md)
says how to choose K.

Both carry the controller's reset and move contract to every member: on a
reset the FIFOs' writes still reach the controller (their reads are
dropped), and only then does the controller's own reset start. The
drain-then-reset adds a hard reset (`reset_hard` in `foldsim_afu`) that resets
the pools' and groups' controllers at once, without that first drain. See
[shell.md](shell.md#the-drain-then-reset).

**Masters.** Controllers reach device memory through masters. When the kernel
has fewer masters than controllers (`FOLDSIM_VMEM_MASTERS`, or
`FOLDSIM_VMEM_ON_PORTS` to use the memory ports' masters),
`foldsim_vmem_share` puts several controllers on one master. `--stream-masters
K` spreads the state streams over K masters, the heaviest controller first
on the least loaded master. `--stream-stripe S` interleaves one controller's
rows over S masters (`foldsim_vmem_stripe`).

## Static ports, engines and rings

With a static schedule (`--static`), the compiler knows at which position of
the [frame](glossary.md#frame) each device-memory request is made. Several
mechanisms use that to need less per-request hardware.

```mermaid
flowchart LR
    sim["Folded simulator<br/>(static schedule)"]
    sim -->|"vm&lt;k&gt;"| ctl["foldsim_vmem / _group / _pool"]
    sim -->|"vp&lt;p&gt;"| vp["foldsim_vport<br/>(static port)"]
    sim -->|"ve&lt;k&gt;"| ve["foldsim_vmem_engine<br/>(fixed engine)"]
    ctl --> sh["foldsim_vmem_share"]
    vp --> sh
    ve --> sh
    vp -.->|"FOLDSIM_VPORT_DIRECT"| hbm2["m_axi_hbm_&lt;p&gt;<br/>(HBM channel)"]
    sh --> m["m_axi_mem_&lt;i&gt;"]
```

**Static ports** (`foldsim_vport`, `shell/rtl/foldsim_vport.sv`;
`--vport-engines` with `--page-engines`). One AXI4 master carries every
device-memory request the schedule placed on it: page rows, link-stream rows,
virtual memories' rows and ring images. The schedule puts at most one read
and one write on a port per position, so the port has no arbitration. One AXI
id keeps answers in order. Ordering AXI does not give is kept by counters and
a fence per read class (`--vport-fence-shift FS`), or by a hash table of
write numbers (`--vport-hz N`). Requests that follow each other in memory may
join into bursts within one 4 KiB page.

**Page engines** (`--page-engines N|auto`). With pages off chip, the page
columns are carried by at most N shared engines, one virtual memory of tagged
requests each, instead of a controller per column. `--vmem-on-engines` lets
target RAMs ride the engines too, with no controller or member queue per
memory.

**Fixed engines** (`foldsim_vmem_engine`, `shell/rtl/foldsim_vmem_engine.sv`;
`--vmem-fixed`, `--vmem-sir-engine`, `--vmem-link-engine`). The engine turns a
step's read into a fixed-latency pipe: the beat a read issued at step q
returns is `land_data` at step q + L. A landing ring of D beats, indexed by
the step, replaces per-request buffers, tags and tables. Every read waits for
the B of every earlier write. All sizes (D, L, the queues) are parameters of
the device, never of the instance count. `foldsim_vmem_seq` decodes which
member issues at a step from counters (each member is an arithmetic
progression of positions), with no table.

**Rings** (`--vmem-rings LEAD`, `lib/Transforms/VmemRings.h`). A virtual
memory's per-instance read buffer becomes a fixed ring of R entries, R set by
the schedule's window and not by the instance count. Each answer is written to
an image in device memory (a second virtual memory, a row per instance), and
a prefetch reads it back into the ring a lead before its first use.
`VmemRings.cpp` plans the positions and the fewest entries; the hardware is
built in `StaticFold.cpp`. `--vmem-ring-entries` bounds R (default 1024).

## Choosing the state home

The *state home* is where each class's state lives: on chip, paged on chip,
or in HBM. `--state auto` (with `--static`) chooses it, priced by
`choose_state` in `tools/foldsim/foldsim_degree.py`. It looks for the least
state off chip that lets the fold place and route on the V80 region at the
shortest frame, with [H](glossary.md#h) projected. It writes its choice to
`<out>/state.txt` (`choose_state` in `tools/foldsim/foldsim.py`).

`--state-home` sets the policy:

| Value | Policy |
|---|---|
| `any` (default) | On chip first, then HBM. A pool over its cap is relieved by a move into RAM on chip first; only where none relieves it does state go off chip. |
| `onchip` | Never moves state off chip: no virtual memories or pages in HBM. A pool the on-chip RAM cannot relieve stays over, and the policy reports that nothing fits. |
| `hybrid` | Records on chip: every register store in ultra RAM where it can, pages and memories below `--hybrid-row-bits` on chip. Every memory of at least `--hybrid-row-bits` an instance (default 4096) that HBM can hold goes to HBM as a virtual memory, its rows read on demand. |

The policy's budgets and calibrations:

| Option | Meaning |
|---|---|
| `--state-copy-budget FRAC[:SLR]` | A class copy's LUTs at most FRAC of the smallest SLR it may sit in (default 0.75). A copy over the budget moves stores to block or ultra RAM first, then to HBM. |
| `--state-region-budget FRAC` | The whole region's LUTs at most FRAC of the region's. |
| `--state-ram-budget FRAC` | The whole region's block and ultra RAM at most FRAC of the region's. |
| `--state-calibration JSON\|none` | The area model's calibration to synthesized LUTs (default `tools/foldsim/calibrations/state-v80-s26b-20261115.json`). |
| `--hbm-calibration JSON`, `--hbm-mode {busy,alone}` | The HBM bandwidth and round trip measured on the card, in place of the assumed 640 B a host cycle and 64-cycle round trip (`HBM_BYTES_PER_CYCLE`, `HBM_ROUND_TRIP` in `foldsim_storage.py`). |
| `--state-tie F` | Choices within F of the best peak are ties, broken by the least total on-chip use. |

**Projected H with state in HBM.** `tools/foldsim/foldsim_hybrid_h.py`
estimates the hybrid home's H per SLR region from a generation's
`foldsim_sim.json` and a card calibration. Per frame, each region moves a row
read and a row write per active instance of each of its memories. The region's
H is `max(II, hbm cycles) + bubbles`, and the fold's H is the largest
region's. It prints one line per region and a summary line
`hybrid H <H> (II <ii>, worst <region>)`.

The choice of state home is the main lever on speed once a design no longer
fits on chip. HBM state adds bubbles whenever a read's round trip exceeds the
schedule's gap. See [results.md](results.md) and
[limitations.md](limitations.md) for what this costs in practice.

## The region in device memory

All of a kernel's device-memory state lives in one region that the host
runtime allocates and places:

1. The kernel reports the size in `VMEM_BYTES` and `VMEM_BYTES_HI`. In
   `foldsim_afu.sv.in` it is the virtual memories' bytes, then the static
   ports' (`FOLDSIM_VPORT_REGION_BYTES`), then the fixed engines'
   (`FOLDSIM_VENGINE_REGION_BYTES`).
2. The runtime writes `VMEM_ZERO` = 0, then `VMEM_BASE_LO` (a move), clears
   the region, writes `VMEM_ZERO` = 1, then `VMEM_BASE_HI`. The simulator
   issues nothing until `VMEM_BASE_HI` is written.
3. Each controller's part starts at the base plus its own offset
   (`FOLDSIM_VMEM_<k>_BASE`, `FOLDSIM_VPORT<p>_BASE`, `FOLDSIM_VENGINE<k>_BASE`
   in `foldsim_sim.vh`).

The register details are in [shell.md](shell.md#virtual-memory-region-protocol)
and the host sequence in [host_runtime.md](host_runtime.md).

Each region master adds its window to these addresses. The windows are zero
unless the host writes them or the kernel was built with default windows
(`[platform] mem_window_stride`), which put each master's controllers a
stride from the placed region, in an HBM pseudo-channel of their own. The
flow gives a master its window only when its controllers' known-zero bits
cover every row; such a row's first write is whole (the bytes its mask leaves
out zeros), so the kernel never reads what memory held there
([hbm_bandwidth.md](hbm_bandwidth.md#default-windows-one-pseudo-channel-per-master-without-the-host)).

## Tests

| Test | What it checks |
|---|---|
| `test/Simulation/vmem-controller.test` | `foldsim_vmem` alone, against a memory that applies a write at its B, so a read that reached AR too early shows. |
| `test/Simulation/vmem-pool.test`, `vmem-share.test`, `vmem-stripe.test` | Pools, sharing and striping. |
| `test/Simulation/vmem-engine.test` | The fixed engine. |
| `test/Simulation/vport.test`, `vport-ctl.test`, `vport-latency.test`, `vport-small-region.test` | Static ports and the port-as-controller. |
| `test/Simulation/vmem-reset.test` | A pooled controller reset by the drain-then-reset. |
| `test/Simulation/static-vmem*.test`, `static-vport*.test` | Simulators generated with each option, run in Verilator against the unfolded target. |
| `shell/test/foldsim_vport/tb.sv`, `shell/test/foldsim_vmem_engine/tb.sv` | The shell's own unit tests (`check-foldsim-shell`). |
