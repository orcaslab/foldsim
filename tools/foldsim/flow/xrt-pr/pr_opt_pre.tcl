# pr_opt_pre.tcl: FOLDSCOUT_PR's XRT flow (pr_build.sh), v++'s implementation hook before opt_design
# (--vivado.prop run.impl_1.STEPS.OPT_DESIGN.TCL.PRE). The reconfigurable class's copy is made a child partition of
# the platform's dynamic region (the ULP) BEFORE the design is implemented, so that the parent is implemented once,
# nested from the start (UG909 Nested DFX on UltraScale+). link_design has put the platform's routed, locked shell
# and the ULP's synthesized netlist together, the ULP unplaced:
#   1. the child's rectangle of clock regions (pr_child_rect.tcl), holding MARGIN x the largest backend in every
#      resource (OUT/need.tcl, pr_ooc.tcl), in one SLR of the ULP's pblock: SLR (pr_cfg.tcl) first if given, else
#      the SLRs with the most room first (the choice among the rectangles that fit: pr_child_rect.tcl). Candidate clock regions are whole regions of the ULP's pblock and
#      a. none that a static pblock (one holding no ULP cell) reaches: the shell's locked routing and interfaces;
#      b. none in a clock-region column holding a static pblock's slices, or next to one: the shell's AXI ports
#         enter the dynamic region there and the platform's own ULP logic placed at them needs those sites (the
#         HBM host path's interconnect and SLR-crossing register slices: a child there did not route, VX1 11-27);
#      c. none holding a site of hard IP (any site type but the fabric's), found from the device's sites: the
#         platform's ULP places hard blocks there (the U55C's HBM interfaces in SLR0's lowest row: a child over them
#         left hmss_0's HBM_SNGLBLI unplaceable, VX8 11-27);
#   2. the ULP's netlist written out (its module, the copy in it a hierarchy), the ULP a black box again (the
#      platform shell's own state: implemented, locked), and the ULP subdivided with that module (pr_subdivide);
#   3. the child's clock regions carved out of its SLR's per-SLR pblock (the platform's cells keep their per-SLR
#      pblocks: freed, they would be placed in the static region on pins the shell's locked routing uses); the ULP's
#      top-level cells without a pblock put in the ULP's (adding a hierarchy takes its members out of their own
#      pblocks, so those are put back), and only then the child cell in its own pblock (CONTAIN_ROUTING,
#      EXCLUDE_PLACEMENT, SNAPPING_MODE), checked.
# v++ then runs opt/place/route once, over the ULP's logic and the child (backend B0, from v++'s own synthesis).
# Settings: pr_cfg.tcl beside this file (OUT, COPY, ULP, B0, SLR, MARGIN).
set FS_PR_DIR [file dirname [info script]]
source [file join $FS_PR_DIR pr_cfg.tcl]
source [file join $FS_PR_DIR pr_child_rect.tcl]
proc pst {msg} {
  puts "FOLDSCOUT_PR: $msg"
  set f [open $::OUT/pr.status a]; puts $f "[clock format [clock seconds] -format {%Y-%m-%d %H:%M:%S}] $msg"; close $f
}
source $OUT/need.tcl
set kids [get_cells -hier -filter "REF_NAME =~ *$COPY || ORIG_REF_NAME =~ *$COPY"]
if {[llength $kids] != 1} { pst "FAIL: [llength $kids] cells of $COPY (one copy instance is one child partition)"; error "pr: copy cell" }
set KID [get_property NAME [lindex $kids 0]]
if {[string first "$ULP/" $KID] != 0} { pst "FAIL: $KID is not in $ULP"; error "pr: copy cell" }
set ulpPb [get_pblocks -quiet -of_objects [get_cells $ULP]]
# (Once subdivided -- a resumed or re-run hook -- the ULP cell itself is in no pblock: its pblock is then the top-level
# one that holds its cells.)
if {$ulpPb eq ""} {
  set names [get_property NAME [get_pblocks -quiet]]
  set ulpPb {}
  foreach n $names {
    set pb [get_pblocks $n]
    if {[lsearch -exact $names [get_property PARENT $pb]] < 0 &&
        [llength [get_cells -quiet -of_objects $pb -filter "NAME =~ $ULP/*"]]} { lappend ulpPb $n }
  }
}
if {[llength $ulpPb] != 1} { pst "FAIL: no one pblock of $ULP ($ulpPb)"; error "pr: ULP pblock" }
set ULP_PB [get_property NAME [get_pblocks $ulpPb]]
set ulpPb [get_pblocks $ULP_PB]
pst "implementation hook: child cell $KID (in $ULP, pblock $ULP_PB)"

