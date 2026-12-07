# Cards: what is shared and what is per card

foldsim builds the same simulator and kernel for every card. Only the last
steps differ: how the kernel is packaged and linked into the card's platform,
and how the host reaches it. This document says which parts are which, and
walks through an image for an XRT card (the AMD Alveo U55C) beside the V80
flow that [flow_guide.md](flow_guide.md) describes in full.

## Contents

- [Shared and per card](#shared-and-per-card)
- [The V80 (SLASH)](#the-v80-slash)
- [An XRT card (U55C): build and run](#an-xrt-card-u55c-build-and-run)
- [What differs on an XRT card](#what-differs-on-an-xrt-card)
- [Tests](#tests)

## Shared and per card

| Part | Shared by every card | Per card |
|---|---|---|
| Compiler and driver | `foldsim`, `foldsim-opt`, the manifest ([driver_reference.md](driver_reference.md)) | `[platform] device` (the part the fit and region checks use); `[platform] hbm_direct` (V80 only) |
| Kernel RTL | `shell/rtl`: `foldsim_afu` and every controller ([shell.md](shell.md)) | nothing: the kernel's ports (`ap_clk`, `ap_rst_n`, `s_axi_control`, `m_axi_mem_<i>`) are a Vitis RTL kernel's and a SLASH kernel's at once |
| Kernel header, top, source list | `foldsim_flow.py kernel-vh`, `afu`, `kernel-srcs` | nothing |
| Platform descriptor | `tools/foldsim/flow/platform/gen_platform.py` | `platforms/<card>.toml`: part, memory tags, host tag, kernel clock |
| Packaging | | V80: `flow/v80/package_ip.tcl` (IP-XACT); XRT: `flow/xrt/package_xo.tcl` (a user-managed `.xo`) |
| Link configuration | | V80: `foldsim_flow.py cfg` (SLASH `sp=...:MEM`, `:HBM<k>:DIRECT`); XRT: `gen_platform.py --emit xrt-link` (v++ `sp=...:HBM[k]`) |
| Implementation hooks | | V80: `flow/v80/*.tcl` through the SLASH linker; XRT: `foldsim_flow.py xrt-cfg` (`flow/xrt/*.tcl` through v++) |
| Linker | | V80: the SLASH linker (`slashkit`, not in this repository); XRT: Vitis `v++ -l` |
| Register map | `shell/include/foldsim_regs.h` | nothing |
| Host transport | the run protocol ([host_runtime.md](host_runtime.md)) | V80: SLASH's VRT library (`vrt::Device`, `vrt::Kernel`); XRT: `xrt::device`, `xrt::ip`, `xrt::bo` |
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
`HBM[0]`. Each region master gets a pseudo-channel of its own (wrapping past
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

This repository has no XRT host program; a host follows
[host_runtime.md](host_runtime.md)'s run protocol through XRT:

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

## Tests

- `test/Driver/flow-xrt-link.test`: the connectivity, wrapping past the last
  pseudo-channel, the refusals.
- `test/Simulation/afu-mwin.test`: the masters' windows on every address.
- The V80 flow's own tests are listed in
  [flow_guide.md](flow_guide.md#examples-from-the-test-suite).
