#!/usr/bin/env python3
# Copyright © 2019-2023
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Resolve a Xilinx card descriptor and emit what a build flow consumes.

Card facts live in hw/syn/xilinx/platforms/<card>.toml, one file per card. A
flow names the card the way it already does -- the XRT flow by platform XSA
and FPGA family, the AVED flow by device part -- and this script resolves the
descriptor and emits one artifact:

  mk          make fragment for hw/syn/xilinx/{xrt,aved}/Makefile
  cfg         slashkit linker config (AVED flow)
  xrt-link    v++ connectivity config of a foldsim kernel (XRT flow, HBM
              cards): its region masters each on a pseudo-channel of its own
  firesim-mk  make fragment for hw/syn/firesim and sim/firesim
  scala       the card's FireSim platform config class
  card        the resolved card name
  family      the FPGA family of a device part, from any card on it (the DUT
              synthesis flow, which builds for a part rather than a card)
"""

from __future__ import annotations

import argparse
import fnmatch
import os
import sys
from dataclasses import dataclass, field
from typing import List, Optional

# foldsim: the card descriptors beside this script (Vortex: hw/syn/xilinx/platforms).
_ROOT = os.path.dirname(os.path.abspath(__file__))
PLATFORM_DIR = os.path.join(_ROOT, "platforms")

# The configuration generator's TOML reader: these builds run under whatever
# python3 the tool environment provides (FireSim's conda env is 3.10, before
# tomllib), and descriptors stay within the subset it reads.
sys.path.insert(0, _ROOT)
from gen_config import TinyTOML  # noqa: E402

FLOWS = ("xrt", "aved")

# The AFU kernel instance name each linker assigns.
KERNEL_INSTANCE = {"xrt": "vortex_afu_1", "aved": "vortex_afu_0"}


# Width of the PLATFORM_MEMORY_OFFSET literal the AFU adds to device addresses.
OFFSET_BITS = 40


class DescriptorError(Exception):
    pass


def verilog_offset(base: int) -> str:
    # Sized hex, escaped for make and the shell: Vivado truncates an oversized
    # decimal constant to 0 with only a warning.
    return f"{OFFSET_BITS}\\'h{base:X}"


@dataclass
class Card:
    name: str
    path: str
    flow: str
    part: str
    family: str
    match_xsa: List[str]
    match_family: List[str]
    match_device: List[str]
    banks: int
    addr_width: int
    merged: bool
    base: int
    mem_tags: List[str]
    host_tag: str
    host_refuse: List[str]
    host_refuse_why: str
    kernel_mhz: int
    axil_block_bytes: int
    firesim: dict = field(default_factory=dict)

    def specificity(self) -> int:
        # An exact XSA or device pattern beats a family match, which beats a
        # catch-all, so a card-specific descriptor always wins.
        if any(p != "*" for p in self.match_xsa + self.match_device):
            return 2
        if self.match_family:
            return 1
        return 0


def _require(d: dict, key: str, path: str, ctx: str):
    if key not in d:
        raise DescriptorError(f"{path}: missing [{ctx}] {key}")
    return d[key]


def load_card(path: str) -> Card:
    with open(path, "r", encoding="utf-8") as f:
        t = TinyTOML().parse(f.read())
    card = _require(t, "card", path, "card")
    mem = _require(t, "memory", path, "memory")
    host = t.get("host", {})
    clock = t.get("clock", {})
    control = t.get("control", {})
    flow = _require(card, "flow", path, "card")
    if flow not in FLOWS:
        raise DescriptorError(f"{path}: flow must be one of {FLOWS} (got '{flow}')")
    c = Card(
        name=_require(card, "name", path, "card"),
        path=path,
        flow=flow,
        part=card.get("part", ""),
        family=card.get("family", ""),
        match_xsa=list(card.get("match_xsa", [])),
        match_family=list(card.get("match_family", [])),
        match_device=list(card.get("match_device", [])),
        banks=int(_require(mem, "banks", path, "memory")),
        addr_width=int(_require(mem, "addr_width", path, "memory")),
        merged=bool(mem.get("merged", False)),
        base=int(mem.get("base", 0)),
        mem_tags=list(mem.get("tags", [])),
        host_tag=str(host.get("tag", "")),
        host_refuse=list(host.get("refuse", [])),
        host_refuse_why=str(host.get("refuse_why", "")),
        kernel_mhz=int(clock.get("kernel_mhz", 300)),
        axil_block_bytes=int(control.get("axil_block_bytes", 0)),
        firesim=dict(t.get("firesim", {})),
    )
    if not 0 <= c.base < (1 << OFFSET_BITS):
        raise DescriptorError(f"{path}: [memory] base 0x{c.base:x} does not fit {OFFSET_BITS} bits")
    if len(c.mem_tags) > (1 if c.merged else c.banks):
        raise DescriptorError(f"{path}: {len(c.mem_tags)} memory tags for "
                              f"{1 if c.merged else c.banks} memory port(s)")
    if c.host_tag and c.host_tag in c.host_refuse:
        raise DescriptorError(f"{path}: host tag '{c.host_tag}' is in its own refuse list")
    return c


def load_all(platform_dir: str) -> List[Card]:
    cards = []
    for fn in sorted(os.listdir(platform_dir)):
        if fn.endswith(".toml"):
            cards.append(load_card(os.path.join(platform_dir, fn)))
    names = [c.name for c in cards]
    dups = {n for n in names if names.count(n) > 1}
    if dups:
        raise DescriptorError(f"duplicate card names: {sorted(dups)}")
    return cards


def resolve(cards: List[Card], flow: str, xsa: str, family: str, device: str, name: str) -> Card:
    pool = [c for c in cards if not flow or c.flow == flow]
    if name:
        hits = [c for c in pool if c.name == name]
        if not hits:
            raise DescriptorError(f"no {flow or 'Xilinx'} card named '{name}'; known: {sorted(c.name for c in pool)}")
        return hits[0]

    def matches(c: Card) -> bool:
        if xsa and any(fnmatch.fnmatchcase(xsa, p) for p in c.match_xsa):
            return True
        if device and any(fnmatch.fnmatchcase(device, p) for p in c.match_device):
            return True
        if family and family in c.match_family:
            return True
        return False

    hits = [c for c in pool if matches(c)]
    if not hits:
        what = xsa or device or family or "<nothing>"
        raise DescriptorError(f"no {flow} card descriptor matches '{what}'; known: "
                              f"{sorted(c.name for c in pool)} (add one under {PLATFORM_DIR})")
    best = max(c.specificity() for c in hits)
    top = [c for c in hits if c.specificity() == best]
    if len(top) > 1:
        raise DescriptorError(f"ambiguous card for '{xsa or device or family}': "
                              f"{sorted(c.name for c in top)}")
    return top[0]


def family_of(cards: List[Card], device: str) -> str:
    families = {c.family for c in cards
                if c.family and (device == c.part or
                                 any(fnmatch.fnmatchcase(device, p) for p in c.match_device))}
    if len(families) != 1:
        raise DescriptorError(f"no single family for device '{device}': "
                              f"{sorted(families) or 'no card has this part'}")
    return families.pop()


def emit_mk(c: Card) -> str:
    # override: a command-line CONFIGS=... must not drop the card settings.
    ov = "override "
    inst = KERNEL_INSTANCE[c.flow]
    lines = [f"# Generated by gen_platform.py from {os.path.relpath(c.path, PLATFORM_DIR)}. Do not edit.",
             f"PLATFORM_CARD := {c.name}"]
    if c.part:
        lines.append(f"PLATFORM_PART := {c.part}")
    lines.append(f"PLATFORM_AXIL_BLOCK_BYTES := {c.axil_block_bytes}")
    lines.append(f"PLATFORM_HOST_REFUSE := {' '.join(c.host_refuse)}")
    lines.append(f"PLATFORM_HOST_REFUSE_WHY := {c.host_refuse_why}")

    lines.append(f"{ov}CONFIGS += -DVX_CFG_PLATFORM_MEMORY_NUM_BANKS={c.banks} "
                 f"-DVX_CFG_PLATFORM_MEMORY_ADDR_WIDTH={c.addr_width}")
    if c.merged:
        lines.append(f"{ov}CONFIGS += -DPLATFORM_MERGED_MEMORY_INTERFACE")
    if c.base:
        lines.append(f"{ov}CONFIGS += -DPLATFORM_MEMORY_OFFSET={verilog_offset(c.base)}")

    if c.flow == "xrt":
        if c.host_tag:
            lines.append(f"HOST_TAG = {c.host_tag}")
            lines.append(f"VPP_FLAGS += --connectivity.sp {inst}.m_axi_host:$(HOST_TAG)")
        for i, tag in enumerate(c.mem_tags):
            lines.append(f"VPP_FLAGS += --connectivity.sp {inst}.m_axi_mem_{i}:{tag}")
    else:
        if len(c.mem_tags) != 1:
            raise DescriptorError(f"{c.path}: the aved flow binds exactly one memory port")
        lines.append(f"MEM_TAG = {c.mem_tags[0]}")
        lines.append(f"HOST_TAG = {c.host_tag}")
        if c.part:
            lines.append(f"DEVICE ?= {c.part}")
    lines.append(f"KERNEL_FREQ ?= {c.kernel_mhz}")
    return "\n".join(lines) + "\n"


def emit_cfg(c: Card, mem_tag: str, host_tag: str, kernel_mhz: int,
             kernel: str = "vortex_afu", mem_ports: int = 1, hbm_direct=(), hbm_kclk=False) -> str:
    """The linker config of `kernel`; one with no host-memory port has no host tag.
    A kernel with several device-memory masters (m_axi_mem_0..mem_ports-1) binds
    each to the memory tag: the linker gives each its own way into it.
    `hbm_direct` lists HBM channels: the kernel's static ports m_axi_hbm_<i>
    (256 bits, their AXI side in the kernel's hbm_clk) wired straight to
    HBM_AXI_<hbm_direct[i]>, one master a channel, and hbm_clk driven by the
    static region clock (the direct HBM ports' 400 MHz). With `hbm_kclk` they are
    512-bit masters in the kernel's clock instead, each bound to its HBM<k> as
    any kernel master, no hbm_clk, and `[user_region] hbm_port_root=cdc`: the
    SLASH linker crosses each single-master HBM port's clock with a clock
    converter (async FIFOs) rather than a root SmartConnect, a shorter round
    trip that closes timing at the port's clock without register slices (a
    linker without the option ignores the key)."""
    if c.flow != "aved":
        raise DescriptorError(f"card '{c.name}' is an {c.flow} card; cfg is for the aved flow")
    if host_tag:
        check_host_tag(c, host_tag)
    inst = KERNEL_INSTANCE["aved"] if kernel == "vortex_afu" else f"{kernel}_0"
    hbm_direct = list(hbm_direct)
    if len(set(hbm_direct)) != len(hbm_direct) or any(not 0 <= h < 64 for h in hbm_direct):
        raise DescriptorError(f"hbm_direct {hbm_direct}: distinct HBM channels 0-63 (one master a channel)")
    return "\n".join([
        f"# Generated by gen_platform.py from {os.path.relpath(c.path, PLATFORM_DIR)}. Do not edit.",
        "[connectivity]",
        "# Bind to the compute-only static shell. The service shell adds the DCMAC",
        "# ethernet stack the AFU has no use for.",
        "shell=compute",
        f"nk={kernel}:1:{inst}",
    ] + [f"sp={inst}.m_axi_mem_{i}:{mem_tag}" for i in range(mem_ports)
    ] + ([f"sp={inst}.m_axi_host:{host_tag}"] if host_tag else []
    ) + [f"sp={inst}.m_axi_hbm_{i}:HBM{h}" + ("" if hbm_kclk else ":DIRECT") for i, h in enumerate(hbm_direct)
    ] + ([f"clk={inst}.hbm_clk:STATIC"] if hbm_direct and not hbm_kclk else []) + [
        "",
        "# Kernel clock, in Hz rather than via the linker's --clock-hz flag, whose",
        "# name and help text disagree on the unit.",
        "[clock]",
        f"krnl={inst}",
        f"freqhz={kernel_mhz * 1000000}",
        "",
    ] + ([
        "# The kernel-clock masters cross to their HBM ports through a clock",
        "# converter (async FIFOs) rather than a root SmartConnect: a shorter round trip.",
        "[user_region]",
        "hbm_port_root=cdc",
        "",
    ] if hbm_direct and hbm_kclk else []))


def _bank_range(c: Card):
    """A merged memory tag `NAME[lo:hi]` -> (NAME, lo, hi)."""
    if len(c.mem_tags) != 1 or not c.merged:
        raise DescriptorError(f"{c.path}: xrt-link needs one merged memory tag NAME[lo:hi]")
    t = c.mem_tags[0]
    name, _, rng = t.partition("[")
    lo, _, hi = rng.rstrip("]").partition(":")
    if not name or not lo.isdigit() or not hi.isdigit() or int(hi) < int(lo):
        raise DescriptorError(f"{c.path}: memory tag '{t}' is not NAME[lo:hi]")
    return name, int(lo), int(hi)


def emit_xrt_link(c: Card, kernel: str, masters: int, port_masters: int, region_masters: int,
                  hbm_masters: int = 0, target_bytes: int = 0, host_tag: str = "") -> str:
    """The v++ connectivity of a foldsim kernel (`kernel`, instance <kernel>_1)
    with `masters` device-memory masters m_axi_mem_<i>: the memory ports'
    `port_masters` first, the virtual memories' region's `region_masters`
    next, the rest after them (the profile ring's). Each master of an XRT HBM
    card reaches the pseudo-channels its tag names, at their own addresses, so
    the kernel's masters split its traffic only where they are bound apart:
    the memory ports' masters and the ones after the region's share the first
    bank (the target's memory, one buffer the runtime fills), and region
    master j gets bank first + 1 + j (wrapping past the last): its own
    pseudo-channel, its own bandwidth and queue. The runtime finds each
    master's bank in the xclbin, puts a copy of the region there and gives the
    master the window (FOLDSIM_REG_MWIN) that moves its addresses into it.
    The `hbm_masters` direct masters m_axi_hbm_<p> in the kernel's clock (the
    virtual memories' lanes, [platform] hbm_clock "kernel") get the banks
    after the region masters', one each, never shared (refused past the
    last): a lane is there for a channel of its own. The runtime gives each
    a buffer in its bank and the window that moves the lane's region there.
    `target_bytes` is the target's memory (4 GiB for a 32-bit target): the
    shared masters are bound to as many consecutive banks as hold it, one
    contiguous range on a merged card (HBM[0:7] for 4 GiB of 512 MB
    pseudo-channels), and the region masters and lanes take the banks after
    them. 0: one bank, as many targets' memories fit in. `host_tag`, when
    given, binds the kernel's host-memory master m_axi_host (the target's own
    host master, behind the shell's host-memory endpoint) to it: the card's
    host bridge (an XDMA card's HOST[0]), refused where the card refuses it."""
    if c.flow != "xrt":
        raise DescriptorError(f"card '{c.name}' is an {c.flow} card; xrt-link is for the xrt flow")
    if not (0 <= port_masters and 0 <= region_masters and port_masters + region_masters <= masters):
        raise DescriptorError(f"{masters} masters: {port_masters} memory ports' and {region_masters} region masters")
    name, lo, hi = _bank_range(c)
    n = hi - lo + 1
    # The target's memory: the banks that hold it, from the first (a bank is the card's memory over its banks).
    bank_bytes = (1 << c.addr_width) // c.banks
    if target_bytes < 0:
        raise DescriptorError(f"--target-bytes {target_bytes}: must not be negative")
    k = max(1, -(-target_bytes // bank_bytes))
    if k > n:
        raise DescriptorError(f"the target's {target_bytes} bytes need {k} banks of {bank_bytes}: "
                              f"{name}[{lo}..{hi}] has {n}")
    if hbm_masters < 0 or (hbm_masters and k + region_masters + hbm_masters > n):
        raise DescriptorError(f"{hbm_masters} direct HBM masters after {region_masters} region masters: "
                              f"{name}[{lo}..{hi}] has {n} banks, {k} for the shared masters")
    shared = f"{name}[{lo}]" if k == 1 else f"{name}[{lo}:{lo + k - 1}]"
    inst = f"{kernel}_1"
    lines = [f"# Generated by gen_platform.py from {os.path.relpath(c.path, PLATFORM_DIR)}. Do not edit.",
             f"# {masters} masters: {port_masters} memory ports' and {masters - port_masters - region_masters} "
             f"more on {shared}, {region_masters} region masters a pseudo-channel each.",
             "[connectivity]", f"nk={kernel}:1:{inst}"]
    for i in range(masters):
        j = i - port_masters
        bank = f"{name}[{lo + k + j % (n - k)}]" if 0 <= j < region_masters and n > k else shared
        lines.append(f"sp={inst}.m_axi_mem_{i}:{bank}")
    if hbm_masters:
        lines.insert(2, f"# {hbm_masters} direct HBM masters (lanes) a pseudo-channel each, after the region masters'.")
    for p in range(hbm_masters):
        lines.append(f"sp={inst}.m_axi_hbm_{p}:{name}[{lo + k + region_masters + p}]")
    if host_tag:
        check_host_tag(c, host_tag)
        lines.append(f"sp={inst}.m_axi_host:{host_tag}")
    return "\n".join(lines) + "\n"


# FireSim platform -> the midasexamples config every card on it builds on.
FIRESIM_BASE_CONFIG = {"vitis": "DefaultVitisConfig", "aved": "DefaultAvedConfig"}


def firesim_config_class(c: Card) -> str:
    return f"{c.name.upper()}PlatformConfig"


def _firesim(c: Card) -> dict:
    fs = c.firesim
    if not fs:
        raise DescriptorError(f"{c.path}: no [firesim] section; card '{c.name}' has no FireSim platform")
    platform = _require(fs, "platform", c.path, "firesim")
    if platform not in FIRESIM_BASE_CONFIG:
        raise DescriptorError(f"{c.path}: [firesim] platform must be one of {sorted(FIRESIM_BASE_CONFIG)}")
    _require(fs, "host_mem_sp", c.path, "firesim")
    return fs


def emit_firesim_mk(c: Card) -> str:
    fs = _firesim(c)
    lines = [f"# Generated by gen_platform.py from {os.path.relpath(c.path, PLATFORM_DIR)}. Do not edit.",
             f"FIRESIM_CARD := {c.name}",
             f"FIRESIM_PLATFORM := {fs['platform']}",
             f"PLATFORM_CONFIG := {firesim_config_class(c)}",
             f"FPGA_PART := {c.part}",
             f"HOST_MEM_SP := {fs['host_mem_sp']}"]
    if "device" in fs:
        lines.append(f"DEVICE := {fs['device']}")
    return "\n".join(lines) + "\n"


def emit_scala(c: Card) -> str:
    fs = _firesim(c)
    return "\n".join([
        f"// Generated by gen_platform.py from {os.path.relpath(c.path, PLATFORM_DIR)}. Do not edit.",
        "package firesim.midasexamples",
        "",
        "import org.chipsalliance.cde.config.Config",
        "",
        f"class {firesim_config_class(c)} extends Config(",
        f"  new midas.WithHostMemBase(BigInt(\"{c.base:x}\", 16)) ++ new {FIRESIM_BASE_CONFIG[fs['platform']]})",
        "",
    ])


def check_host_tag(c: Card, host_tag: str) -> None:
    if host_tag in c.host_refuse:
        raise DescriptorError(f"host tag '{host_tag}' is refused on card '{c.name}': {c.host_refuse_why}")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flow", default="", choices=("",) + FLOWS,
                    help="restrict matching to one flow; required unless --card is given")
    ap.add_argument("--xsa", default="", help="XRT platform name (xrt flow)")
    ap.add_argument("--family", default="", help="FPGA family reported by platforminfo (xrt flow)")
    ap.add_argument("--device", default="", help="device part (aved flow)")
    ap.add_argument("--card", default="", help="select a card by name instead of matching")
    ap.add_argument("--emit", required=True, choices=("mk", "cfg", "xrt-link", "firesim-mk", "scala", "card", "family"))
    ap.add_argument("--mem-tag", default="")
    ap.add_argument("--host-tag", default="")
    ap.add_argument("--kernel-mhz", type=int, default=0)
    ap.add_argument("--kernel", default="vortex_afu", help="kernel the cfg links (aved flow)")
    ap.add_argument("--no-host", action="store_true", help="the kernel has no host-memory port")
    ap.add_argument("--mem-ports", type=int, default=1,
                    help="device-memory masters of the kernel the cfg links (aved flow)")
    ap.add_argument("--hbm-direct", default="",
                    help="comma-separated HBM channels of the kernel's direct static ports m_axi_hbm_<i> (aved flow)")
    ap.add_argument("--port-masters", type=int, default=1,
                    help="xrt-link: the memory ports' masters (m_axi_mem_0 on)")
    ap.add_argument("--region-masters", type=int, default=0,
                    help="xrt-link: the virtual memories' region masters, after the memory ports'")
    ap.add_argument("--hbm-masters", type=int, default=0,
                    help="xrt-link: the kernel's direct HBM masters m_axi_hbm_<p> in its clock (the virtual memories' "
                         "lanes), a bank each after the region masters'")
    ap.add_argument("--host", action="store_true",
                    help="xrt-link: the kernel has a host-memory master m_axi_host, bound to the card's host tag "
                         "(or --host-tag)")
    ap.add_argument("--target-bytes", type=int, default=0,
                    help="xrt-link: the target's memory in bytes; the shared masters span the banks that hold it "
                         "(default: one bank)")
    ap.add_argument("--hbm-kclk", action="store_true",
                    help="the direct masters are in the kernel's clock (no hbm_clk): each bound to its HBM<k> as any "
                         "kernel master, the linker's interconnect crossing to the port's clock and width; cfg also asks the "
                         "SLASH linker for its clock-converter root on each such port ([user_region] hbm_port_root=cdc)")
    ap.add_argument("--platform-dir", default=PLATFORM_DIR)
    ap.add_argument("-o", "--output", default="-")
    a = ap.parse_args(argv)

    if a.emit == "family" and not a.device:
        ap.error("--emit=family takes --device")
    if not a.flow and not a.card and a.emit != "family":
        ap.error("--flow is required unless --card names the card")
    try:
        cards = load_all(a.platform_dir)
        if a.emit == "family":
            out = family_of(cards, a.device) + "\n"
        else:
            c = resolve(cards, a.flow, a.xsa, a.family.strip(), a.device, a.card)
            if a.emit == "mk":
                out = emit_mk(c)
            elif a.emit == "cfg":
                out = emit_cfg(c, a.mem_tag or c.mem_tags[0],
                               "" if a.no_host else (a.host_tag or c.host_tag),
                               a.kernel_mhz or c.kernel_mhz, a.kernel, a.mem_ports,
                               [int(h) for h in a.hbm_direct.split(",") if h.strip()], a.hbm_kclk)
            elif a.emit == "xrt-link":
                if a.host and not (a.host_tag or c.host_tag):
                    raise DescriptorError(f"card '{c.name}' names no host tag for --host")
                out = emit_xrt_link(c, a.kernel, a.mem_ports, a.port_masters, a.region_masters, a.hbm_masters,
                                    a.target_bytes, (a.host_tag or c.host_tag) if a.host else "")
            elif a.emit == "firesim-mk":
                out = emit_firesim_mk(c)
            elif a.emit == "scala":
                out = emit_scala(c)
            else:
                out = c.name + "\n"
    except DescriptorError as e:
        print(f"gen_platform: error: {e}", file=sys.stderr)
        return 1

    if a.output == "-":
        sys.stdout.write(out)
    else:
        # Rewrite only on change so dependents are not needlessly invalidated.
        old = None
        if os.path.exists(a.output):
            with open(a.output) as f:
                old = f.read()
        if old != out:
            os.makedirs(os.path.dirname(os.path.abspath(a.output)), exist_ok=True)
            with open(a.output, "w") as f:
                f.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