# 1. Candidates (computed first: the pblock objects are looked up again after the subdivision)
proc crname {x y} { return "X${x}Y${y}" }
set cand [dict create]
foreach rg [get_property GRID_RANGES $ulpPb] {
  if {![regexp {^CLOCKREGION_X(\d+)Y(\d+):CLOCKREGION_X(\d+)Y(\d+)$} $rg -> x0 y0 x1 y1]} continue
  for {set x $x0} {$x <= $x1} {incr x} { for {set y $y0} {$y <= $y1} {incr y} { dict set cand "$x $y" {} } }
}
# a, b
set staticx {}
foreach pb [get_pblocks -quiet] {
  if {[get_property NAME $pb] eq $ULP_PB || [get_property PARENT $pb] eq $ULP_PB} continue
  if {[llength [get_cells -quiet -of_objects $pb -filter "NAME =~ $ULP/*"]]} continue
  foreach cr [get_clock_regions -quiet -of_objects [get_sites -quiet -of_objects $pb]] {
    if {[regexp {X(\d+)Y(\d+)} $cr -> x y] && [dict exists $cand "$x $y"]} { dict unset cand "$x $y" }
  }
  foreach cr [get_clock_regions -quiet -of_objects [get_sites -quiet -of_objects $pb -filter {SITE_TYPE =~ SLICE*}]] {
    if {[regexp {X(\d+)Y} $cr -> x]} { foreach dx {-1 0 1} { lappend staticx [expr {$x + $dx}] } }
  }
}
set staticx [lsort -integer -unique $staticx]
dict for {k _} $cand { if {[lsearch -exact $staticx [lindex $k 0]] >= 0} { dict unset cand $k } }
pst "clock-region columns of the static region and next to it left out: $staticx"
# c
set fabric {SLICEL SLICEM RAMB181 RAMBFIFO18 RAMBFIFO36 DSP48E2 URAM288 BUFCE_LEAF BUFCE_ROW BUFCE_ROW_FSR HARD_SYNC LAGUNA}
set hard {}
dict for {k _} $cand {
  set ts [lsort -unique [get_property SITE_TYPE [get_sites -quiet -of_objects [get_clock_regions [crname {*}$k]]]]]
  set h [lmap t $ts { if {[lsearch -exact $fabric $t] < 0} { set t } else continue }]
  if {[llength $h]} { dict unset cand $k; lappend hard [crname {*}$k] }
}
pst "clock regions with hard-IP sites left out: $hard"
set room [dict create]
dict for {k _} $cand {
  set cr [get_clock_regions [crname {*}$k]]
  set s [get_sites -of_objects $cr]
  set nl [llength [filter $s {SITE_TYPE == SLICEL}]]; set nm [llength [filter $s {SITE_TYPE == SLICEM}]]
  set cap [dict create lut [expr {8 * ($nl + $nm)}] lutram [expr {8 * $nm}] ff [expr {16 * ($nl + $nm)}] \
    bram [llength [filter $s {NAME =~ RAMB36_*}]] uram [llength [filter $s {NAME =~ URAM288_*}]] \
    dsp [llength [filter $s {NAME =~ DSP48E2_*}]]]
  set slr [get_property NAME [get_slrs -of_objects $cr]]
  dict set cand $k [dict create slr $slr cap $cap sll [expr {[llength [filter $s {SITE_TYPE == LAGUNA}]] > 0}]]
  dict incr room $slr [dict get $cap lut]
}
set slrs [lmap p [lsort -integer -decreasing -index 0 [lmap {s n} $room { list $n $s }]] { lindex $p 1 }]
if {$SLR ne ""} { set slrs [concat [list $SLR] [lsearch -all -inline -not -exact $slrs $SLR]] }
set best [fs_pr_child_rect $cand $NEED $MARGIN $slrs]
if {$best eq ""} { pst "FAIL: no rectangle of clock regions in $ULP_PB holds $MARGIN x $NEED"; error "pr: child pblock" }
lassign $best x0 y0 x1 y1 bslr
set CHILD_RANGE "CLOCKREGION_[crname $x0 $y0]:CLOCKREGION_[crname $x1 $y1]"
pst "child pblock $CHILD_RANGE ($bslr; SLRs tried $slrs): capacity [fs_pr_rect_cap $cand $x0 $y0 $x1 $y1]; need $NEED"
if {[info exists PLAN_ONLY] && $PLAN_ONLY} return

# 2. (pr_subdivide takes only an implemented design: the ULP is made a black box again -- the state the platform's
#    locked shell is in, every static net routed -- the rest locked, and the ULP's module loaded back subdivided.)
write_checkpoint -force -cell $ULP $OUT/ulp_rm.dcp
update_design -cell $ULP -black_box
lock_design -level routing
pr_subdivide -cell $ULP -subcells [list $KID] $OUT/ulp_rm.dcp
file delete $OUT/ulp_rm.dcp
pst "subdivided: $KID a partition in $ULP"
pst "pblocks: [join [lmap n [get_property NAME [get_pblocks -quiet]] { set _ "$n<[get_property PARENT [get_pblocks $n]]>[llength [get_cells -quiet -of_objects [get_pblocks $n] -filter "NAME =~ $ULP/*"]]" }] { }]"

