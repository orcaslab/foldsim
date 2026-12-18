#!/usr/bin/env python3
"""The design-independent steps of a foldsim image flow, from a target manifest.

  lift         flow/lift_boundaries.py on the design's sources with the
               manifest's [lift] units: the units given plain-port boundaries
               (a module with interface ports becomes a class). Writes
               <out>/srcs.f, the driver's source list.
  kernel-vh    the kernel shell's header for a generated simulator: its memory
               ports, their channel shift and AXI id width, their device-memory
               masters (one per port, or one where the simulator folds its
               ports), the masters' repeat macros (8 a line: Verilator takes at
               most 40000 tokens on a line), the AXI speculation depth, then the
               virtual memories' masters (flow/v80/vmem_ports.py); with
               [platform] mem_window_stride, the region masters' windows
               when the kernel is configured (FOLDSIM_MEM_WINDOW_FIRST,
               _STRIDE: a master a stride apart, those whose controllers
               answer every never-written row on chip). A simulator
               with static ports (FOLDSIM_VPORTS in foldsim_sim.vh) binds them
               straight to HBM channels, one a port ([platform] hbm_direct, a
               channel list): their channels, aperture addresses and repeat
               macro; without hbm_direct they go on the virtual memories'
               masters as controllers after the memories' (vmem_ports.py),
               each its region after theirs in the kernel's vmem space. The
               simulator's fixed engines (FOLDSIM_VENGINES: --vmem-sir-engine,
               --vmem-link-engine) are controllers after those on the same
               masters (FOLDSIM_VENGINE_REPEAT<q>), each on a master of its SLR
               group, its region after the ports' (always the MEM binding).
  afu          the kernel's top (rtl/kernel/foldsim_afu.sv.in) with the
               manifest's control binding: [platform.control] names the target
               ports the control endpoint (foldsim_ctrl) drives (reset, start,
               csr_req.valid/rw/addr/data) and reads (csr_rsp.valid/data, busy);
               "!name" binds an active-low port; a role left out is tied off
               (a sink for what the endpoint drives, a constant 0 token for what
               it reads). Without [platform.control] (or without a manifest)
               each role binds the target port of the endpoint's own name
               (reset, start, busy, dcr_req_*, dcr_rsp_*) where the target has
               one (a Vitis kernel's active-low ap_rst_n is its reset), the
               CSR widths those ports' widths.
               The target's own AXI4-Lite control port ([platform.control]
               axil, its prefix; by name: s_axi_ctrl) is driven by the
               shell's target-control endpoint (foldsim_tctl.sv) from the
               upper half of the kernel's control port; its AXI4 master into
               host memory ([platform] host, its prefix; by name: m_axi_host)
               is answered by the host-memory endpoint (foldsim_hmem.sv) from
               the kernel's master m_axi_host. The target outputs in
               [platform] sink (by name: interrupt) are taken and dropped.
  kernel-srcs  the kernel's source list: the shell (rtl/kernel, or --rtl-dir),
               the simulator, the generated top (with fixed engines,
               foldsim_vmem_engine); for folded memory ports the
               folded endpoint and the threaded one (--threaded: a
               flow/v80/portfold_gen.sh snapshot); for a simulator built
               with --profile, the profile stream's registers
               (foldsim_prof.sv) and the control port's split
               (foldsim_axil_split.sv).
  cfg          the V80 linker config (flow/platform/gen_platform.py): one
               device-memory master per kernel master, the kernel clock; the
               direct static ports m_axi_hbm_<p> on their HBM channels with
               hbm_clk on the static region clock (--hbm-direct).
  ooc-xdc      the kernel clock's constraint for out-of-context synthesis.
  xrt-cfg      the v++ link options (a --config file's [vivado] section) that
               give an XRT (Alveo) image the V80 flow's placement and
               implementation: flow/xrt/pre_opt_hook.tcl before opt_design
               (the kernel kept in the fewest SLRs that hold it from the
               device memory's, or --slr-groups' floorplan in the SLRs'
               dynamic pblocks: set FOLDSIM_FLOORPLAN for the link), global
               retiming in the kernel's synthesis (--cu, --bd name its run),
               post-route phys_opt_design
               AggressiveExplore and an incremental route after it.

The design's own steps (generating its sources: Vortex's gen_sources.sh with its
CONFIGS; its target wrapper, the AXI adapter binding) stay the design's.

usage: foldsim_flow.py lift --manifest <m> --srcs <srcs.f> --out <dir> [--python <pyslang python>]
       foldsim_flow.py kernel-vh --manifest <m> --gen <gen dir> [--cache-rows N] [--vmem-masters N]
       foldsim_flow.py afu --manifest <m> --gen <gen dir> [-o <foldsim_afu.sv>]
       foldsim_flow.py kernel-srcs --gen <gen dir> [--rtl-dir D] [--threaded D] [--afu F] [-o <kernel_srcs.f>]
       foldsim_flow.py cfg --manifest <m> --gen <gen dir> [--freq MHz] [--vmem-masters N] [-o <config.cfg>]
       foldsim_flow.py ooc-xdc --manifest <m> [--freq MHz]
       foldsim_flow.py xrt-cfg [--cu foldsim_afu_1] [--bd ulp] [-o <place.cfg>]
Manifest values may be overridden: --set platform.mem_ports=4 (JSON value).
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import foldsim_manifest as fm  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
FLOW = os.path.join(HERE, 'flow')
# The kernel shell's RTL: beside the tools in a build (bin/../rtl/kernel is not
# installed), else the source tree's rtl/kernel.
RTL_DIRS = [os.path.join(HERE, 'rtl', 'kernel'), os.path.normpath(os.path.join(HERE, '..', '..', 'rtl', 'kernel'))]
BANNER = '// Generated by foldsim_flow.py kernel-vh. Do not edit.'
DEVICE = 'xcv80-lsva4737-2MHP-e-S'

# The control endpoint's roles: (manifest key, foldsim_ctrl port, width, whether
# the endpoint drives it), in the order of foldsim_ctrl's ports.
ROLES = [('reset', 'reset', '1', True),
         ('csr_req.valid', 'dcr_req_valid', '1', True),
         ('csr_req.rw', 'dcr_req_rw', '1', True),
         ('csr_req.addr', 'dcr_req_addr', 'DCR_ADDR_W', True),
         ('csr_req.data', 'dcr_req_data', 'DCR_DATA_W', True),
         ('start', 'start', '1', True),
         ('csr_rsp.valid', 'dcr_rsp_valid', '1', False),
         ('csr_rsp.data', 'dcr_rsp_data', 'DCR_DATA_W', False),
         ('busy', 'busy', '1', False)]


def rtl_dir(a):
    d = a.rtl_dir or next((d for d in RTL_DIRS if os.path.isdir(d)), '')
    if not d:
        sys.exit('foldsim_flow: no rtl/kernel (--rtl-dir)')
    return os.path.abspath(d)


# FOLDSIM_HBM_LANES (cmake -DFOLDSIM_HBM_LANES=ON, foldsim_build.json beside this script): the direct-HBM lane flow
# for designs with heavy HBM load. Its [platform] keys: the static ports and virtual memories on direct HBM masters,
# their lanes, the masters' clock and width, the lanes' windows. Without it they are refused by name, so the outputs
# are the NoC path's (windows, beats and pools stay on: they are faster at every load).
HBM_LANES_KEYS = ('hbm_direct', 'hbm_vmem', 'hbm_vmem_lanes', 'hbm_mhz', 'hbm_clock', 'hbm_kernel_width',
                  'hbm_vmem_windows')


def hbm_lanes_built():
    try:
        return json.load(open(os.path.join(HERE, 'foldsim_build.json'))).get('FOLDSIM_HBM_LANES') is True
    except (OSError, ValueError):
        return False


class Manifest:
    def __init__(self, a):
        self.a = a
        self.sets = {}
        for s in getattr(a, 'set', []) or []:
            k, _, v = s.partition('=')
            try:
                v = json.loads(v)
            except ValueError:
                pass
            self.sets[k] = v

    def get(self, key, default=None):
        if key in self.sets:
            v = self.sets[key]
        elif not self.a.manifest:
            return default
        else:
            v = fm.get(self.a.manifest, key, self.a.var)
        if v is None:
            return default
        sec, _, k = key.partition('.')
        if sec == 'platform' and k in HBM_LANES_KEYS and not hbm_lanes_built():
            sys.exit(f'foldsim_flow: [platform] {k}: the direct-HBM lane flow, which this foldsim is built without '
                     '(set -DFOLDSIM_HBM_LANES=ON)')
        return v


def sim_vh(a):
    return os.path.join(a.gen, 'foldsim_sim.vh')


def vmem_ports(a, ports, *extra):
    cmd = [sys.executable, os.path.join(FLOW, 'v80', 'vmem_ports.py'), '--sim-vh', sim_vh(a), '--mem-ports', str(ports)]
    if getattr(a, 'direct_vports', False):
        cmd.append('--direct-vports')
    if getattr(a, 'direct_groups', None):
        cmd.append('--direct-groups=' + ','.join(str(g) for g in a.direct_groups))
    if a.cache_rows:
        cmd += ['--cache-rows', str(a.cache_rows)]
    if a.vmem_masters:
        cmd += ['--vmem-masters', str(a.vmem_masters)]
    return subprocess.run(cmd + list(extra), check=True, text=True, capture_output=True).stdout


def sim_defines(a):
    """foldsim_sim.vh's `define NAME VALUE lines (the last value of a name)."""
    out = {}
    for ln in open(sim_vh(a)):
        mm = re.match(r'\s*`define\s+(\w+)\s*(.*?)\s*(//.*)?$', ln)
        if mm:
            out[mm.group(1)] = mm.group(2)
    return out


