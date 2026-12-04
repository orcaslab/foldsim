#!/bin/bash
# pr_build.sh: FOLDSCOUT_PR's image flow for an XRT (Alveo) card: a reconfigurable class's backends as a nested
# partition of the platform's dynamic region (UG909 Nested DFX, UltraScale+), built once, nested from the start.
#
#   pr_build.sh --fold DIR --kernel-srcs FILE --link FILE --platform NAME --out DIR [options]
#
#   --fold DIR          foldsim --static --runtime-enables ... --reconfigurable <class> output: foldsim_sim.sv (the
#                       static part), foldsim_sim.json, reconfig.json, regions/<class>/<P>_<v>/ (one region a backend)
#   --kernel-srcs FILE  the kernel's source list (foldsim_flow.py kernel-srcs) of that static part, no region in it;
#                       relative paths are taken from the list's own directory
#   --link FILE         the v++ link config (connectivity: nk=foldsim_afu:1:<cu>, the masters' memories)
#   --platform NAME     the XRT platform (default $FOLDSIM_XRT_PLATFORM)
#   --out DIR           the work dir (made fresh unless --from)
#   --part PART         the platform's part (default: from platforminfo)
#   --ulp CELL          the platform's dynamic region (default level0_i/ulp, the XRT DFX platforms')
#   --freq MHz          the kernel clock asked of v++ (default 300; v++ scales it down if timing misses)
#   --slr SLRn          the SLR tried first for the child partition (default: the one with the most room)
#   --margin X          the child's headroom over the largest backend, each resource (default 1.5)
#   --ip-cache DIR      the synthesized IP cache v++ reuses (--remote_ip_cache; default OUT/.ipcache): the platform's
#                       own IPs (about 140 synthesis runs on the U55C) are the same in every build of the platform, so
#                       a DIR shared by builds synthesizes them once; the kernel's entry is dropped before each link
#   --from opt|place|route   resume an earlier run of this work dir at that implementation step (its step 1 kept)
#
# FOLDSCOUT_PR_VERIF=1 (environment; off by default): also pr_verify every backend's configuration against B0's
# (pr_verify.tcl), a dev-mode check of the flow itself (about an hour on a large design), not a step of a user's build.
#
# Needs v++, vivado and xclbinutil (Vitis settings64.sh) and, for --part's default, platforminfo, on PATH. Steps, each
# with its own start and duration in OUT/build.status (the hooks' details in OUT/pr/pr.status):
#   1. each backend's region synthesized out of context; the child's need, the largest backend's (pr_ooc.tcl)
#   2. the kernel packaged (package_xo.tcl, B0's region in it: B0 = the enable's default) and v++ -l with three
#      Vivado step hooks: before opt_design the class's copy made a child partition of the ULP (pr_opt_pre.tcl),
#      before route_design the ULP's container rules on the placed design (pr_container.tcl, with the snapped-out
#      sites of pr_snap.tcl), before write_bitstream the routed parent's checkpoint, child_<B0>.bit and the
#      child's abstract shell, then the ULP recombined (pr_bit_pre.tcl): v++'s xclbin is the parent, B0 in the child
#   3. every further backend's region against the abstract shell, side by side (pr_region.tcl, a process each)
#   4. the xclbins: bin/pr_parent.xclbin (v++'s) and bin/pr_child_<v>.xclbin for every backend (the parent's with
#      its BITSTREAM the child's partial, its own UUID): XRT's own load (xbutil program, xrt::device::load_xclbin)
#      writes only the child's frames
set -u -o pipefail
FS_PR=$(cd "$(dirname "$0")" && pwd)
die() { echo "pr_build: $*" >&2; exit 1; }
FOLD= KSRC= LINK= OUT= PLATFORM=${FOLDSIM_XRT_PLATFORM:-} PART= ULP=level0_i/ulp FREQ=300 SLR= MARGIN=1.5 FROM= IPC=
while [ $# -gt 0 ]; do
  case $1 in
    --fold) FOLD=$2; shift;; --kernel-srcs) KSRC=$2; shift;; --link) LINK=$2; shift;; --out) OUT=$2; shift;;
    --platform) PLATFORM=$2; shift;; --part) PART=$2; shift;; --ulp) ULP=$2; shift;; --freq) FREQ=$2; shift;;
    --slr) SLR=$2; shift;; --margin) MARGIN=$2; shift;; --ip-cache) IPC=$(mkdir -p $2 && cd $2 && pwd); shift;; --from) FROM=$2; shift;;
    *) die "unknown option $1";;
  esac; shift