# 3. (Every other pblock holding ULP cells -- the platform's per-SLR pblocks -- that shares a clock region with the
#    child's rectangle: its clock regions found from its sites. A per-SLR pblock may hold a few sites of the next SLR
#    -- the Laguna columns at the SLR boundary --, so it is not picked by SLR; nor by PARENT, which v++'s
#    implementation run reported for pblock_dynamic_SLR2 only (VX8N0, VX8B 11-28: nothing carved in SLR0).)
set childcrs {}
for {set x $x0} {$x <= $x1} {incr x} { for {set y $y0} {$y <= $y1} {incr y} { lappend childcrs [crname $x $y] } }
foreach n [get_property NAME [get_pblocks -quiet]] {
  set pb [get_pblocks $n]
  if {$n eq $ULP_PB || $n eq "pblock_foldscout_pr" || ![llength [get_cells -quiet -of_objects $pb -filter "NAME =~ $ULP/*"]]} continue
  set crs [get_property NAME [get_clock_regions -quiet -of_objects [get_sites -quiet -of_objects $pb]]]
  if {![llength [lmap c $childcrs { if {$c in $crs} { set c } else continue }]]} continue
  resize_pblock $pb -remove $CHILD_RANGE
  pst "carved $CHILD_RANGE out of $n ([llength [get_cells -quiet -of_objects $pb]] cells kept)"
}
# The platform's other pblocks of ULP cells (its per-SLR pblocks) nested in the ULP's pblock: inside v++'s run
# pblock_dynamic_SLR0/1 have PARENT ROOT at this point (pblock_dynamic_SLR2 the ULP's), and route_design's
# hierarchical-DFX check then took pblock_dynamic_SLR0 for the ULP's container (HPR 18-5239 on constant routing at the
# shell's interface, every 11-28 build that routed inside its v++ run).
foreach n [get_property NAME [get_pblocks -quiet]] {
  set pb [get_pblocks $n]
  if {$n eq $ULP_PB || [get_property PARENT $pb] eq $ULP_PB} continue
  if {![llength [get_cells -quiet -of_objects $pb -filter "NAME =~ $ULP/*"]]} continue
  set_property PARENT $ULP_PB $pb
  pst "$n (PARENT [get_property PARENT $pb] now) nested in $ULP_PB"
}
set before [dict create]
foreach pb [get_pblocks -quiet] {
  if {[get_property NAME $pb] eq $ULP_PB} continue
  set m [get_property NAME [get_cells -quiet -of_objects $pb]]
  if {[llength $m]} { dict set before [get_property NAME $pb] $m }
}
set tops {}
foreach c [get_cells -quiet $ULP/*] { if {[get_pblocks -quiet -of_objects $c] eq ""} { lappend tops [get_property NAME $c] } }
if {[llength $tops]} { add_cells_to_pblock [get_pblocks $ULP_PB] [get_cells $tops] }
set back 0
dict for {pb m} $before {
  set again {}
  foreach a $m { foreach t $tops { if {[string first "$t/" $a] == 0} { lappend again $a; break } } }
  if {[llength $again]} { add_cells_to_pblock [get_pblocks $pb] [get_cells $again]; incr back [llength $again] }
}
pst "[llength $tops] top-level ULP cells without a pblock put in $ULP_PB; $back members below them put back in their own pblocks"
create_pblock pblock_foldscout_pr
resize_pblock [get_pblocks pblock_foldscout_pr] -add $CHILD_RANGE
set_property PARENT $ULP_PB [get_pblocks pblock_foldscout_pr]
add_cells_to_pblock [get_pblocks pblock_foldscout_pr] [get_cells $KID]
set_property SNAPPING_MODE ON [get_pblocks pblock_foldscout_pr]
set_property CONTAIN_ROUTING 1 [get_pblocks pblock_foldscout_pr]
set_property EXCLUDE_PLACEMENT 1 [get_pblocks pblock_foldscout_pr]
set kpb [get_pblocks -quiet -of_objects [get_cells $KID]]
if {$kpb ne "pblock_foldscout_pr"} { pst "FAIL: $KID in pblock {$kpb}"; error "pr: child pblock" }
pst "child $KID in pblock_foldscout_pr $CHILD_RANGE"
set f [open $OUT/child.tcl w]
puts $f [list set KID $KID]; puts $f [list set CHILD_RANGE $CHILD_RANGE]; puts $f [list set ULP_PB $ULP_PB]
close $f
