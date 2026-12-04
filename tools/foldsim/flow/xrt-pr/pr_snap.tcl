# pr_snap.tcl: FOLDSCOUT_PR's XRT flow (pr_build.sh), sourced by pr_container.tcl before route_design (idempotent):
# rule 2 of pr_container.tcl's header, the snapped-out interface sites, on the placed design. (Prohibited before
# placement instead, as v++'s hook after opt_design, the sites moved the platform's ulp_ucs clock-throttling logic
# off its place: clk_kernel_01, an unscalable clock, missed by 0.051 ns and v++ refused the bitstream, twice on the
# 8-thread Vortex with the child in SLR0 (VX8A3, VX8F1 11-29); placed first and the few cells on those sites placed
# again, it met timing (VX8B3).)
set FS_PR_DIR [file dirname [info script]]
source [file join $FS_PR_DIR pr_cfg.tcl]
source $OUT/child.tcl
proc pcst {msg} {
  set f [open $::OUT/pr.status a]; puts $f "[clock format [clock seconds] -format {%Y-%m-%d %H:%M:%S}] $msg"; close $f
  puts "FOLDSCOUT_PR: $msg"
}

if {![file exists $OUT/snapped_out.tcl]} {
  # Per pblock (the ULP's and every other pblock holding ULP cells but the child partition's), per site-name
  # prefix of the fabric (SLICE,
  # RAMB*, DSP*, URAM*): the columns and rows of GRID_RANGES, less those of DERIVED_RANGES. A clock-region range is
  # taken site by site.
  proc pc_rects {ranges} {
    set d [dict create]
    foreach r $ranges {
      if {[regexp {^(.+)_X(\d+)Y(\d+):(.+)_X(\d+)Y(\d+)$} $r -> t a b t2 c e] && $t eq $t2 && $t ne "CLOCKREGION"} {
        dict lappend d $t [list $a $b $c $e]
      } elseif {[regexp {^CLOCKREGION_X(\d+)Y(\d+):CLOCKREGION_X(\d+)Y(\d+)$} $r -> x0 y0 x1 y1]} {
        for {set x $x0} {$x <= $x1} {incr x} { for {set y $y0} {$y <= $y1} {incr y} {
          set bb [dict create]
          foreach s [get_sites -quiet -of_objects [get_clock_regions -quiet X${x}Y${y}]] {
            if {![regexp {^(.+)_X(\d+)Y(\d+)$} $s -> t sx sy]} continue
            if {[dict exists $bb $t]} { lassign [dict get $bb $t] a b c e
              dict set bb $t [list [expr {min($a,$sx)}] [expr {min($b,$sy)}] [expr {max($c,$sx)}] [expr {max($e,$sy)}]]
            } else { dict set bb $t [list $sx $sy $sx $sy] }
          }
          dict for {t r4} $bb { dict lappend d $t $r4 }
        } }
      }
    }
    return $d
  }
  set pbs [list $ULP_PB]
  foreach n [get_property NAME [get_pblocks -quiet]] {
    if {$n ne $ULP_PB && $n ne "pblock_foldscout_pr" && [llength [get_cells -quiet -of_objects [get_pblocks $n] -filter "NAME =~ $ULP/*"]]} { lappend pbs $n }
  }
  set out {}
  foreach pb $pbs {
    set p [get_pblocks $pb]
    set dr [pc_rects [get_property DERIVED_RANGES $p]]
    dict for {t rs} [pc_rects [get_property GRID_RANGES $p]] {
      if {![dict exists $dr $t] || ![regexp {^(SLICE|RAMB|DSP|URAM)} $t]} continue
      set drs [dict get $dr $t]
      foreach r $rs { lassign $r a b c e
        for {set x $a} {$x <= $c} {incr x} {
          set cov {}; foreach q $drs { lassign $q qa qb qc qe; if {$qa <= $x && $x <= $qc} { lappend cov $qb $qe } }
          for {set y $b} {$y <= $e} {incr y} {
            set in 0; foreach {lo hi} $cov { if {$lo <= $y && $y <= $hi} { set in 1; break } }
            if {!$in} { lappend out ${t}_X${x}Y${y} }
          }
        }
      }
    }
  }
  # Of those, the sites whose interconnect tile borders an interface tile (INT_INTF*) on its far side. Only the
  # interconnect and interface tiles of the device are looked up (by grid point), not the whole tile grid.
  set alls [get_sites -quiet [lsort -unique $out]]
  set ints [dict create]; set intf [dict create]
  if {[llength $alls]} {
    set it [get_tiles -quiet -filter {TYPE == INT}]
    foreach x [get_property GRID_POINT_X $it] y [get_property GRID_POINT_Y $it] { dict set ints "$x $y" 1 }
    set ft [get_tiles -quiet -filter {TYPE =~ INT_INTF*}]
    foreach x [get_property GRID_POINT_X $ft] y [get_property GRID_POINT_Y $ft] { dict set intf "$x $y" 1 }
  }
  set sites {}
  foreach s $alls {
    set tl [get_tiles -of_objects $s]; set x [get_property GRID_POINT_X $tl]; set y [get_property GRID_POINT_Y $tl]
    foreach d {-1 1} {
      if {[dict exists $ints "[expr {$x + $d}] $y"] && [dict exists $intf "[expr {$x + 2 * $d}] $y"]} { lappend sites [get_property NAME $s]; break }
    }
  }
  set f [open $OUT/snapped_out.tcl w]; puts $f [list set SNAPPED_OUT $sites]; close $f
  pcst "[llength $alls] sites outside the snapped area of [join $pbs {, }], [llength $sites] of them at an interface tile (OUT/snapped_out.tcl)"
}
source $OUT/snapped_out.tcl
set cells [expr {[llength $SNAPPED_OUT] ? [get_cells -quiet -of_objects [get_sites $SNAPPED_OUT] -filter "IS_PRIMITIVE && NAME =~ $ULP/* && NAME !~ $KID/*"] : {}}]
set where [dict create]
foreach c $cells { dict incr where [get_clock_regions -of_objects [get_sites -of_objects $c]] }
if {[llength $cells]} { unplace_cell $cells }
set free [expr {[llength $SNAPPED_OUT] ? [filter [get_sites $SNAPPED_OUT] {IS_USED == 0 && PROHIBIT == 0}] : {}}]
if {[llength $free]} { set_property PROHIBIT 1 $free }
pcst "snapped-out interface sites: [llength $free] more prohibited; [llength $cells] ULP cells there unplaced (by clock region: $where)"
if {[llength $cells]} {
  # Only those cells are placed: every other placed cell's site is fixed for place_design (left free, the placer
  # re-places and re-optimizes the whole design), then released again. (Not the BELs: LUTRAM macro members refuse a
  # BEL fix, Vivado 12-1405.) On a placed, UNROUTED design only: on a routed one place_design drops global clock
  # routing, so a routing resume applies this to routing's input checkpoint (pr_resume.tcl).
  set fx [get_cells -quiet -hier -filter {IS_PRIMITIVE && LOC != "" && !IS_LOC_FIXED}]
  if {[llength $fx] && [catch {set_property IS_LOC_FIXED 1 $fx} e]} { pcst "placement not held ($e)"; set fx {} }
  set rc [catch {place_design -no_bufg_opt -no_psip} e]
  if {[llength $fx]} { set_property IS_LOC_FIXED 0 $fx }
  if {$rc} { pcst "FAIL: place_design of the unplaced cells: $e"; error "pr: snap" }
  set np [llength [get_cells -quiet $cells -filter {LOC == ""}]]
  if {$np} { pcst "FAIL: $np unplaced cells after place_design"; error "pr: snap" }
  pcst "[llength $cells] ULP cells placed again inside the snapped area ([llength $fx] others held in place)"
}
