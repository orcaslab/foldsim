# A pblock of its own for one cell of the kernel on an XRT (Alveo) platform, such as a class copy made a nested
# reconfigurable partition (UG909 nested DFX), with the rules that keep the platform's shell routable. Source it in
# a pre-opt hook, then call
#     fs_xrt_child_pblock <cell> <need> [<SLR>] [<margin>]
# <need> is a dict of the cell's demand (lut lutram ff bram uram dsp). The call returns {<pblock> <range> <SLR>}.
#
# Rules (U55C, 2026-11-27: a one-pass nested Vortex parent that broke them did not route):
# 1. The rectangle is whole clock regions inside ONE SLR's share of the dynamic region (pblock_dynamic_SLR<n>), the
#    smallest that holds <margin> (default 1.5) x <need> in every resource. <SLR> is tried first if given, then the
#    SLRs with the most room.
# 2. It stays clear of the shell's interface columns: every clock-region column that holds a site of the static
#    region (pblock_blp*), and the column next to it. The shell's AXI ports (the host's H2C/C2H, the control path)
#    enter the dynamic region there, and the platform's own ULP logic placed at them (the HBM host path
#    hmss_0/inst/path_4: its interconnect and its SLR-crossing register slices) needs those sites.
# 3. The platform's cells are never taken out of their per-SLR pblocks: v++ pins the HBM host path's register slices
#    one per SLR and the per-SLR resets there, and once the dynamic region is subdivided, a cell in no pblock may be
#    placed in the static region, on pins the shell's locked routing uses (Route 35-341). The new rectangle is carved
#    out of the SLR's pblock instead (the two never share a site).
# 4. Every top-level cell of the dynamic region without a pblock, and with no pblock member below it, goes into the
#    region's pblock (adding a hierarchy would take its members out of their own pblocks).
# 5. It holds no clock region with a hard-IP site of the dynamic region (found by querying the device's sites, not
#    named: on the U55C the HBM interface row of SLR0).
# The new pblock is a child of the dynamic region's pblock: the caller adds the cell and sets its DFX properties
# (CONTAIN_ROUTING, EXCLUDE_PLACEMENT, SNAPPING_MODE) as the flow needs.

proc fs_xrt_cr_capacity {cr} {
  set s [get_sites -quiet -of_objects [get_clock_regions $cr]]
  set nl [llength [filter $s {SITE_TYPE == SLICEL}]]; set nm [llength [filter $s {SITE_TYPE == SLICEM}]]
  return [dict create lut [expr {8 * ($nl + $nm)}] lutram [expr {8 * $nm}] ff [expr {16 * ($nl + $nm)}] \
            bram [llength [filter $s {NAME =~ RAMB36_*}]] uram [llength [filter $s {NAME =~ URAM288_*}]] \
            dsp [llength [filter $s {NAME =~ DSP48E2_*}]]]
}