# HBM_AXI_<k>'s aperture: a pseudo-channel pair's GiB at 0x40_0000_0000 + (k / 2) GiB
# (the shell's slash_base); the pair's two ports take a half (512 MiB) each.
HBM_BASE = 0x40_0000_0000
VPORT_PARAMS = ('DW', 'MW', 'TW', 'OW', 'LMAX', 'COPY', 'NEED_IN', 'HZ', 'BYTES', 'ZERO', 'FS', 'KS')


def vports(a, m):
    """The simulator's static ports bound to direct HBM channels: [(port, channel, params)], or [] without
    them. The simulator declares them (FOLDSIM_VPORTS P, FOLDSIM_VPORT<p>_<param>); [platform] hbm_direct
    binds each to a channel. Without hbm_direct they are on the virtual memories' masters (the MEM
    binding: vmem_ports.py counts them, the kernel's top puts each on its master's sharing): []."""
    d = sim_defines(a)
    chans = m.get('platform.hbm_direct')
    if 'FOLDSIM_VPORTS' not in d:
        if chans:
            sys.exit('foldsim_flow: [platform] hbm_direct, and the simulator has no static ports (FOLDSIM_VPORTS)')
        return []
    if chans is None:
        return []
    n = int(d['FOLDSIM_VPORTS'], 0)
    if not isinstance(chans, list) or len(chans) != n:
        sys.exit(f'foldsim_flow: the simulator has {n} static ports: [platform] hbm_direct lists an HBM channel '
                 f'for each (got {chans!r})')
    if len(set(chans)) != n or any(not isinstance(c, int) or not 0 <= c < 64 for c in chans):
        sys.exit(f'foldsim_flow: [platform] hbm_direct {chans}: distinct HBM channels 0-63')
    if n > 64:
        sys.exit(f'foldsim_flow: {n} static ports: at most 64 (one an HBM port)')
    out = []
    for p, k in enumerate(chans):
        pp = {}
        for q in VPORT_PARAMS:
            v = d.get(f'FOLDSIM_VPORT{p}_{q}')
            if v is None:
                sys.exit(f'foldsim_flow: foldsim_sim.vh has no FOLDSIM_VPORT{p}_{q}')
            pp[q] = int(v.replace("'d", '').replace("64'", ''), 0)
        if pp['OW'] + 6 > 29 or pp['BYTES'] > (1 << 29):
            sys.exit(f'foldsim_flow: static port {p}: its region ({pp["BYTES"]} bytes, OW {pp["OW"]}) passes the '
                     '512 MiB of its half of the channel pair')
        out.append((p, k, pp))
    return out


