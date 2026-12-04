# The foldsim kernel's placement on an XRT (Alveo) platform such as the U55C, run on impl_1 immediately before
# opt_design (v++ --vivado.prop run.impl_1.STEPS.OPT_DESIGN.TCL.PRE=<this file>; foldsim_flow.py xrt-cfg writes the
# option). The platform's dynamic region spans every SLR (pblock_dynamic_region), its share of each SLR a child pblock
# pblock_dynamic_SLR<n>; left alone, the SSI partitioner spreads even a kernel that fits two SLRs over all three, and
# its paths pay the crossings and the distance (routing-only paths of one logic level).
#
# - With a floorplan ($::env(FOLDSIM_FLOORPLAN): foldsim --slr-groups, written to <gen>/foldsim_floorplan.tcl), the
#   floorplan the V80 flow applies (flow/v80/floorplan.tcl): each SLR group, and with --slr-level the simulator level
#   and its environment, assigned to an SLR. A cell assigned to an SLR by name (--slr-region, e.g.
#   foldsim_u55c_slr.json) also goes into that SLR's dynamic pblock, as v++ places a compute unit given `slr=`.
# - Without one, or with groups left to the placer (no --slr-region): the whole kernel is kept in the fewest adjacent
#   SLRs that hold it, from the SLR of the device memory (HBM) up: each resource it uses (LUT, LUTRAM, flip-flops,
#   block RAM, ultra RAM, DSP) within the placement fill of those SLRs' dynamic pblocks (the V80 placement model's:
#   70 % of the logic, 95 % of the RAM and DSP columns, foldsim_v80_slr.json placement.fill). A kernel that needs every
#   SLR is left to the placer (with a critical warning when it is past the whole region's fill in a resource).
# The demand and each SLR's capacity are printed (INFO lines), as the check saw them.
# For a cell that needs a pblock of its own (a nested reconfigurable partition), flow/xrt/child_pblock.tcl places
# it by the rules that keep the shell routable.
#
# The kernel is the instance of $::env(FOLDSIM_KERNEL) (default foldsim_afu: its compute unit <kernel>_<n>).

set fs_xrt_dir [file dirname [file normalize [info script]]]
set fs_kernel [expr {[info exists ::env(FOLDSIM_KERNEL)] && $::env(FOLDSIM_KERNEL) ne "" ? $::env(FOLDSIM_KERNEL) : "foldsim_afu"}]

# The platform's per-SLR dynamic pblocks, in die order: {SLR<n> pblock ...}.
proc fs_xrt_slr_pblocks {} {
  set out {}
  foreach slr [lsort -dictionary [get_property NAME [get_slrs]]] {
    set pb [get_pblocks -quiet pblock_dynamic_$slr]
    if {[llength $pb] == 1} { lappend out $slr $pb }
  }
  return $out
}

# A pblock's sites of each kind: dict lut lutram ff bram uram dsp.
proc fs_xrt_capacity {pb} {
  set slice [llength [get_sites -quiet -of_objects $pb -filter {SITE_TYPE =~ SLICE*}]]
  set slicem [llength [get_sites -quiet -of_objects $pb -filter {SITE_TYPE == SLICEM}]]
  return [dict create lut [expr {8 * $slice}] lutram [expr {8 * $slicem}] ff [expr {16 * $slice}] \
            bram [llength [get_sites -quiet -of_objects $pb -filter {NAME =~ RAMB36_*}]] \
            uram [llength [get_sites -quiet -of_objects $pb -filter {NAME =~ URAM288_*}]] \
            dsp [llength [get_sites -quiet -of_objects $pb -filter {NAME =~ DSP*}]]]
}

# A cell's demand from its utilization report: dict lut lutram ff bram uram dsp.
proc fs_xrt_demand {cell} {
  set rpt [report_utilization -quiet -cells $cell -return_string]
  set d [dict create lut 0 lutram 0 ff 0 bram 0 uram 0 dsp 0]
  foreach {k re} {lut {\|\s*CLB LUTs\*?\s*\|\s*(\d+)} lutram {\|\s*LUT as Memory\s*\|\s*(\d+)}
                  ff {\|\s*CLB Registers\s*\|\s*(\d+)} bram {\|\s*Block RAM Tile\s*\|\s*([\d.]+)}
                  uram {\|\s*URAM\s*\|\s*(\d+)} dsp {\|\s*DSPs\s*\|\s*(\d+)}} {
    if {[regexp $re $rpt -> v]} { dict set d $k $v }
  }
  return $d
}

