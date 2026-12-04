# pr_container.tcl: FOLDSCOUT_PR's XRT flow (pr_build.sh), v++'s hook before route_design (idempotent;
# pr_resume.tcl applies it to a resumed route's checkpoint). Two container rules that route_design's hierarchical-DFX checks enforce on the ULP once it is
# subdivided (pr_opt_pre.tcl):
# 1. The ULP's partition-pin proxies (primitives directly under the ULP: the HD_PR_Connection_* LUT1s Vivado makes
#    for the ULP's ports) belong to the ULP's own pblock. Vivado puts them into a per-SLR child pblock of it, which
#    then counts as the ULP's container: the ULP's routing outside it is refused ([Constraints 18-5239], VX1 11-27).
#    Placement is kept: the per-SLR pblocks lie inside the ULP's. Applied before routing, on the placed design (the
#    11-27 builds that routed): moved before placement (v++'s hook after opt_design), the proxies and constant
#    sources went into the ULP's pblock and route_design still refused the same container (VX8NA, VX8NI 11-28).
# 2. The ULP's cells stay inside their pblocks' SNAPPED area (DERIVED_RANGES). A platform pblock's GRID_RANGES may
#    name sites that snapping leaves out: a slice column whose interconnect tile borders a non-fabric interface tile
#    (INT_INTF*: an I/O or hard-block column's, static), e.g. the U55C's SLICE_X117 next to the I/O column. The
#    placer may use them, and a constant tie there is outside the container ([Constraints 18-5229] HPR Routing
#    Violation 11, VX8 11-27). Those sites are prohibited; ULP cells already placed there (a resumed, placed design)
#    are unplaced and placed again, every other cell held. The sites are found once (OUT/snapped_out.tcl) and
#    reused at the next call: after opt_design they are prohibited before placement, so before routing only the
#    cells on them are looked up.
# (The other snapped-out sites, the slice columns at the SLR-crossing Laguna columns in an SLR's edge rows, hold the
# platform's SLR-crossing registers and pass the check: they stay.)
set FS_PR_DIR [file dirname [info script]]
source [file join $FS_PR_DIR pr_cfg.tcl]
source $OUT/child.tcl
proc pcst {msg} {
  set f [open $::OUT/pr.status a]; puts $f "[clock format [clock seconds] -format {%Y-%m-%d %H:%M:%S}] $msg"; close $f
  puts "FOLDSCOUT_PR: $msg"
}
# 1 (and the constant sources: a GND/VCC primitive of the ULP outside the child, in a per-SLR pblock, makes that
#    pblock the container of the ULP's power or ground net the same way: level0_i/ulp/foldsim_afu_1/VCC_3 in
#    pblock_dynamic_SLR0, VX8NA 11-28 15:09, HPR 18-5239 with the proxies already moved)
set mv {}; set nc 0
foreach c [concat [get_cells -quiet $ULP/* -filter {IS_PRIMITIVE}] \
             [get_cells -quiet -hier -filter "IS_PRIMITIVE && (REF_NAME == GND || REF_NAME == VCC) && NAME =~ $ULP/* && NAME !~ $KID/*"]] {
  set pb [get_pblocks -quiet -of_objects $c]
  if {$pb ne "" && [get_property NAME $pb] ne $ULP_PB && [lsearch -exact $mv $c] < 0} {
    lappend mv $c
    if {[get_property REF_NAME $c] in {GND VCC}} { incr nc }
  }
}
if {[llength $mv]} { add_cells_to_pblock [get_pblocks $ULP_PB] $mv }
pcst "[expr {[llength $mv] - $nc}] partition-pin proxies and $nc constant sources of $ULP put in $ULP_PB"

# 2 (pr_snap.tcl)
source [file join $FS_PR_DIR pr_snap.tcl]