def vmem_lanes(a, m, static):
    """The virtual memories' controllers on direct HBM ports ([platform] hbm_vmem, a channel list: those free for
    them; `static` the direct static ports' channels): [(group, [channel of each lane])], [] without hbm_vmem.

    A controller on lanes stripes its rows' 512-bit beats over N direct masters (foldsim_vport_ctl LANES), N beats
    a host cycle where each lane moves one: a lane's 256 bits at the HBM ports' clock ([platform] hbm_mhz, default
    250: the asl12 static region clock) against the kernel's, at most a beat a host cycle (its answers cross as
    512-bit beats); with hbm_clock "kernel", 256 bits in the kernel's clock: half a beat a host cycle. Only foldsim_vport_ctl controllers take lanes (foldsim --vmem-controller vport, --vmem-group:
    a pool or a memory alone); others keep their masters m_axi_mem_<i>. Every such controller gets a lane while
    channels last (the busiest first); the rest go one at a time to the controller of the most host cycles a frame
    (the larger of its requests a frame, one a host cycle, and a lane's beats a frame over a lane's beats a host
    cycle: each row's lanes are rotated by its index (foldsim_vport_ctl LANE_ROTATE), so a request of b beats puts
    b / N on a lane on average; foldsim_sim.json's load_members, each member's requests a frame and beats a request,
    else load_beats in whole rows), while more lanes shorten it, up to a lane per beat of its row or [platform]
    hbm_vmem_lanes (a cap a controller); channels still spare then go where more lanes shorten a request's fullest
    lane (ceil(beats / N) beats: its answer's latency)."""
    chans = m.get('platform.hbm_vmem')
    if not chans:
        return []
    if not isinstance(chans, list) or any(not isinstance(c, int) or not 0 <= c < 64 for c in chans) \
            or len(set(chans)) != len(chans):
        sys.exit(f'foldsim_flow: [platform] hbm_vmem {chans!r}: distinct HBM channels 0-63')
    clash = sorted(set(chans) & set(static))
    if clash:
        sys.exit(f'foldsim_flow: [platform] hbm_vmem {clash}: channels of the direct static ports (hbm_direct)')
    d = sim_defines(a)
    if 'FOLDSIM_VMEM_GROUPS' not in d or 'FOLDSIM_VMEM_VPORT' not in d:
        print('foldsim_flow: [platform] hbm_vmem: the virtual memories stay on their masters (direct lanes need '
              'foldsim --vmem-controller vport and --vmem-group)', file=sys.stderr)
        return []
    num = lambda key, dflt=0: int(str(d.get(key, dflt)).replace("64'h", '0x').replace("64'd", ''), 0)
    js = os.path.join(a.gen, 'foldsim_sim.json')
    info = json.load(open(js)).get('vmem_groups', []) if os.path.exists(js) else []
    ng = num('FOLDSIM_VMEM_GROUPS')
    # (A lane's 256 bits a cycle of its clock: the HBM ports' ([platform] hbm_mhz), or the kernel's own with
    # hbm_clock "kernel": half a beat a host cycle; a whole one with hbm_kernel_width 512.)
    width = hbm_kernel_width(m)                      # (checked here for every lane manifest)
    rate = (1.0 if width == 512 else 0.5) if hbm_kclk(m) else min(1.0, 256.0 * float(m.get('platform.hbm_mhz', 250)) / (512.0 * freq(a, m)))
    cap = int(m.get('platform.hbm_vmem_lanes', 64))
    groups = {}
    for g in range(ng):
        if not (num(f'FOLDSIM_VMEM_G{g}_POOL') or num(f'FOLDSIM_VMEM_G{g}_N') == 1):
            continue
        beats = max(1, -(-num(f'FOLDSIM_VMEM_G{g}_DW') // 512))
        ins = num(f'FOLDSIM_VMEM_G{g}_INSTANCES', 1)
        rows = 1 << num(f'FOLDSIM_VMEM_G{g}_AW')
        load = float(info[g].get('load_beats', ins * beats)) if g < len(info) else float(ins * beats)
        # (Its members' requests a frame and beats a request, foldsim_sim.json load_members; else whole rows.)
        ms = [(float(r), int(b)) for r, b in info[g].get('load_members', [])] if g < len(info) else []
        ms = ms or [(load / beats, beats)]
        # (A lane's region: the controller's rows at a lane's row bytes, aligned to its span, in the channel's
        # 512 MiB half of its pair's aperture.)
        rb = num(f'FOLDSIM_VMEM_G{g}_ROW_BYTES', 64)
        groups[g] = dict(beats=beats, load=max(load, 1e-9), ms=ms, lanes=0, cap=min(beats, cap),
                         span=(rows << max(0, (ins - 1).bit_length())) * rb)
    order = sorted(groups, key=lambda g: (-groups[g]['load'], g))
    free = list(chans)
    for g in order:
        if free:
            groups[g]['lanes'] = 1
            free.pop()
    # A request's beats go round the lanes from its row's rotation (the row index mod N): over a frame's rows a
    # lane moves beats / lanes of each request on average, `rate` beats a host cycle; and the controller takes one
    # request a host cycle. A controller's host cycles a frame: the larger.
    def cycles(x, n=None):
        n = n or x['lanes']
        return max(sum(r for r, _ in x['ms']), sum(r * b for r, b in x['ms']) / n / rate)
    # (The fewest lanes past its own that shorten it.)
    more = lambda x: next((k for k in range(x['lanes'] + 1, x['cap'] + 1) if cycles(x, k) < cycles(x)), None)
    while free:
        # (The busiest controller that a few more lanes shorten, while none busier is past help: lanes for one
        # that is not the frame's limit would not shorten it.)
        busiest = max((cycles(x) for x in groups.values() if x['lanes']), default=0)
        cand = [g for g in groups if groups[g]['lanes'] and more(groups[g]) and more(groups[g]) - groups[g]['lanes'] <= len(free)]
        g = max(cand, key=lambda g: (cycles(groups[g]), -g), default=None)
        if g is None or cycles(groups[g]) < busiest:
            break
        for _ in range(more(groups[g]) - groups[g]['lanes']):
            free.pop()
        groups[g]['lanes'] = more(groups[g])
    # Spare channels: a request answers when its fullest lane has (ceil(beats / lanes) beats), so they go to the
    # controller whose requests' fullest-lane beats a frame a few more lanes shorten, the most first.
    lat = lambda x, n=None: sum(r * -(-b // (n or x['lanes'])) for r, b in x['ms'])
    lmore = lambda x: next((k for k in range(x['lanes'] + 1, x['cap'] + 1) if lat(x, k) < lat(x)), None)
    while free:
        cand = [g for g in groups if groups[g]['lanes'] and lmore(groups[g])
                and lmore(groups[g]) - groups[g]['lanes'] <= len(free)]
        g = max(cand, key=lambda g: (lat(groups[g]), -g), default=None)
        if g is None:
            break
        k = lmore(groups[g])
        for _ in range(k - groups[g]['lanes']):
            free.pop()
        groups[g]['lanes'] = k
    # (Each controller's lanes on distinct pseudo-channel pairs first: the even channels, then the odd.)
    pool = sorted(chans, key=lambda c: (c & 1, c))
    out, at = [], 0
    for g in sorted(groups):
        n = groups[g]['lanes']
        if not n:
            continue
        lb = -(-groups[g]['beats'] // n)
        span = groups[g]['span'] // (64 << max(0, (groups[g]['beats'] - 1).bit_length())) * (64 << max(0, (lb - 1).bit_length()))
        if span > (1 << 29):
            sys.exit(f'foldsim_flow: vmem controller {g}: a lane\'s region of {span} bytes passes the 512 MiB of its '
                     'half of a channel pair')
        out.append((g, pool[at:at + n]))
        at += n
    print('foldsim_flow: vmem lanes (' + f'{rate:g} beats a host cycle a lane): ' + ', '.join(
        f'g{g} {len(cs)} ({groups[g]["beats"]}-beat rows, {groups[g]["load"]:.0f} beats a frame)' for g, cs in out)
        + (f'; on masters: {", ".join(f"g{g}" for g in range(ng) if g not in dict(out))}'
           if len(out) < ng else ''), file=sys.stderr)
    return out


LANES_JSON = 'foldsim_vmem_lanes.json'


def hbm_kclk(m):
    """[platform] hbm_clock: "static" (default: the direct masters 256 bits in hbm_clk, the static region's clock,
    bound straight to the HBM_AXI ports) or "kernel" (512 bits in the kernel's clock, each bound to its HBM<k> as
    any kernel master: the SLASH linker's root SmartConnect crosses to the port's clock and width)."""
    c = m.get('platform.hbm_clock', 'static')
    if c not in ('static', 'kernel'):
        sys.exit(f'foldsim_flow: [platform] hbm_clock {c!r}: "static" or "kernel"')
    return c == 'kernel'


def hbm_kernel_width(m):
    """[platform] hbm_kernel_width: the kernel-clock direct masters' width (hbm_clock "kernel"): 256 (default: the
    SLASH linker's root SmartConnect, 256 bits on both sides, which converts the clock but not the width) or 512 (an
    interconnect that converts the width too, as an XRT card's HBM switch does: a whole 512-bit beat a kernel cycle,
    no crossing logic, a shorter round trip; FOLDSIM_HBM_KCLK_512)."""
    w = m.get('platform.hbm_kernel_width', 256)
    if w not in (256, 512) or isinstance(w, bool):
        sys.exit(f'foldsim_flow: [platform] hbm_kernel_width {w!r}: 256 or 512')
    if w == 512 and not hbm_kclk(m):
        sys.exit('foldsim_flow: [platform] hbm_kernel_width needs hbm_clock = "kernel" (masters in hbm_clk are 256 bits)')
    return w


def hbm_vmem_windows(m):
    """[platform] hbm_vmem_windows: true for a card whose lanes each reach a bank of their own at its own address
    (an XRT card's HBM pseudo-channels, gen_platform.py --emit xrt-link --hbm-masters): every lane's region at 0,
    moved into a buffer in its bank by the lane's window (FOLDSIM_REG_MWIN), which the host sets. Only lanes in the
    kernel's clock have windows (hbm_clock "kernel"). Default false: the V80's apertures."""
    w = m.get('platform.hbm_vmem_windows', False)
    if not isinstance(w, bool):
        sys.exit(f'foldsim_flow: [platform] hbm_vmem_windows {w!r}: true or false')
    if w and not hbm_kclk(m):
        sys.exit('foldsim_flow: [platform] hbm_vmem_windows needs hbm_clock = "kernel" (lanes in hbm_clk have no window)')
    return w


def mem_read_ids(m):
    """[platform] mem_read_ids: the read ids a virtual memory's controller takes in turn at most (the kernel's
    C_M_AXI_MEM_READ_IDS; 0, the default: all of the id width's). 1 for a platform whose ports into memory are
    single-thread, where an AR of another id waits for every read of the last (the U55C's)."""
    n = m.get('platform.mem_read_ids', 0)
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        sys.exit(f'foldsim_flow: [platform] mem_read_ids {n!r}: an integer, 0 or more')
    return n


def axi_attrs(m):
    """[platform] axi_cache and axi_prot: the memory attributes (AxCACHE, 4 bits; AxPROT, 3 bits) every
    device-memory master drives, for a platform whose ports take them from the kernel: a Zynq UltraScale+ PS port
    reads a transaction without AxPROT as secure, and one behind the SMMU as the attributes it carries (the KV260:
    axi_cache = 3, normal non-cacheable bufferable; axi_prot = 2, non-secure data). Neither given: the masters have
    no such ports, as an XRT or SLASH kernel's. Returns (cache, prot) or None."""
    c, p = m.get('platform.axi_cache'), m.get('platform.axi_prot')
    if c is None and p is None:
        return None
    for k, v, hi in (('axi_cache', c, 15), ('axi_prot', p, 7)):
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= hi:
            sys.exit(f'foldsim_flow: [platform] {k} {v!r}: an integer 0..{hi} (axi_cache and axi_prot go together)')
    return c, p


def mem_windows(a, m, ports, masters, header):
    """[platform] mem_window_stride and mem_window_first (bytes, 4 KiB aligned; default 0): the virtual memories'
    region masters' windows (FOLDSIM_REG_MWIN) when the kernel is configured, region master j's at mem_window_first +
    j x mem_window_stride, so that each master's part of the region is in memory of its own (an HBM pseudo-channel
    each: 1 GiB apart on the V80) under a host that knows nothing of windows. The kernel header's lines, [] for none
    (both 0: every window zero until a host writes it). `masters`: the memory ports' masters; `header`: the virtual
    memories' part of the kernel header (vmem_ports.py).

    Such a host clears [VMEM_BASE, VMEM_BASE + VMEM_BYTES) and nothing where the windows put the masters' rows, so
    the kernel must never read a row there that it has not written whole. A controller does not where it answers
    never-written rows on chip, a bit a row (foldsim_sim.json known_zero 1, kz_shift 0: a block's bit would send its
    other rows' reads to memory once one is written): foldsim_vmem and foldsim_vport_ctl both make such a row's first
    write whole. A region master with a controller that does not keeps window 0 (its rows in the region the host
    clears, as without the keys: FOLDSIM_MEM_WINDOW_MASTERS, a bit a region master with a window); the others keep
    their places, first + j strides. Refused with no such master, and with anything else in the region or reading
    it: static ports and fixed engines on the masters (no bits: they read what the host cleared), s28 region
    controllers, a snapshot readout (the host reads the region's rows back from where it placed it)."""
    val = {}
    for key in ('mem_window_first', 'mem_window_stride'):
        v = m.get(f'platform.{key}', 0)
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v < (1 << 64) or v & 4095:
            sys.exit(f'foldsim_flow: [platform] {key} {v!r}: bytes, 4 KiB aligned')
        val[key] = v
    first, stride = val['mem_window_first'], val['mem_window_stride']
    if not first and not stride:
        return []
    no = lambda why: sys.exit(f'foldsim_flow: [platform] mem_window_stride / mem_window_first: {why}')
    d = sim_defines(a)
    js = os.path.join(a.gen, 'foldsim_sim.json')
    info = json.load(open(js)) if os.path.exists(js) else {}
    ring = int('FOLDSIM_PROF_RING_PORT' in header)
    region = int(vmem_ports(a, ports, '--masters').strip()) - masters - ring
    if (not int(d.get('FOLDSIM_VMEM_COUNT', '0'), 0) or region <= 0
            or re.search(r'^`define FOLDSIM_VMEM_(ON_PORTS|NO_MASTERS)\s*$', header, re.M)):
        no('the kernel has no region master (virtual memories on masters of their own)')
    if 'FOLDSIM_S28' in d:
        no('s28 region controllers have no known-zero rows a row (their rows are read as the host cleared them)')
    if 'FOLDSIM_VPORTS' in d and not getattr(a, 'direct_vports', False):
        no('the static ports on the region masters read rows as the host cleared them ([platform] hbm_direct takes '
           'them off the masters)')
    if 'FOLDSIM_VENGINES' in d:
        no('the fixed engines on the region masters read rows as the host cleared them')
    if 'FOLDSIM_PROF_SNAP' in d:
        no('the snapshot readout has the host read the region where it placed it (--snapshot-port)')
    if re.fullmatch(r"(\d*'[dhb])?0+", d.get('FOLDSIM_VMEM_KNOWN_ZERO', '1')) \
            or re.search(r"^`define FOLDSIM_VMEM_KNOWN_ZERO\s+(\d*'[dhb])?0+\s*$", header, re.M):
        no('FOLDSIM_VMEM_KNOWN_ZERO 0 turns the known-zero rows off')
    grouped = 'FOLDSIM_VMEM_GROUPS' in d
    ctl = info.get('vmem_groups' if grouped else 'vmem')
    if not ctl:
        no(f'no virtual memories in {js}')
    # Each controller's master (FOLDSIM_VMEM_REPEAT and its parts: `f(port, controller); a controller on direct lanes
    # has none), and the masters whose controllers all answer every never-written row on chip.
    of = {int(k): int(p) - masters for ln in header.splitlines() if ln.startswith('`define FOLDSIM_VMEM_REPEAT')
          for p, k in re.findall(r'`f\((\d+), (\d+)\)', ln)}
    if not of or any(not 0 <= j < region or k >= len(ctl) for k, j in of.items()):
        no('the kernel header does not give each controller its region master (FOLDSIM_VMEM_REPEAT)')
    bad = {}
    for k, j in sorted(of.items()):
        c = ctl[k]
        if c.get('known_zero') != 1 or c.get('kz_shift') != 0:
            bad.setdefault(j, []).append(f'controller {k} ({"group" if grouped else c.get("port", "memory")}: known_zero '
                                         f'{c.get("known_zero")}, kz_shift {c.get("kz_shift")})')
    on = [j for j in range(region) if j not in bad]
    why = '; '.join(f'm_axi_mem_{masters + j}: {", ".join(bad[j])}' for j in sorted(bad))
    if not on:
        no('no region master whose controllers answer every never-written row on chip (foldsim_sim.json known_zero 1 '
           f'and kz_shift 0 needed, foldsim --vmem-known-zero-bits; {why}), and the host clears only the region where '
           'it placed it')
    size = int(info.get('vmem_bytes', 0))
    if stride and stride < size and region > 1:
        no(f'a stride of {stride} bytes is less than the region ({size} bytes): the masters\' parts would overlap')
    if first + (region - 1) * stride + size > (1 << 64):
        no(f'{region} region masters pass the address space')
    print(f'foldsim_flow: default windows: {len(on)} of {region} region master(s), m_axi_mem_{masters} at 0x{first:x}'
          + (f', 0x{stride:x} apart' if region > 1 else '')
          + (f'; window 0 (rows the host must have cleared are read): {why}' if bad else ''), file=sys.stderr)
    lines = [f"`define FOLDSIM_MEM_WINDOW_FIRST 64'h{first:x}", f"`define FOLDSIM_MEM_WINDOW_STRIDE 64'h{stride:x}"]
    if bad:
        lines.append(f"`define FOLDSIM_MEM_WINDOW_MASTERS 32'h{sum(1 << j for j in on):x}")
    return lines


def hbm_aperture(k):
    """HBM_AXI_<k>'s half of its pseudo-channel pair's aperture."""
    return HBM_BASE + (k >> 1) * (1 << 30) + (k & 1) * (1 << 29)


def mem_ports(m):
    ports = m.get('platform.mem_ports')
    if ports not in (1, 2, 4, 8, 16, 32):
        sys.exit(f'foldsim_flow: [platform] mem_ports {ports}: the kernel has 1, 2, 4, 8, 16 or 32 memory ports')
    return ports


def mem_repeat(q, n):
    """FOLDSIM_MEM_REPEAT<q>(f,s): `f(p) for masters 8q..8q+7, joined by `s, a
    part after the first led by `s unless it is empty."""
    xs = ['`f(%d)' % p for p in range(8 * q, min(8 * q + 8, n))]
    return ('`s ' if q and xs else '') + ' `s '.join(xs)


def kernel_vh(a, m):
    ports = mem_ports(m)
    id_w = m.get('platform.mem_id_width')
    if id_w is None:
        sys.exit('kernel-vh: [platform] mem_id_width is the AXI id width of the target\'s memory ports')
    shift = m.get('platform.mem_channel_shift', 0)
    spec = next((v for v in (m.get(f'{s}.axi_spec') for s in ('platform', 'options', 'memory')) if v), 0)
    a.direct_vports = bool(vports(a, m))
    lanes = vmem_lanes(a, m, [k for _, k, _ in vports(a, m)])
    # (The lanes as chosen here, for cfg: the same masters whatever clock it is given.)
    lj = os.path.join(a.gen, LANES_JSON)
    if lanes:
        json.dump({'kernel_mhz': freq(a, m), 'lanes': lanes}, open(lj, 'w'))
    elif os.path.exists(lj):
        os.remove(lj)
    a.direct_groups = [g for g, _ in lanes]
    masters = int(vmem_ports(a, ports, '--port-masters').strip())
    lines = [a.banner, f'`define FOLDSIM_MEM_PORTS {ports}', f'`define FOLDSIM_MEM_CH_SHIFT {shift}',
             f'`define FOLDSIM_MEM_ID_W {id_w}', f'`define FOLDSIM_MEM_MASTERS {masters}']
    lines += [f'`define FOLDSIM_MEM_REPEAT{q}(f,s) {mem_repeat(q, masters)}' for q in range(4)]
    if spec:
        lines.append(f'`define FOLDSIM_MEM_SPEC {spec}')
    if mem_read_ids(m):
        lines.append(f'`define FOLDSIM_MEM_READ_IDS {mem_read_ids(m)}')
    if axi_attrs(m):
        lines += ['`define FOLDSIM_AXI_ATTRS', f'`define FOLDSIM_AXI_CACHE {axi_attrs(m)[0]}',
                  f'`define FOLDSIM_AXI_PROT {axi_attrs(m)[1]}']
    vp = vports(a, m)
    if vp:
        # Direct static ports: port p on HBM_AXI_<k>, its region the k's half of the pair's aperture.
        lines += ['`define FOLDSIM_VPORT_DIRECT', f'`define FOLDSIM_VPORT_BYTES {sum(pp["BYTES"] for _, _, pp in vp)}']
        for p, k, _ in vp:
            lines += [f'`define FOLDSIM_VPORT{p}_HBM {k}',
                      f"`define FOLDSIM_VPORT{p}_ADDR 64'h{HBM_BASE + (k >> 1) * (1 << 30) + (k & 1) * (1 << 29):x}"]
        # (8 a line, as the memory ports': at most 64 ports.)
        lines += [f'`define FOLDSIM_VPORT_REPEAT{q}(f,s) {mem_repeat(q, len(vp))}' for q in range(8)]
    if lanes:
        # The virtual memories' lanes: direct masters after the static ports', lane l of controller g on
        # m_axi_hbm_<p>, its region its channel's half of the pair's aperture.
        hbm = [k for _, k, _ in vp]
        lines.append('`define FOLDSIM_VMEM_DIRECT')
        of = dict(lanes)
        win = hbm_vmem_windows(m)
        tri = []
        for g in range(int(sim_defines(a)['FOLDSIM_VMEM_GROUPS'])):
            cs = of.get(g, [])
            # (Lane l at bits l*64: the last lane first in the concatenation, zero-extended to 64 lanes.)
            # (With windows every lane's region is at 0: its window moves it into its own bank.)
            bases = ', '.join("64'h0" if win else f"64'h{hbm_aperture(k):x}" for k in reversed(cs)) or "64'h0"
            lines += [f'`define FOLDSIM_VMEM_G{g}_LANES {len(cs)}',
                      f"`define FOLDSIM_VMEM_G{g}_LANE_BASES 4096'({{{bases}}})"]
            for l, k in enumerate(cs):
                tri.append(f'`f({g}, {l}, {len(hbm)})')
                lines.append(f'`define FOLDSIM_HBM{len(hbm)}_CH {k}')
                hbm.append(k)
        lines.append('`define FOLDSIM_VMEM_LANE_REPEAT(f,s) ' + ' `s '.join(tri))
        if len(hbm) > 64:
            sys.exit(f'foldsim_flow: {len(hbm)} direct HBM masters: at most 64')
        lines.append('`define FOLDSIM_HBM_DIRECT')
        lines += [f'`define FOLDSIM_HBM_REPEAT{q}(f,s) {mem_repeat(q, len(hbm))}' for q in range(8)]
    if lanes:
        # (The controllers' masters m_axi_mem_<i> left beside the lanes, after the memory ports' and before the
        # profile ring's: those the emulator serves as the virtual memories', its FOLDSIM_VMEM_MASTERS.)
        rest = vmem_ports(a, ports)
        left = int(vmem_ports(a, ports, '--masters').strip()) - masters - int('FOLDSIM_PROF_RING_PORT' in rest)
        lines.append(f'`define FOLDSIM_VMEM_AXI_MASTERS {left}')
    if vp or lanes:
        # (The direct masters, in hbm_clk or, FOLDSIM_HBM_KCLK, the kernel's: the emulator serves them,
        # foldsim_emul FOLDSIM_HBM_MASTERS.)
        n = len(vp) + sum(len(cs) for _, cs in lanes)
        lines += [f'`define FOLDSIM_HBM_MASTERS {n}', f"`define FOLDSIM_HBM_MHZ {m.get('platform.hbm_mhz', 250)}"]
        if hbm_kclk(m):
            lines.append('`define FOLDSIM_HBM_KCLK')
            if hbm_kernel_width(m) == 512:
                lines.append('`define FOLDSIM_HBM_KCLK_512')
    # The target's control port (foldsim_tctl) and host-memory master (foldsim_hmem): their widths, the host
    # endpoint's latency (target cycles, [platform] host_latency) and longest read (beats, [platform] host_burst).
    ax = target_port(a, m, 'axil')
    if ax:
        lines += ['`define FOLDSIM_TGT_AXIL', f"`define FOLDSIM_TGT_AXIL_ADDR_W {ax['fields']['awaddr']}"]
    hp = target_port(a, m, 'host')
    if hp:
        lat, burst = m.get('platform.host_latency', HOST_LATENCY), m.get('platform.host_burst', HOST_BURST)
        if not (isinstance(lat, int) and lat >= 1) or burst not in (16, 32, 64, 128, 256):
            sys.exit(f'kernel-vh: [platform] host_latency {lat!r} (target cycles, 1 or more), host_burst {burst!r} '
                     '(beats: 16, 32, 64, 128 or 256)')
        lines += ['`define FOLDSIM_HOST_PORT', f"`define FOLDSIM_HOST_ID_W {max(1, hp['id_w'])}",
                  f"`define FOLDSIM_HOST_DATA_W {hp['fields']['wdata']}",
                  f"`define FOLDSIM_HOST_ADDR_W {hp['fields']['awaddr']}",
                  f'`define FOLDSIM_HOST_LATENCY {lat}', f'`define FOLDSIM_HOST_BURST {burst}']
    header = vmem_ports(a, ports)
    lines += mem_windows(a, m, ports, masters, header)
    return '\n'.join(lines) + '\n' + header


def sim_ports(a):
    """The target's ports as the simulator has them: {name_bits: width}."""
    return {p['name']: p['width'] for p in json.load(open(os.path.join(a.gen, 'foldsim_sim.json')))['ports']}


def sim_dirs(a):
    """The simulator's ports' directions: {name: 'in' | 'out'} (a target input's channel bits are 'in')."""
    return {p['name']: p['dir'] for p in json.load(open(os.path.join(a.gen, 'foldsim_sim.json')))['ports']}


# The target's AXI4-Lite control port and its AXI4 master into host memory, as their endpoints take them: per field,
# whether the target drives it (an output), and whether the target may lack it (the endpoint then takes OKAY, all
# strobes, id 0). Widths are the target's, checked against the endpoint's where it has one.
AXIL_FIELDS = [('awvalid', False, False), ('awaddr', False, False), ('wvalid', False, False), ('wdata', False, False),
               ('wstrb', False, True), ('bready', False, False), ('arvalid', False, False), ('araddr', False, False),
               ('rready', False, False), ('awready', True, False), ('wready', True, False), ('bvalid', True, False),
               ('bresp', True, True), ('arready', True, False), ('rvalid', True, False), ('rdata', True, False),
               ('rresp', True, True)]
HOST_FIELDS = [('awvalid', True, False), ('awaddr', True, False), ('awid', True, True), ('awlen', True, False),
               ('wvalid', True, False), ('wdata', True, False), ('wstrb', True, True), ('wlast', True, False),
               ('arvalid', True, False), ('araddr', True, False), ('arid', True, True), ('arlen', True, False),
               ('rready', True, False), ('bready', True, False), ('awready', False, False), ('wready', False, False),
               ('arready', False, False), ('rvalid', False, False), ('rdata', False, False), ('rlast', False, False),
               ('rid', False, True), ('rresp', False, True), ('bvalid', False, False), ('bid', False, True),
               ('bresp', False, True)]
HOST_LATENCY = 64
HOST_BURST = 64


def target_port(a, m, kind):
    """The target's AXI4-Lite control port (kind 'axil') or host-memory master ('host'): None, or
    {'prefix', 'fields': {field: width}, 'extra': [(name, width, target output)]}: the manifest's prefix
    ([platform.control] axil, [platform] host; "" for none), else the port of the conventional name where the
    target has one. A field the endpoint needs and the target lacks is refused; the target's other fields of
    the prefix are extra (its outputs dropped, its inputs given zero)."""
    if not os.path.exists(os.path.join(a.gen, 'foldsim_sim.json')):
        return None
    ports, dirs = sim_ports(a), sim_dirs(a)
    if kind == 'axil':
        ctl = m.get('platform.control')
        pre = ctl.get('axil') if isinstance(ctl, dict) and 'axil' in ctl else (None if ctl is not None else 's_axi_ctrl')
        fields, what = AXIL_FIELDS, '[platform.control] axil'
    else:
        pre = m.get('platform.host', 'm_axi_host')
        fields, what = HOST_FIELDS, '[platform] host'
    if not pre:
        return None
    if not (isinstance(pre, str) and re.fullmatch(r'[A-Za-z_]\w*', pre)):
        sys.exit(f'foldsim_flow: {what} = {pre!r}: a port prefix of the target')
    mine = {n[len(pre) + 1:-5]: n for n in ports if n.startswith(pre + '_') and n.endswith('_bits')}
    if not mine:
        if (kind == 'axil' and isinstance(m.get('platform.control'), dict)) or m.get('platform.host') is not None:
            sys.exit(f'foldsim_flow: {what} = {pre!r}: the target has no such port')
        return None
    out = {'prefix': pre, 'fields': {}, 'extra': []}
    for f, t_out, optional in fields:
        n = mine.pop(f, None)
        if n is None:
            if not optional:
                sys.exit(f'foldsim_flow: {what} {pre}: the target has no {pre}_{f}')
            continue
        if (dirs[n] == 'out') != t_out:
            sys.exit(f'foldsim_flow: {what} {pre}: {pre}_{f} is a target {dirs[n] + "put"}')
        out['fields'][f] = ports[n]
    out['extra'] = sorted((f'{pre}_{f}', ports[n], dirs[n] == 'out') for f, n in mine.items())
    w = out['fields']
    if kind == 'axil':
        if w['wdata'] != 32 or w['rdata'] != 32:
            sys.exit(f'foldsim_flow: {what} {pre}: a 32-bit port (the kernel\'s control port is), not {w["wdata"]}')
        if w['awaddr'] != w['araddr']:
            sys.exit(f'foldsim_flow: {what} {pre}: AWADDR and ARADDR differ in width')
    else:
        if w['wdata'] != w['rdata'] or w['awaddr'] != w['araddr'] or w['awaddr'] > 64:
            sys.exit(f'foldsim_flow: {what} {pre}: WDATA/RDATA or AWADDR/ARADDR differ, or addresses past 64 bits')
        if w['awlen'] != 8 or w['arlen'] != 8:
            sys.exit(f'foldsim_flow: {what} {pre}: AXI4 lengths are 8 bits')
        ids = {w[f] for f in ('awid', 'arid', 'rid', 'bid') if f in w}
        if len(ids) > 1:
            sys.exit(f'foldsim_flow: {what} {pre}: its ids differ in width')
        out['id_w'] = ids.pop() if ids else 0
    return out


def sinks(a, m):
    """The target outputs taken and dropped: [platform] sink, else `interrupt` where the target has it."""
    ports, dirs = sim_ports(a), sim_dirs(a)
    names = m.get('platform.sink')
    if names is None:
        names = ['interrupt'] if 'interrupt_bits' in ports else []
    for n in names:
        if f'{n}_bits' not in ports or dirs[f'{n}_bits'] != 'out':
            sys.exit(f'foldsim_flow: [platform] sink {n}: not a target output')
    return [(n, ports[f'{n}_bits']) for n in names]


def control(a, m):
    """The control endpoint's binding: the manifest's [platform.control], else
    by name: each role bound to the target port of the endpoint's own name
    (reset, start, busy, dcr_req_*, dcr_rsp_*) where the target has one, the
    CSR widths those ports' widths."""
    ctl = m.get('platform.control')
    if ctl is not None:
        return ctl
    ports = sim_ports(a)
    ctl = {}
    # (A Vitis kernel's reset: active low.)
    if 'reset_bits' not in ports and 'ap_rst_n_bits' in ports:
        ctl['reset'] = '!ap_rst_n'
    for key, port, _, _ in ROLES:
        if f'{port}_bits' not in ports:
            continue
        sec, _, field = key.partition('.')
        if field:
            ctl.setdefault(sec, {})[field] = port
        else:
            ctl[sec] = port
    for key, port in (('csr_addr_width', 'dcr_req_addr'), ('csr_data_width', 'dcr_req_data')):
        if f'{port}_bits' in ports:
            ctl[key] = ports[f'{port}_bits']
    return ctl


def binding(m, ctl=None):
    """[(ctrl port, width, drives, channel name, target port or None, active low)]."""
    if ctl is None:
        ctl = m.get('platform.control')
    if not isinstance(ctl, dict):
        sys.exit('afu: the manifest has no [platform.control] binding (the control endpoint\'s target ports)')
    known = {'reset', 'start', 'busy', 'csr_req', 'csr_rsp', 'csr_addr_width', 'csr_data_width', 'axil'}
    for k in ctl:
        if k not in known:
            sys.exit(f'afu: [platform.control] {k}: not one of {sorted(known)}')
    out = []
    for key, port, width, drives in ROLES:
        sec, _, field = key.partition('.')
        v = ctl.get(sec)
        if field:
            if v is not None and not isinstance(v, dict):
                sys.exit(f'afu: [platform.control] {sec} is a table of {{valid, ...}}')
            v = (v or {}).get(field)
        if v is not None and not (isinstance(v, str) and re.fullmatch(r'!?[A-Za-z_]\w*', v)):
            sys.exit(f'afu: [platform.control] {key} = {v!r}: a target port name, "!" for active low')
        low = bool(v) and v.startswith('!')
        name = v[1:] if low else v
        if low and width != '1':
            sys.exit(f'afu: [platform.control] {key}: only one-bit roles may be active low')
        chan = name if name and not low else f'foldsim_{"ctl" if name else "nc"}_{port}'
        out.append((port, width, drives, chan, name, low))
    if not any(n for *_, n, _ in out):
        sys.exit('afu: [platform.control] binds no target port')
    return out


def afu(a, m):
    tpl = open(os.path.join(rtl_dir(a), 'foldsim_afu.sv.in')).read()
    tpl = tpl[tpl.index('// Copyright'):]
    ctl = control(a, m)
    bind = binding(m, ctl)
    aw, dw = ctl.get('csr_addr_width', 12), ctl.get('csr_data_width', 32)
    # The target's ports as the simulator has them: each bound one's width.
    ports = sim_ports(a)
    widths = {'1': 1, 'DCR_ADDR_W': aw, 'DCR_DATA_W': dw}
    chans, ties = [], []
    for port, width, drives, chan, name, low in bind:
        if name:
            if f'{name}_bits' not in ports:
                sys.exit(f'afu: [platform.control] binds {name}, which is no port of the simulator')
            if ports[f'{name}_bits'] != widths[width]:
                sys.exit(f'afu: {name} is {ports[name + "_bits"]} bits, the endpoint\'s {port} {widths[width]}')
            chans.append(f'    `FOLDSIM_CH({name}, {width})')
        if chan != name:
            chans.append(f'    `FOLDSIM_CH({chan}, {width})')
        if name and low:
            src, dst = (chan, name) if drives else (name, chan)
            ties += [f'    assign {dst}_valid = {src}_valid;', f'    assign {src}_ready = {dst}_ready;',
                     f'    assign {dst}_bits = ~{src}_bits;']
        elif not name and drives:
            ties.append(f'    assign {chan}_ready = 1\'b1;')
        elif not name:
            ties += [f'    assign {chan}_valid = 1\'b1;', f'    assign {chan}_bits = \'0;']
    sim = [f'        `FOLDSIM_IN({name})' for _, _, _, _, name, _ in bind if name]
    # (foldsim --announced-env: the control endpoint's channels all take its `soon`.)
    sim += [f"        .{name}_soon (ctl_soon)" for _, _, _, _, name, _ in bind if name and f'{name}_soon' in ports]
    # The target's control port and host-memory master on their endpoints' channels (tax_*, hst_*, the
    # template's), a field the target lacks tied off; their other fields, and the sinks, on channels of their own.
    for kind, tag, fields in (('axil', 'tax', AXIL_FIELDS), ('host', 'hst', HOST_FIELDS)):
        tp = target_port(a, m, kind)
        if tp is None:
            continue
        pre = tp['prefix']
        for f, t_out, _ in fields:
            if f in tp['fields']:
                n = f'{pre}_{f}'
                sim.append(f'        .{n}_valid ({tag}_{f}_valid), .{n}_ready ({tag}_{f}_ready), '
                           f'.{n}_bits ({tag}_{f}_bits)')
                if f'{n}_soon' in ports:
                    sim.append(f"        .{n}_soon (1'b0)")
            elif t_out:
                ties += [f"    assign {tag}_{f}_valid = 1'b1;", f"    assign {tag}_{f}_bits = '0;"]
            else:
                ties.append(f"    assign {tag}_{f}_ready = 1'b1;")
        for n, w, t_out in tp['extra']:
            chans.append(f'    `FOLDSIM_CH({n}, {w})')
            ties += [f"    assign {n}_ready = 1'b1;"] if t_out else [f"    assign {n}_valid = 1'b1;",
                                                                    f"    assign {n}_bits = '0;"]
            sim.append(f'        `FOLDSIM_IN({n})')
            if not t_out and f'{n}_soon' in ports:
                sim.append(f"        .{n}_soon (1'b0)")
    for n, w in sinks(a, m):
        chans.append(f'    `FOLDSIM_CH({n}, {w})')
        ties.append(f"    assign {n}_ready = 1'b1;")
        sim.append(f'        `FOLDSIM_IN({n})')
    ctrl = [f'        `FOLDSIM_IN({port})' if chan == port else
            f'        .{port}_valid ({chan}_valid), .{port}_ready ({chan}_ready), .{port}_bits ({chan}_bits)'
            for port, _, _, chan, _, _ in bind]
    join = lambda xs: ',\n'.join(xs)
    s = tpl.replace('@CSR_ADDR_W@', str(aw)).replace('@CSR_DATA_W@', str(dw))
    s = s.replace('@CONTROL_CHANNELS@', '\n'.join(chans + ties))
    s = s.replace('@CONTROL_SIM@', join(sim)).replace('@CONTROL_CTRL@', join(ctrl))
    left = re.findall(r'@[A-Z_]+@', s)
    if left:
        sys.exit(f'afu: template markers left: {left}')
    return s


KERNEL_FILES = ['foldsim_token.sv', 'foldsim_mem_bmap.sv', 'foldsim_mem_bank.sv', 'foldsim_mem.sv',
                'foldsim_vmem.sv', 'foldsim_vmem_share.sv', 'foldsim_vmem_group.sv', 'foldsim_vmem_pool.sv']


def kernel_srcs(a):
    d = rtl_dir(a)
    gen = os.path.abspath(a.gen)
    folded = re.search(r'^`define FOLDSIM_PORTS ', open(sim_vh(a)).read(), re.M)
    files = [os.path.join(d, f) for f in KERNEL_FILES]
    if folded:
        thr = os.path.join(os.path.abspath(a.threaded or d), 'foldsim_mem_threaded.sv')
        if not os.path.exists(thr):
            sys.exit(f'kernel-srcs: the simulator folds its memory ports, and there is no {thr} (portfold_gen.sh)')
        files += [thr, os.path.join(d, 'foldsim_mem_fold.sv'), os.path.join(d, 'foldsim_vmem_rfifo.sv'), os.path.join(d, 'foldsim_mem_pcdemux.sv')]
        # The folded endpoint's RSP stage (the AFU's mem_fold_rsp), in a shell whose endpoint has one: its boundary
        # registered, the endpoint pushes its records to it (a kernel RTL from before it has no such file).
        xrsp = os.path.join(d, 'foldsim_mem_xrsp.sv')
        if os.path.exists(xrsp):
            files.append(xrsp)
    # Static ports (FOLDSIM_VPORTS), or static ports in the virtual memories'
    # controllers' place (FOLDSIM_VMEM_VPORT: foldsim_vport_ctl around one).
    text = open(sim_vh(a)).read()
    ctl = re.search(r'^`define FOLDSIM_VMEM_VPORT\s*$', text, re.M)
    if ctl or re.search(r'^`define FOLDSIM_VPORTS ', text, re.M):
        files.append(os.path.join(d, 'foldsim_vport.sv'))
    if ctl:
        files.append(os.path.join(d, 'foldsim_vport_ctl.sv'))
    # The profile stream's registers and the control port's split before them (foldsim_axil_split), where the
    # simulator was built with --profile (FOLDSIM_PROF_TICK_BITS).
    if re.search(r'^`define FOLDSIM_PROF_TICK_BITS ', text, re.M):
        files.append(os.path.join(d, 'foldsim_axil_split.sv'))
        files.append(os.path.join(d, 'foldsim_prof.sv'))
        # (C6, --profile-ring: the ring in device memory, on a master of its own.)
        if re.search(r'^`define FOLDSIM_PROF_RING\s*$', text, re.M):
            files.append(os.path.join(d, 'foldsim_prof_ring.sv'))
    # Fixed engines (FOLDSIM_VENGINES): a foldsim_vmem_engine each.
    if re.search(r'^`define FOLDSIM_VENGINES ', text, re.M):
        files.append(os.path.join(d, 'foldsim_vmem_engine.sv'))
    # The drain-then-reset (foldsim_afu_reset, a foldsim_axi_drain on every master, its status received by a
    # foldsim_drain_rx), in a shell whose AFU has it (a kernel RTL from before it has none of the files).
    for f in ('foldsim_axi_drain.sv', 'foldsim_drain_rx.sv', 'foldsim_afu_reset.sv'):
        if os.path.exists(os.path.join(d, f)):
            files.append(os.path.join(d, f))
    # The target's control port's and host-memory master's endpoints, where the target has them (kernel-vh
    # FOLDSIM_TGT_AXIL, FOLDSIM_HOST_PORT).
    kvh = os.path.join(gen, 'foldsim_kernel.vh')
    kv = open(kvh).read() if os.path.exists(kvh) else ''
    if re.search(r'^`define FOLDSIM_TGT_AXIL\s*$', kv, re.M):
        files.append(os.path.join(d, 'foldsim_tctl.sv'))
    if re.search(r'^`define FOLDSIM_HOST_PORT\s*$', kv, re.M):
        files.append(os.path.join(d, 'foldsim_hmem.sv'))
    files += [os.path.join(d, 'foldsim_ctrl.sv'), os.path.abspath(a.afu or os.path.join(gen, 'foldsim_afu.sv'))]
    return '\n'.join([f'+incdir+{d}', f'+incdir+{gen}', os.path.join(gen, 'foldsim_sim.sv')] + files) + '\n'


def floorplan(a, m):
    """The generation's floorplan (<gen>/foldsim_floorplan.tcl) with the kernel shell's own pins: the folded
    endpoint's RSP stage (the AFU's mem_fold_rsp, a shell with foldsim_mem_xrsp.sv) in the simulator level's SLR,
    where the generation pins the level (foldsim --slr-level): the RSP stream's one SLR crossing is then the
    endpoint's registers to the stage's, flop to flop, wherever the endpoint sits (--mem-endpoint-slr). Unchanged
    when the generation pins no level, folds no memory ports or the shell has no stage; the stage's pin is written
    once.

    In a shell with the drain-then-reset (foldsim_axi_drain.sv), the drain gates of the PC demux's masters (drain_m<k>,
    k below the memory ports' master count) beside the demux, where the generation pins it: a gate passes its master's
    AXI channels through (valid/ready gating, the burst counters), so it sits with their producer, and the master's one
    SLR crossing stays the shell port's (an unpinned gate put its logic between the pinned endpoint's registers and the
    port, a combinational SLR crossing)."""
    fp = os.path.join(a.gen, 'foldsim_floorplan.tcl')
    if not os.path.exists(fp):
        sys.exit(f'floorplan: no {fp}')
    text = open(fp).read()
    level = re.search(r'NAME !~ "\*/foldsim_slr\*"\} \$sim/\*\]\s*\n\s*if \{\[llength \$c\] > 0\} '
                      r'\{ set_property USER_SLR_ASSIGNMENT (\S+) \$c \}', text)
    folded = re.search(r'^`define FOLDSIM_PORTS ', open(sim_vh(a)).read(), re.M)
    stage = os.path.exists(os.path.join(rtl_dir(a), 'foldsim_mem_xrsp.sv'))
    if level and folded and stage and 'get_cells -quiet -hierarchical mem_fold_rsp]' not in text:
        text += ('# The folded endpoint\'s RSP stage beside the simulator level (kernel shell, foldsim_flow.py floorplan).\n'
                 'set c [get_cells -quiet -hierarchical mem_fold_rsp]\n'
                 f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT {level.group(1)} $c }}\n')
    demux = re.search(r'get_cells -quiet -hierarchical mem_pcdemux\]\s*\n\s*if \{\[llength \$c\] == 1\} '
                      r'\{ set_property USER_SLR_ASSIGNMENT (\S+) \$c \}', text)
    gates = os.path.exists(os.path.join(rtl_dir(a), 'foldsim_axi_drain.sv'))
    if folded and demux and gates and 'get_cells -quiet -hierarchical drain_m' not in text:
        npm = int(vmem_ports(a, mem_ports(m), '--port-masters').strip())
        text += "# The PC demux's masters' drain gates beside it (kernel shell, foldsim_flow.py floorplan).\n"
        for k in range(npm):
            text += (f'set c [get_cells -quiet -hierarchical drain_m{k}]\n'
                     f'if {{[llength $c] == 1}} {{ set_property USER_SLR_ASSIGNMENT {demux.group(1)} $c }}\n')
    return text


def freq(a, m):
    f = a.freq or m.get('platform.clock_mhz')
    if not f:
        sys.exit('foldsim_flow: no kernel clock ([platform] clock_mhz or --freq)')
    return int(f)


def cfg(a, m):
    a.direct_vports = bool(vports(a, m))
    lj = os.path.join(a.gen, LANES_JSON)
    if os.path.exists(lj):
        # The lanes kernel-vh chose (its kernel clock: the lanes' count follows it).
        js = json.load(open(lj))
        lanes = [(g, cs) for g, cs in js['lanes']]
        if js['kernel_mhz'] != freq(a, m):
            print(f'foldsim_flow: cfg at {freq(a, m)} MHz, the lanes chosen at {js["kernel_mhz"]} MHz (kernel-vh '
                  '--freq): kept', file=sys.stderr)
    else:
        lanes = vmem_lanes(a, m, [k for _, k, _ in vports(a, m)])
    a.direct_groups = [g for g, _ in lanes]
    masters = vmem_ports(a, mem_ports(m), '--masters').strip()
    # (The kernel's master m_axi_host, where the target has a host-memory master, on the card's host tag.)
    host = [] if target_port(a, m, 'host') else ['--no-host']
    cmd = [sys.executable, os.path.join(FLOW, 'platform', 'gen_platform.py'), '--flow=aved',
           f'--device={m.get("platform.device", DEVICE)}', '--emit=cfg', '--kernel=foldsim_afu'] + host + [
           f'--mem-ports={masters}', f'--kernel-mhz={freq(a, m)}']
    vp = vports(a, m)
    hbm = [k for _, k, _ in vp] + [k for _, cs in lanes for k in cs]
    if hbm:
        cmd.append('--hbm-direct=' + ','.join(str(k) for k in hbm))
        if hbm_kclk(m):
            cmd.append('--hbm-kclk')
    text = subprocess.run(cmd, check=True, text=True, capture_output=True).stdout
    # The folded endpoint pinned in an SLR of its own ports (foldsim --mem-endpoint-slr): its 4 masters, master k the
    # target memory's PC k, on that SLR's MEM_<SLR>_k (vmem_ports.py --port-masters: 4 through the kernel's PC demux).
    ep = re.search(r'^`define FOLDSIM_MEM_ENDPOINT_SLR "(SLR\d+)"', open(sim_vh(a)).read(), re.M)
    if ep and vmem_ports(a, mem_ports(m), '--port-masters').strip() == '4':
        text = re.sub(r'^(sp=\S+\.m_axi_mem_([0-3])):\S+$', lambda x: f'{x.group(1)}:MEM_{ep.group(1)}_{x.group(2)}',
                      text, flags=re.M)
    return text


def xrt_cfg(a):
    # (The kernel's out-of-context synthesis run is <dynamic region's block design>_<compute unit>_0_synth_1, e.g.
    # ulp_foldsim_afu_1_0_synth_1 on the U55C: run.__KERNEL__ reaches only HLS kernels. The hooks are sourced from
    # v++'s own step scripts, so their paths are absolute.)
    x = os.path.join(FLOW, 'xrt')
    props = [('impl_1.STEPS.OPT_DESIGN.TCL.PRE', os.path.join(x, 'pre_opt_hook.tcl')),
             ('impl_1.STEPS.POST_ROUTE_PHYS_OPT_DESIGN.IS_ENABLED', 'true'),
             ('impl_1.STEPS.POST_ROUTE_PHYS_OPT_DESIGN.ARGS.DIRECTIVE', 'AggressiveExplore'),
             ('impl_1.STEPS.POST_ROUTE_PHYS_OPT_DESIGN.TCL.POST', os.path.join(x, 'post_route_phys_opt_hook.tcl')),
             (f'{a.bd}_{a.cu}_0_synth_1.STEPS.SYNTH_DESIGN.ARGS.GLOBAL_RETIMING', 'on')]
    return ('# Generated by foldsim_flow.py xrt-cfg: placement and implementation of a foldsim kernel on an XRT\n'
            '# platform (v++ -l --config <this file>); a fold with --slr-groups: FOLDSIM_FLOORPLAN=<gen>/foldsim_floorplan.tcl\n'
            '[vivado]\n' + ''.join(f'prop=run.{k}={v}\n' for k, v in props))


def lift(a, m):
    units = m.get('lift.units', [])
    top = m.get('design.top')
    steps = m.get('rtl.max_generate_steps')
    if not top:
        sys.exit('lift: no [design] top in the manifest')
    cmd = [a.python, os.path.join(FLOW, 'lift_boundaries.py'), '--srcs', a.srcs, '--top', top,
           '--out', a.out] + [x for u in units for x in ('--unit', u)]
    if steps:
        cmd += ['--max-generate-steps', str(steps)]
    print('+', ' '.join(cmd), file=sys.stderr)
    sys.exit(subprocess.run(cmd).returncode)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('what', choices=('lift', 'kernel-vh', 'afu', 'kernel-srcs', 'cfg', 'floorplan', 'ooc-xdc',
                                     'xrt-cfg'))
    ap.add_argument('--manifest', default='')
    ap.add_argument('--var', action='append', default=[], metavar='VAR=VALUE')
    ap.add_argument('--set', action='append', default=[], metavar='SEC.KEY=JSON', help='override a manifest value')
    ap.add_argument('--srcs')
    ap.add_argument('--out')
    ap.add_argument('--python', default=sys.executable, help='lift: a Python with pyslang')
    ap.add_argument('--gen', help="the generation's directory (foldsim_sim.sv/.vh/.json)")
    ap.add_argument('--rtl-dir', default='', help='the kernel shell RTL (default: rtl/kernel)')
    ap.add_argument('--threaded', default='', help='kernel-srcs: the threaded endpoint snapshot (portfold_gen.sh)')
    ap.add_argument('--afu', default='', help='kernel-srcs: the generated top (default <gen>/foldsim_afu.sv)')
    ap.add_argument('--cache-rows', default='')
    ap.add_argument('--vmem-masters', default='')
    ap.add_argument('--freq', type=int, default=0)
    ap.add_argument('--cu', default='foldsim_afu_1', help='xrt-cfg: the compute unit (link.cfg nk=)')
    ap.add_argument('--bd', default='ulp', help="xrt-cfg: the platform's dynamic region block design (ulp)")
    ap.add_argument('--banner', default=BANNER)
    ap.add_argument('-o', '--output', default='-')
    a = ap.parse_args()
    m = Manifest(a)
    for k in HBM_LANES_KEYS:                         # (refused by name without FOLDSIM_HBM_LANES, whatever the step)
        m.get('platform.' + k)
    if a.what == 'lift':
        if not (a.srcs and a.out):
            ap.error('lift needs --srcs and --out')
        lift(a, m)
    if a.what in ('kernel-vh', 'afu', 'kernel-srcs', 'cfg', 'floorplan') and not a.gen:
        ap.error(f'{a.what} needs --gen')
    text = {'kernel-vh': lambda: kernel_vh(a, m), 'afu': lambda: afu(a, m), 'kernel-srcs': lambda: kernel_srcs(a),
            'cfg': lambda: cfg(a, m), 'floorplan': lambda: floorplan(a, m), 'xrt-cfg': lambda: xrt_cfg(a),
            'ooc-xdc': lambda: 'create_clock -name ap_clk -period %s [get_ports ap_clk]\n'
                               % round(1000 / freq(a, m), 3)}[a.what]()
    if a.output == '-':
        sys.stdout.write(text)
    else:
        os.makedirs(os.path.dirname(os.path.abspath(a.output)), exist_ok=True)
        with open(a.output, 'w') as f:
            f.write(text)


if __name__ == '__main__':
    main()