set fs_kernel_cells [get_cells -quiet -hierarchical -regexp -filter {IS_PRIMITIVE == 0} ".*/${fs_kernel}_\[0-9\]+"]
set fs_slr_pbs [fs_xrt_slr_pblocks]
if {[llength $fs_kernel_cells] == 0} {
  error "foldsim xrt placement: no instance of the kernel $fs_kernel"
}
if {[llength $fs_slr_pbs] == 0} {
  puts "CRITICAL WARNING: foldsim xrt placement: the platform has no per-SLR dynamic pblocks (pblock_dynamic_SLR<n>); placement left to the placer"
  return
}

set fs_pinned 0
if {[info exists ::env(FOLDSIM_FLOORPLAN)] && $::env(FOLDSIM_FLOORPLAN) ne ""} {
  source [file join $fs_xrt_dir .. v80 floorplan.tcl]
  # The cells the floorplan named an SLR into that SLR's dynamic pblock (the most specific assignment wins: a group
  # in its SLR's pblock inside a kernel assigned elsewhere).
  foreach {slr pb} $fs_slr_pbs {
    set c [get_cells -quiet -hierarchical -filter "USER_SLR_ASSIGNMENT == $slr"]
    if {[llength $c]} {
      add_cells_to_pblock $pb $c
      incr fs_pinned [llength $c]
      puts "INFO: foldsim xrt placement: [llength $c] cells of the floorplan in $pb"
    }
  }
}

if {$fs_pinned == 0} {
  set fill [dict create lut 0.70 lutram 0.70 ff 0.70 bram 0.95 uram 0.95 dsp 0.95]
  set slrs {}; set caps {}
  foreach {slr pb} $fs_slr_pbs {
    lappend slrs $slr; lappend caps [fs_xrt_capacity $pb]
    puts "INFO: foldsim xrt placement: $pb holds [lindex $caps end]"
  }
  # The SLR of the device memory: the one with the HBM sites, else the first.
  set mem 0
  set hbm [get_slrs -quiet -of_objects [get_sites -quiet -filter {SITE_TYPE =~ HBM*}]]
  if {[llength $hbm]} { set mem [lsearch $slrs [get_property NAME [lindex $hbm 0]]] }
  if {$mem < 0} { set mem 0 }
  foreach kc $fs_kernel_cells {
    set need [fs_xrt_demand $kc]
    set best {}
    # Windows of adjacent SLRs that hold the memory's SLR, fewest SLRs first; of equal size the most room.
    for {set n 1} {$n < [llength $slrs] && $best eq ""} {incr n} {
      set room -1
      for {set lo [expr {max(0, $mem - $n + 1)}]} {$lo <= $mem && $lo + $n <= [llength $slrs]} {incr lo} {
        set fits 1; set r 0.0
        dict for {k v} $need {
          set have 0.0
          for {set i $lo} {$i < $lo + $n} {incr i} { set have [expr {$have + [dict get [lindex $caps $i] $k]}] }
          if {$v > [dict get $fill $k] * $have} { set fits 0 }
          if {$k eq "lut"} { set r [expr {$have - $v}] }
        }
        if {$fits && $r > $room} { set room $r; set best [lrange $slrs $lo [expr {$lo + $n - 1}]] }
      }
    }
    if {$best eq ""} {
      # The whole region: past its placement fill in a resource, the kernel is unlikely to place or route.
      set over {}
      dict for {k v} $need {
        set have 0.0; foreach c $caps { set have [expr {$have + [dict get $c $k]}] }
        if {$v > [dict get $fill $k] * $have} { lappend over "$k $v of [expr {int($have)}]" }
      }
      if {[llength $over]} {
        puts "CRITICAL WARNING: foldsim xrt placement: $kc past the dynamic region's placement fill: [join $over {, }]"
      }
      puts "INFO: foldsim xrt placement: $kc ($need) needs every SLR; left to the placer"
      continue
    }
    set pb [create_pblock fs_kernel_[string map {/ _} [get_property NAME $kc]]]
    set_property PARENT [get_property PARENT [dict get $fs_slr_pbs [lindex $best 0]]] $pb
    foreach slr $best { resize_pblock $pb -add [get_property GRID_RANGES [dict get $fs_slr_pbs $slr]] }
    add_cells_to_pblock $pb $kc
    puts "INFO: foldsim xrt placement: $kc kept in [join $best ,] ($pb), demand $need"
  }
}