done
[ -n "$FOLD" ] && [ -n "$KSRC" ] && [ -n "$LINK" ] && [ -n "$OUT" ] || die "--fold, --kernel-srcs, --link and --out are needed"
[ -n "$PLATFORM" ] || die "no --platform (or FOLDSIM_XRT_PLATFORM)"
case $FROM in ""|opt|place|route) ;; *) die "--from takes opt, place or route";; esac
FOLD=$(cd "$FOLD" && pwd) || die "no fold dir"
[ -f $FOLD/reconfig.json ] && [ -f $FOLD/foldsim_sim.json ] || die "$FOLD is not a --reconfigurable fold (no reconfig.json)"
for t in v++ vivado xclbinutil; do command -v $t > /dev/null || die "$t is not on PATH (Vitis settings64.sh)"; done

# The class, its copy (one instance: one child partition), the backends with B0 (the enable's default) first.
read -r CLS PARAM COPY VALUES < <(python3 - $FOLD/reconfig.json $FOLD/foldsim_sim.json <<'PYEOF'
import json, sys
r = json.load(open(sys.argv[1]))
ins = json.load(open(sys.argv[2]))['foldscout']['inputs']
port = next(i for i in ins if i['name'] == r['port'])
copies = [(c, i) for c, insts in r['copies'].items() for i in insts]
if len(copies) != 1:
    sys.exit(f"pr_build: the class has {len(copies)} copy instances ({', '.join(i for _, i in copies)}): this flow makes one child partition (one copy)")
vals = [x['value'] for x in r['regions']]
b0 = port['default']
print(r['class'], r['param'], copies[0][0], ' '.join(map(str, [b0] + [v for v in vals if v != b0])))
PYEOF
) || exit 1
B0=${VALUES%% *}
CU=$(sed -n 's/^nk=[^:]*:[0-9]*:\([A-Za-z0-9_]*\).*/\1/p' $LINK | head -1)
[ -n "$CU" ] || die "$LINK names no compute unit (nk=<kernel>:1:<cu>)"
if [ -z "$PART" ]; then
  command -v platforminfo > /dev/null || die "no --part and no platforminfo on PATH"
  PART=$(platforminfo -p $PLATFORM -j 2>/dev/null | python3 -c '
import json, sys
d = json.load(sys.stdin)
print(d["hardwarePlatforms"]["reconfigurablePartitions"][0]["hardwarePlatform"]["board"]["part"])') || die "no part of $PLATFORM from platforminfo (give --part)"
fi

mkdir -p $OUT; OUT=$(cd $OUT && pwd); P=$OUT/pr
st() { echo "$(date '+%F %T') $*" >> $OUT/build.status; echo "pr_build: $*"; }
dur() { local s=$(( $(date +%s) - $1 )); printf '%d min %02d s' $((s / 60)) $((s % 60)); }
if [ -z "$FROM" ]; then
  rm -rf $OUT/_x $OUT/bin $OUT/xo $P $OUT/build.status
  mkdir -p $P/hooks $OUT/bin
  # The kernel's list with B0's region after the static part (absolute paths: the list is read from OUT).
  python3 - $KSRC $OUT/kernel_srcs.f $FOLD/regions/$CLS/${PARAM}_$B0/*.sv <<'PYEOF' || exit 1
import os, sys
src, dst, region = sys.argv[1], sys.argv[2], sys.argv[3:]
base = os.path.dirname(os.path.abspath(src))
out, at = [], None
for l in open(src).read().splitlines():
    s = l.strip()
    if not s or s.startswith('#'):
        continue
    inc = s.startswith('+incdir+')
    p = s[8:] if inc else s
    p = p if os.path.isabs(p) else os.path.normpath(os.path.join(base, p))
    if not inc and '/regions/' in p:
        sys.exit(f'pr_build: {src} already names a region ({p}): give the static kernel\'s list')
    out.append(('+incdir+' if inc else '') + p)
    if not inc and os.path.basename(p) == 'foldsim_sim.sv':
        at = len(out)
if at is None:
    sys.exit(f'pr_build: {src} names no foldsim_sim.sv')
open(dst, 'w').write('\n'.join(out[:at] + region + out[at:]) + '\n')
PYEOF
  cp $LINK $OUT/link.cfg
  st "FOLDSCOUT_PR XRT image: class $CLS (copy $COPY), backends $PARAM = $VALUES (B0 $B0), $PLATFORM ($PART), $FREQ MHz"
  # 1
  t=$(date +%s); st "step 1: regions out of context"
  vivado -mode batch -nojournal -log $P/ooc.log -source $FS_PR/pr_ooc.tcl \
    -tclargs $P $PART $COPY "$VALUES" $FOLD/regions/$CLS $PARAM > $P/ooc.out 2>&1
  [ -f $P/need.tcl ] || { st "FAIL: step 1 ($P/ooc.log)"; exit 1; }
  st "step 1 done: $(dur $t) ($(tail -1 $P/pr.status | cut -d' ' -f3-))"
fi
[ -f $P/need.tcl ] || die "$OUT has no step 1 to resume from"
cd $OUT
# 2 (the hooks and their settings, refreshed on a resume too: a hook's registration names this copy)
cp $FS_PR/pr_opt_pre.tcl $FS_PR/pr_child_rect.tcl $FS_PR/pr_container.tcl $FS_PR/pr_snap.tcl $FS_PR/pr_bit_pre.tcl $P/hooks/
{ echo "set OUT $P"; echo "set COPY $COPY"; echo "set ULP $ULP"; echo "set B0 $B0"; echo "set SLR {$SLR}"
  echo "set MARGIN $MARGIN"; } > $P/hooks/pr_cfg.tcl
H="run.impl_1.STEPS"
VPP=(--vivado.prop $H.OPT_DESIGN.TCL.PRE=$P/hooks/pr_opt_pre.tcl
     --vivado.prop $H.ROUTE_DESIGN.TCL.PRE=$P/hooks/pr_container.tcl --vivado.prop $H.WRITE_BITSTREAM.TCL.PRE=$P/hooks/pr_bit_pre.tcl)
t=$(date +%s)
if [ -z "$FROM" ]; then
  st "step 2: package_xo"
  vivado -mode batch -nojournal -log package.log -source $FS_PR/package_xo.tcl -tclargs kernel_srcs.f . $PART \
    > package.out 2>&1 || { st "FAIL: package_xo ($OUT/package.log)"; exit 1; }
  # The kernel's out-of-context synthesis flattens the hierarchy fully (cells marked keep_hierarchy, the class's copy
  # among them, stay hierarchies). With Vivado's default "rebuilt", synthesis rebuilds generated modules with ports
  # named after the parent's nets; a bus port whose name needs an EDIF rename (a leading '_', as CIRCT's
  # instance-result wires have) and is long enough to be shortened is written to the EDIF under one name in the
  # cell's interface and others at its uses, and link_design refuses it (EDIF 20-85, Vivado 2024.2).
  VPP+=(--vivado.prop run.ulp_${CU}_0_synth_1.STEPS.SYNTH_DESIGN.ARGS.FLATTEN_HIERARCHY=full)
  # (The IP cache is keyed on the IP, not on the run's synthesis options: an earlier link's kernel netlist would be
  # reused without them, so the kernel's entries are dropped.)
  mkdir -p ${IPC:=$OUT/.ipcache}; IPC=$(cd $IPC && pwd)
  for x in $(grep -rl --include='*.xci' "$(sed -n 's/^nk=\([A-Za-z0-9_]*\):.*/\1/p' $OUT/link.cfg | head -1)" $IPC 2>/dev/null); do rm -rf "$(dirname "$x")"; done
  VPP+=(--remote_ip_cache $IPC)
  st "step 2: v++ link with the hooks"
else
  I=$OUT/_x/link/vivado/vpl/prj/prj.runs/impl_1
  if [ $FROM = route ]; then
    # (the route-time hook applied to routing's input checkpoint: see pr_resume.tcl)
    D=$(ls -t $I/level0_wrapper_physopt.dcp $I/level0_wrapper_placed.dcp 2>/dev/null | head -1)
    [ -n "$D" ] || { st "FAIL: --from route: no placed checkpoint in $I"; exit 1; }
    vivado -mode batch -nojournal -log $P/resume.log -source $FS_PR/pr_resume.tcl -tclargs $D $P/hooks/pr_container.tcl \
      > $P/resume.out 2>&1 || { st "FAIL: the route-time hook on $(basename $D) ($P/resume.log)"; exit 1; }
    st "route-time hook applied to $(basename $D): $(dur $t)"
  fi
  VPP+=(--from_step vpl.impl.${FROM}_design)
  st "step 2: v++ link resumed at ${FROM}_design"
fi
v++ -l -t hw --platform $PLATFORM --kernel_frequency $FREQ --config link.cfg --save-temps \
  --vivado.synth.jobs 4 --vivado.impl.jobs 2 --vivado.param general.maxThreads=8 "${VPP[@]}" \
  -o bin/pr_parent.xclbin foldsim_afu.xo > link.out 2>&1
rc=$?
[ $rc = 0 ] && [ -f bin/pr_parent.xclbin ] || { st "FAIL: step 2: v++ rc $rc ($OUT/link.out, $P/pr.status)"; exit 1; }
for f in top_b$B0.dcp child_$B0.bit abs_child.dcp child.tcl; do [ -f $P/$f ] || { st "FAIL: step 2: no pr/$f ($P/pr.status)"; exit 1; }; done
# The kernel clock as achieved (v++'s scaling message has the unrounded value; else the xclbin's DATA clock).
CLK=$(grep -m1 -oE 'aclk_kernel_00 has an original frequency equal to [0-9.]+ MHz. The frequency has been automatically changed to [0-9.]+' link.out | grep -oE '[0-9.]+$')
[ -n "$CLK" ] || CLK=$(xclbinutil --info -i bin/pr_parent.xclbin 2>/dev/null | grep -A3 'Name: *DATA_CLK' | grep -m1 -oE 'Frequency: *[0-9.]+' | grep -oE '[0-9.]+$')
st "step 2 done: the parent, nested, built once: $(dur $t); kernel clock ${CLK:-?} MHz (asked $FREQ)"
# 3
KID=$(sed -n 's/^set KID //p' $P/child.tcl)
t=$(date +%s); st "step 3: regions ${VALUES#* } against the abstract shell, side by side"
for v in ${VALUES#* }; do
  mkdir -p $P/r$v
  ( cd $P/r$v && t0=$(date +%s)
    vivado -mode batch -nojournal -log region.log -source $FS_PR/pr_region.tcl \
      -tclargs $P/abs_child.dcp $P/rm_$v.dcp $KID $P/r$v $v > region.out 2>&1
    echo "$(( $(date +%s) - t0 ))" > seconds ) &
done
wait
for v in ${VALUES#* }; do
  grep -q 'REGION OK' $P/r$v/region.status 2>/dev/null || { st "FAIL: step 3: region $v ($P/r$v/region.log)"; exit 1; }
  ln -sf r$v/child_$v.bit $P/child_$v.bit
  s=$(cat $P/r$v/seconds); st "region $v: $((s / 60)) min $(printf %02d $((s % 60))) s; $(grep 'configuration' $P/r$v/region.status | tail -1 | cut -d' ' -f3- | tr -s ' ')"
done
st "step 3 done: $(dur $t)"
if [ "${FOLDSCOUT_PR_VERIF:-0}" = 1 ]; then
  t=$(date +%s)
  vivado -mode batch -nojournal -log $P/verify.log -source $FS_PR/pr_verify.tcl -tclargs $P $KID $B0 "${VALUES#* }" > $P/verify.out 2>&1
  n=$(grep -ci 'are compatible' $P/pr_verify.log 2>/dev/null); st "pr_verify: ${n:-0} of $(echo ${VALUES#* } | wc -w) configurations compatible with $B0 ($(dur $t))"
  [ "${n:-0}" = $(echo ${VALUES#* } | wc -w) ] || { st "FAIL: pr_verify ($P/verify.log)"; exit 1; }
fi
# 4
for v in $VALUES; do
  xclbinutil --input bin/pr_parent.xclbin --replace-section BITSTREAM:RAW:$P/child_$v.bit --output bin/pr_child_$v.xclbin \
    --force >> $P/xclbin.log 2>&1 || { st "FAIL: child xclbin $v ($P/xclbin.log)"; exit 1; }
done
uu() { xclbinutil --info -i $1 2>/dev/null | grep -m1 'UUID (xclbin)' | awk '{print $3}'; }
U=$(for x in bin/pr_parent.xclbin bin/pr_child_*.xclbin; do uu $x; done)
[ $(echo "$U" | sort -u | wc -l) = $(echo "$U" | wc -l) ] || { st "FAIL: xclbins share a UUID"; exit 1; }
st "PR OK: bin/pr_parent.xclbin (B0 $B0), $(cd bin && ls pr_child_*.xclbin | tr '\n' ' ')"
