# Cards: what is shared and what is per card

foldsim builds the same simulator and kernel for every card. Only the last
steps differ: how the kernel is packaged and linked into the card's platform,
and how the host reaches it. This document says which parts are which, and
walks through an image for an XRT card (the AMD Alveo U55C) and for a Zynq
UltraScale+ SoC (the AMD Kria KV260) beside the V80 flow that
[flow_guide.md](flow_guide.md) describes in full.

## Contents

- [Shared and per card](#shared-and-per-card)
- [The V80 (SLASH)](#the-v80-slash)
- [An XRT card (U55C): build and run](#an-xrt-card-u55c-build-and-run)
- [What differs on an XRT card](#what-differs-on-an-xrt-card)
- [A Zynq SoC (KV260)](#a-zynq-soc-kv260)
- [Tests](#tests)

## Shared and per card

| Part | Shared by every card | Per card |
|---|---|---|
| Compiler and driver | `foldsim`, `foldsim-opt`, the manifest ([driver_reference.md](driver_reference.md)) | `[platform] device` (the part the fit and region checks use); `[platform] hbm_direct` (V80 only); `[platform] axi_cache`, `axi_prot` (KV260) |
| Kernel RTL | `shell/rtl`: `foldsim_afu` and every controller ([shell.md](shell.md)) | nothing: the kernel's ports (`ap_clk`, `ap_rst_n`, `s_axi_control`, `m_axi_mem_<i>`) are a Vitis RTL kernel's and a SLASH kernel's at once |
| Kernel header, top, source list | `foldsim_flow.py kernel-vh`, `afu`, `kernel-srcs` | nothing |
| Platform descriptor | `tools/foldsim/flow/platform/gen_platform.py` | `platforms/<card>.toml`: part, memory tags, host tag, kernel clock |
| Packaging | | V80: `flow/v80/package_ip.tcl` (IP-XACT); XRT: `flow/xrt/package_xo.tcl` (a user-managed `.xo`) |
| Link configuration | | V80: `foldsim_flow.py cfg` (SLASH `sp=...:MEM`, `:HBM<k>:DIRECT`); XRT: `gen_platform.py --emit xrt-link` (v++ `sp=...:HBM[k]`) |
| Implementation hooks | | V80: `flow/v80/*.tcl` through the SLASH linker; XRT: `foldsim_flow.py xrt-cfg` (`flow/xrt/*.tcl` through v++) |
| Linker | | V80: the SLASH linker (`slashkit`, not in this repository); XRT: Vitis `v++ -l` |
| Register map | `shell/include/foldsim_regs.h` | nothing |
| Host transport | the run protocol ([host_runtime.md](host_runtime.md)) | V80: SLASH's VRT library (`vrt::Device`, `vrt::Kernel`); XRT: `xrt::device`, `xrt::ip`, `xrt::bo`; KV260: the registers and buffers mapped into the process by a kernel driver |
| Emulator | `shell/emul` (Verilator, in process) | nothing |

The simulator a card runs is exact on every card: the run protocol, the
register map and the target's behaviour do not change. What changes is how
fast its memory traffic reaches HBM ([hbm_bandwidth.md](hbm_bandwidth.md)).

## The V80 (SLASH)

[flow_guide.md](flow_guide.md) is the V80 flow step by step: the manifest,
`kernel-vh`, `afu`, `kernel-srcs`, `package_ip.tcl`, `cfg`, the SLASH linker
and its hooks, and the checks before and after Vivado.
[v80_bringup.md](v80_bringup.md) runs the image on the card. On the V80:

- Every `m_axi_mem_<i>` reaches device memory through the NoC (`sp=...:MEM`,
  or an SLR's own `MEM_<SLR>_<k>`), one 32 GB window at `0x40_0000_0000`.
- Static ports can bind straight to HBM channels (`[platform] hbm_direct`,
  masters `m_axi_hbm_<p>` in `hbm_clk`, `sp=...:HBM<k>:DIRECT`).

## An XRT card (U55C): build and run

The steps below build a U55C image of a design that already folds and runs
in the emulator. They were checked with Vitis 2024.2 and the platform
`xilinx_u55c_gen3x16_xdma_3_202210_1`. `$FS` is the foldsim build's `bin`
directory and `$RTL` its shell RTL (`<build>/share/foldsim/shell/rtl`).

### 1. Generate the simulator and the kernel

These are the V80 flow's steps 2 to 5, unchanged
([flow_guide.md](flow_guide.md#the-steps)):

```sh
foldsim --manifest design.toml --out gen       # foldsim_sim.sv / .vh / .json
python3 $FS/foldsim_flow.py kernel-vh   --manifest design.toml --gen gen -o gen/foldsim_kernel.vh
python3 $FS/foldsim_flow.py afu         --manifest design.toml --gen gen -o gen/foldsim_afu.sv
python3 $FS/foldsim_flow.py kernel-srcs --gen gen --rtl-dir $RTL -o kernel_srcs.f
```

A manifest for an XRT card must not set `[platform] hbm_direct`: direct
static ports are the V80's. `package_xo.tcl` refuses such a kernel. For the
U55C's HBM, also set in `[platform]`
([hbm_bandwidth.md](hbm_bandwidth.md#lanes-one-controller-over-several-channels);
the `hbm_*` lane keys need a foldsim built with `-DFOLDSIM_HBM_LANES=ON`, for
heavy HBM load only):

```toml
mem_read_ids = 1                 # the U55C's ports into HBM are single-thread
# Optional: lanes, each controller of --vmem-controller vport over several pseudo-channels.
hbm_vmem = [1, 2, 3, 4, 5, 6, 7] # how many channels the lanes may take (the link picks which)
hbm_clock = "kernel"
hbm_vmem_windows = true
```

### 2. Package the kernel

```sh
vivado -mode batch -source $FS/flow/xrt/package_xo.tcl -tclargs kernel_srcs.f . xcu55c-fsvh2892-2L-e
```

This writes `foldsim_afu.xo`: a user-managed RTL kernel (no `ap_ctrl_hs`
block; the host drives the shell's registers itself). Every `m_axi_mem_<i>`
is declared with 64 reads and 64 writes in flight, so the platform's side of
each port is sized for HBM's round trip.

### 3. The connectivity

Count the kernel's masters (`MP` is the manifest's `[platform] mem_ports`),
then let `gen_platform.py` bind them:

```sh
python3 $FS/foldsim_flow.py cfg --manifest design.toml --gen gen -o masters.cfg   # one sp= line a master
N=$(grep -c '\.m_axi_mem_' masters.cfg)                                           # the m_axi_mem masters
P=$(sed -n 's/^`define FOLDSIM_MEM_MASTERS \([0-9]*\)/\1/p' gen/foldsim_kernel.vh)  # the memory ports'
HM=$(sed -n 's/^`define FOLDSIM_HBM_MASTERS \([0-9]*\)/\1/p' gen/foldsim_kernel.vh); HM=${HM:-0}  # the lanes
python3 $FS/flow/platform/gen_platform.py --card u55c --emit xrt-link --kernel foldsim_afu \
    --mem-ports $N --port-masters $P --region-masters $((N - P)) --hbm-masters $HM -o link.cfg
```

(`masters.cfg` is the V80's binding, used here only to count the masters.)

A kernel whose target has a host-memory master (`FOLDSIM_HOST_PORT` in
`gen/foldsim_kernel.vh`, see [shell.md](shell.md#the-host-memory-endpoint))
adds `--host`: `m_axi_host` is then bound to the card's host tag (`HOST[0]`,
the XDMA slave bridge) after the device-memory masters.

(Subtract one more from `--region-masters` for a simulator built with a
profile ring: its master is the last.) The result, for one memory-port master
and two virtual-memory region masters:

```
[connectivity]
nk=foldsim_afu:1:foldsim_afu_1
sp=foldsim_afu_1.m_axi_mem_0:HBM[0]
sp=foldsim_afu_1.m_axi_mem_1:HBM[1]
sp=foldsim_afu_1.m_axi_mem_2:HBM[2]
```

The memory ports' masters share the target's memory, so they stay on
`HBM[0]`; a target memory larger than a pseudo-channel's 512 MB is given with
`--target-bytes`, and the memory ports' masters then span `HBM[0:k-1]`, the
`k` banks that hold it, with the region masters' banks after them. Each region master gets a pseudo-channel of its own (wrapping past
`HBM[31]`); the host then puts a copy of the region in each of those banks
(step 6). Lanes (`m_axi_hbm_<p>`) take the pseudo-channels after the region
masters', one each. Without that host support, bind every master to `HBM[0]` instead
(write the `sp=` lines yourself): the kernel then needs nothing from the
host, at the cost of all traffic on one pseudo-channel.

### 4. Placement and implementation options

```sh
python3 $FS/foldsim_flow.py xrt-cfg -o place.cfg
```

`place.cfg` keeps the kernel in the fewest SLRs that hold it, from the HBM's
(`flow/xrt/pre_opt_hook.tcl`), turns on global retiming in the kernel's
synthesis and a post-route `phys_opt_design` with an incremental route after
it. With `--slr-groups`, set `FOLDSIM_FLOORPLAN=gen/foldsim_floorplan.tcl`
for the link.

### 5. Link

```sh
v++ -l -t hw --platform xilinx_u55c_gen3x16_xdma_3_202210_1 --kernel_frequency 200 \
    --config link.cfg --config place.cfg -o foldsim_afu.xclbin foldsim_afu.xo
xclbinutil --info -i foldsim_afu.xclbin    # the kernel clock achieved
```

v++ lowers the kernel clock when the routed design misses timing; the
xclbin then carries the clock it met (`xclbinutil` prints it). The host runs
the kernel at that clock.

### 6. Run

A host follows [host_runtime.md](host_runtime.md)'s run protocol through
XRT. Vortex's Foldsim runtime (`sw/runtime/foldsim`, built with
`PLATFORM=u55c`) is one such host; the steps are:

1. `xrt::device dev(0); auto uuid = dev.load_xclbin("foldsim_afu.xclbin");`
   and `xrt::ip k(dev, uuid, "foldsim_afu:{foldsim_afu_1}");`. Every register
   access is `k.read_register(off)` / `k.write_register(off, v)` with the
   offsets of `shell/include/foldsim_regs.h`.
   Read `RST_STATUS`: if `ISOLATED` (bit 7) is set, the last host parked
   the kernel; run a GO sequence before the first run.
2. The target's memory: an `xrt::bo` in the bank of `m_axi_mem_0`
   (`xrt::bo(dev, bytes, 0, bank)`, the bank from the xclbin's memory
   topology). Write its `address()` to `MEM_BASE_LO` / `_HI`.
3. Virtual memories (`VMEM_BYTES` not zero): one `xrt::bo` of `VMEM_BYTES`
   for the region. With the per-bank link of step 3, also one copy in the bank
   of each region master; read `MWIN_INFO` for which masters those are, and
   write each master's `MWIN(i)` = its copy's `address()` minus the region's
   before the region is placed ([host_runtime.md](host_runtime.md#the-masters-windows)).
   Clear every copy, then place the region as the protocol says.
   Lanes (`hbm_vmem_windows`): each `m_axi_hbm_<p>` gets an `xrt::bo` of at
   least `VMEM_BYTES` in its bank, and its window, `MWIN(i)` with
   *i* = `FOLDSIM_MWIN_PORTS` + `FOLDSIM_MWIN_REGION` + `FOLDSIM_MWIN_AFTER`
   + *p* of `MWIN_INFO`, is that buffer's `address()`. A lane zero-fills its
   own region; its buffer needs no copy.
4. Load inputs, start, wait and read results exactly as on the V80.
5. Before loading another xclbin, and at exit, park the kernel: write
   `RST_CTRL` = `FOLDSIM_RST_PARK` and wait for `COUNT` to move with `DONE`
   ([host_runtime.md](host_runtime.md#timeouts-and-recovery)). A load does
   not drain the kernel's masters; without the park a read in flight through
   it is lost and the kernel waits for it for good.

Run the same image in the emulator first: `shell/emul` takes the same
register sequence, so a host can switch transports without other change.

## What differs on an XRT card

| | V80 | U55C |
|---|---|---|
| Device memory | 32 GB of HBM through the NoC, one window | 16 GB of HBM, 32 pseudo-channels of 512 MB; a master reaches the banks it is linked to |
| Kernel masters | NoC masters (`MEM`, `MEM_<SLR>_<k>`); direct HBM ports for static ports | AXI masters into the HBM switch, one bank each by default |
| Region masters | all reach the one window | one bank each (`xrt-link`) and windows set by the host |
| Kernel clock | set by the host (VRT clock wizard), up to the image's timed rate | the rate v++ met, carried by the xclbin |

## A Zynq SoC (KV260)

The AMD Kria KV260 has no card memory and no linker: the kernel is the
programmable logic's AXI peripheral in a Vivado block design, its masters go
to the processing system's DDR4 through its HP ports, and Linux on the Arm
cores is the host. foldsim's part is the same kernel; the block design, the
device tree overlay and the driver are the platform's (Vortex's
`hw/syn/xilinx/kria/kria_platform.tcl`, which takes the kernel's module, its
control port and its masters as inputs).

| | KV260 |
|---|---|
| Part | `xck26-sfvc784-2LV-c`, one die: no SLRs, no SLLs |
| Region | `foldsim_kv260.json` (`--region kv260`, or any `xck26-*` manifest device): 112,000 LUTs, 56,000 LUTRAM, 144 RAMB36, 64 URAM for the kernel |
| Device memory | the PS DDR4 (4 GB, shared with Linux) through the SMMU; a fold's state lives on chip or in DDR |
| Kernel masters | one HP port each (`HP0`..`HP3`, `HPC1`, `HPC0`: at most six), 128 bits at the port; the SmartConnect in front converts from the kernel's 512 |
| Memory attributes | the PS ports take AxCACHE and AxPROT from the master: set `axi_cache = 3` and `axi_prot = 2` in `[platform]` ([flow_guide.md](flow_guide.md#inputs-the-manifest)) |
| Kernel clock | the block design's clock wizard, fixed at build time (200 MHz first) |
| Host | Linux on the Cortex-A53s, through a kernel driver |

The manifest:

```toml
[platform]
device = "xck26-sfvc784-2LV-c"
axi_cache = 3        # normal, non-cacheable, bufferable
axi_prot = 2         # non-secure: a PS port reads a master without AxPROT as secure, and the SMMU faults it
```

`kernel-vh`, `afu` and `kernel-srcs` are unchanged. The block design then
instantiates `foldsim_afu` as an RTL module (no packaging step; Vivado takes
a module reference's top file only as Verilog-2001, so the platform puts a
pass-through Verilog top over the SystemVerilog `foldsim_afu`), puts
`s_axi_control` on the PS's `M_AXI_HPM0_FPD` and each `m_axi_mem_<i>` on
an HP port of its own. The memory ports' masters address the DDR with the
same `MEM_BASE` arithmetic as on any card; the SMMU turns their addresses
into the host's pages, so the host programs `MEM_BASE` = 0 and maps the
target's memory at IOVA 0.

The host side needs, from the driver:

- the control registers mapped into the process (`mmap`), and
- device memory the process can read and write in place: buffers the driver
  allocates and maps at an IOVA the host chooses, mapped into the process
  write-combined. The PL is not coherent with the CPU caches on the HP
  ports, so the host orders its stores before a register write that starts
  the kernel (`dmb oshst`) and its loads after the kernel reports done
  (`dmb oshld`).

Vortex's `vortex-kria` driver gives both: the registers at offset 0, host
buffers at their handle, and since `VXK_INFO_DEV_MMAP` any mapped device
range at `VXK_MMAP_DEV` + its IOVA. Its Foldsim runtime
(`sw/runtime/foldsim`, `PLATFORM=kv260`) is the host. The fit checks and the
SLR rule run on the region above. The kernel term is measured on the K26
(Vivado 2025.2 out-of-context synthesis of a two-port kernel): 1,850 LUTs of
control and reset, and 25,600 LUTs a memory port, of which about 22,000 are
its DRAM bank model. On a part this size the ports, not the simulator, often
decide the fit: a design that needs only one memory port saves a quarter of
the region. The other model terms are the V80 fit's.

Checked on a KV260 (Ubuntu 24.04, kernel 6.8.0-1015-xilinx): a one-port
image of a one-core GPU at 200 MHz, 65,402 LUTs routed, ran three programs
with the instruction and cycle counts of the same simulator in the emulator,
at 6.00 host cycles a target cycle (30 ns a target cycle).

## Tests

- `test/Driver/flow-xrt-link.test`: the connectivity, wrapping past the last
  pseudo-channel, the refusals.
- `test/Simulation/afu-mwin.test`: the masters' windows on every address.
- `test/Driver/flow-kernel-vh.test`: `axi_cache` / `axi_prot` and the
  kernel's attribute ports (`FOLDSIM_AXI_ATTRS`), and their refusals.
- `test/Driver/slr-rule.test`: the region chosen by the manifest's part
  (U55C, KV260) or by name, and a part no region describes.
- The V80 flow's own tests are listed in
  [flow_guide.md](flow_guide.md#examples-from-the-test-suite).