proc fs_xrt_child_pblock {cell need {first ""} {margin 1.5}} {
  set cell [get_cells $cell]
  # The dynamic region (the reconfigurable ULP) and its pblock.
  set dyn [get_pblocks -quiet pblock_dynamic_region]
  if {$dyn eq ""} { error "fs_xrt_child_pblock: no pblock_dynamic_region" }
  # Rule 2: the static region's clock-region columns, widened by one.
  set shell {}
  foreach pb [get_pblocks -quiet pblock_blp*] {
    foreach cr [get_clock_regions -quiet -of_objects [get_sites -quiet -of_objects $pb -filter {SITE_TYPE =~ SLICE*}]] {
      regexp {X(\d+)Y} $cr -> x
      foreach dx {-1 0 1} { lappend shell [expr {$x + $dx}] }
    }
  }
  set shell [lsort -integer -unique $shell]
  # Rule 5: the clock regions holding hard-IP sites of the dynamic region (every site that is not fabric -- logic,
  # block and ultra RAM, DSP, the SLR crossings, the clock buffers): the platform's own ULP cells may need them (on
  # the U55C the HBM interface, HBM_SNGLBLI and its neighbours in SLR0's lowest row; a child carved there left the
  # platform's hbm_one_stack_intf unplaceable, VPL 30-1093), and a nested partition's rectangle must not hold them.
  set hardcr {}
  set hard [get_sites -quiet -of_objects $dyn -filter {SITE_TYPE !~ SLICE* && SITE_TYPE !~ RAMB* && SITE_TYPE !~ URAM* &&
      SITE_TYPE !~ DSP* && SITE_TYPE !~ LAGUNA* && SITE_TYPE !~ BUFCE* && SITE_TYPE !~ BUFGCE* && SITE_TYPE !~ BUFG_* &&
      SITE_TYPE !~ HARD_SYNC*}]
  foreach t [lsort -unique [get_property SITE_TYPE $hard]] {
    foreach cr [get_clock_regions -quiet -of_objects [filter $hard "SITE_TYPE == $t"]] { dict lappend hardcr $cr $t }
  }
  # Candidate clock regions: whole regions of an SLR's dynamic pblock, outside the shell's columns.
  set cand [dict create]; set room [dict create]
  foreach slrPb [get_pblocks -quiet pblock_dynamic_SLR*] {
    regexp {(SLR\d+)$} $slrPb -> slr
    foreach rg [get_property GRID_RANGES $slrPb] {
      if {![regexp {^CLOCKREGION_X(\d+)Y(\d+):CLOCKREGION_X(\d+)Y(\d+)$} $rg -> x0 y0 x1 y1]} continue
      for {set x $x0} {$x <= $x1} {incr x} { for {set y $y0} {$y <= $y1} {incr y} {
        if {[lsearch -exact $shell $x] >= 0 || [dict exists $hardcr "X${x}Y${y}"]} continue
        set c [fs_xrt_cr_capacity "X${x}Y${y}"]
        dict set cand "$x $y" [list $slr $c]
        dict incr room $slr [dict get $c lut]
      } }
    }
  }
  set slrs [lsort -decreasing -integer -stride 2 -index 1 [dict get $room]]
  set order [lmap {s _} $slrs {set s}]
  if {$first ne ""} { set order [concat [list $first] [lsearch -all -inline -not -exact $order $first]] }
  set xs [lsort -integer -unique [lmap k [dict keys $cand] {lindex $k 0}]]
  set ys [lsort -integer -unique [lmap k [dict keys $cand] {lindex $k 1}]]
  set best ""
  foreach slr $order {
    foreach x0 $xs { foreach x1 $xs { if {$x1 < $x0} continue
    foreach y0 $ys { foreach y1 $ys { if {$y1 < $y0} continue
      set cap [dict create lut 0 lutram 0 ff 0 bram 0 uram 0 dsp 0]; set ok 1
      for {set x $x0} {$x <= $x1 && $ok} {incr x} { for {set y $y0} {$y <= $y1} {incr y} {
        if {![dict exists $cand "$x $y"] || [lindex [dict get $cand "$x $y"] 0] ne $slr} { set ok 0; break }
        dict for {k n} [lindex [dict get $cand "$x $y"] 1] { dict incr cap $k $n }
      } }
      if {!$ok} continue
      dict for {k n} $need { if {[dict get $cap $k] < $margin * $n} { set ok 0 } }
      if {!$ok} continue
      set area [expr {($x1 - $x0 + 1) * ($y1 - $y0 + 1)}]
      if {$best eq "" || $area < $barea} { set best [list $x0 $y0 $x1 $y1]; set barea $area; set bslr $slr }
    } } } }
    if {$best ne ""} break
  }
  if {$best eq ""} { error "fs_xrt_child_pblock: no rectangle of clock regions in one SLR, clear of the shell's columns $shell and the hard-IP clock regions [lsort [dict keys $hardcr]], holds $margin x $need" }
  lassign $best x0 y0 x1 y1
  set range "CLOCKREGION_X${x0}Y${y0}:CLOCKREGION_X${x1}Y${y1}"
  # Rule 3: carved out of the SLR's pblock; its cells stay.
  resize_pblock [get_pblocks pblock_dynamic_$bslr] -remove $range
  set pb [create_pblock fs_child_[string map {/ _} [get_property NAME $cell]]]
  resize_pblock $pb -add $range
  set_property PARENT [get_property NAME $dyn] $pb
  # Rule 4: the dynamic region's top-level cells without a pblock into its pblock.
  # (the dynamic region: the reconfigurable cell the kernel is in)
  set ulp ""; set c $cell
  while {$ulp eq "" && $c ne ""} {
    if {[get_property -quiet HD.RECONFIGURABLE $c] == 1 || [get_property -quiet HD.RECONFIGURABLE_CONTAINER $c] == 1} { set ulp $c }
    set p [get_property PARENT $c]; set c [expr {$p eq "" ? "" : [get_cells -quiet $p]}]
  }
  if {$ulp eq ""} { error "fs_xrt_child_pblock: $cell is not in a reconfigurable cell" }
  # (A cell with a pblock-assigned cell below it is not added: add_cells_to_pblock on a hierarchy takes its members
  # out of their own pblocks -- on the U55C hmss_0, whose host path's SLR slices v++ pins per SLR.)
  set assigned [get_property NAME [get_cells -quiet -of_objects [get_pblocks -quiet]]]
  set k 0
  foreach top [get_cells -quiet [get_property NAME $ulp]/*] {
    if {[get_pblocks -quiet -of_objects $top] ne ""} continue
    set n [get_property NAME $top]
    set below 0
    foreach a $assigned { if {[string first "$n/" $a] == 0} { set below 1; break } }
    if {$below} continue
    add_cells_to_pblock $dyn $top; incr k
  }
  puts "INFO: foldsim xrt child pblock: $pb $range ($bslr), shell columns $shell and hard-IP clock regions [lsort [dict keys $hardcr]] kept clear, need $need x $margin; $k pblock-less cells of $ulp into [get_property NAME $dyn]"
  return [list $pb $range $bslr]
}
