# pr_child_rect.tcl: the child partition's rectangle of clock regions (FOLDSCOUT_PR's XRT flow, pr_opt_pre.tcl).
# Plain Tcl, no Vivado command: pr_opt_pre.tcl finds the candidate clock regions on the device and calls
#     fs_pr_child_rect <cand> <need> <margin> <slrs>
# <cand>: a dict "x y" -> {slr <SLR> cap {lut .. lutram .. ff .. bram .. uram .. dsp ..} sll 0|1} of the clock
# regions the child may take (whole regions of the dynamic region, none a static pblock reaches, none at the shell's
# interface columns, none holding hard IP; sll 1: it holds SLR-crossing sites, LAGUNA); <need>: the largest
# backend's demand, in the same keys; <margin>: the headroom (each resource of the rectangle >= margin x need);
# <slrs>: the SLRs in the order they are tried.
# Returns {x0 y0 x1 y1 SLR} of the first SLR that has a rectangle holding margin x need, or "" if none has.
#
# Of the rectangles that fit in an SLR the choice is, in order:
# 1. one whose removal leaves the SLR's other candidate clock regions connected (side by side): with
#    EXCLUDE_PLACEMENT the child's rectangle takes its sites from the static design, and a rectangle across the
#    SLR (a one-column strip over all of its rows: VX1's X2Y4:X2Y7, 2026-11-27) cuts the rest of the SLR's logic
#    in two, every net between the parts routed around or through it;
# 2. the fewest clock regions with SLR-crossing sites: the SLR's edge rows hold the Laguna registers every net to
#    the next SLR crosses at, and EXCLUDE_PLACEMENT takes them from the static design in the rectangle's columns
#    (VX1's strip took both edge rows of its column);
# 3. the fewest clock regions (the least taken from the static design);
# 4. the shortest exposed boundary: the fewest sides it shares with the SLR's other candidate regions (a rectangle
#    against the region's edge or a corner leaves the static logic one block);
# 5. the shorter longest side (the squarer), then the lowest x0, then y0 (a fixed order).

proc fs_pr_rect_cap {cand x0 y0 x1 y1} {
  set cap [dict create lut 0 lutram 0 ff 0 bram 0 uram 0 dsp 0]
  for {set x $x0} {$x <= $x1} {incr x} {
    for {set y $y0} {$y <= $y1} {incr y} {
      dict for {k n} [dict get $cand "$x $y" cap] { dict incr cap $k $n }
    }
  }
  return $cap
}

proc fs_pr_rect_sll {cand x0 y0 x1 y1} {
  set n 0
  for {set x $x0} {$x <= $x1} {incr x} {
    for {set y $y0} {$y <= $y1} {incr y} {
      if {[dict exists $cand "$x $y" sll] && [dict get $cand "$x $y" sll]} { incr n }
    }
  }
  return $n
}

proc fs_pr_rect_in {cand x0 y0 x1 y1 slr} {
  for {set x $x0} {$x <= $x1} {incr x} {
    for {set y $y0} {$y <= $y1} {incr y} {
      if {![dict exists $cand "$x $y"] || [dict get $cand "$x $y" slr] ne $slr} { return 0 }
    }
  }
  return 1
}

proc fs_pr_fits {cap need margin} {
  dict for {k n} $need {
    if {[dict exists $cap $k] ? [dict get $cap $k] < $margin * $n : $n > 0} { return 0 }
  }
  return 1
}

# The SLR's candidate regions outside the rectangle: are they one connected set (4-neighbours)? And how many sides
# does the rectangle share with them?
proc fs_pr_rest {cand x0 y0 x1 y1 slr} {
  set rest {}
  dict for {k v} $cand {
    lassign $k x y
    if {[dict get $v slr] ne $slr} continue
    if {$x >= $x0 && $x <= $x1 && $y >= $y0 && $y <= $y1} continue
    lappend rest $k
  }
  set exposed 0
  foreach k $rest {
    lassign $k x y
    foreach {dx dy} {1 0 -1 0 0 1 0 -1} {
      set nx [expr {$x + $dx}]; set ny [expr {$y + $dy}]
      if {$nx >= $x0 && $nx <= $x1 && $ny >= $y0 && $ny <= $y1} { incr exposed }
    }
  }
  if {[llength $rest] == 0} { return [list 1 $exposed] }
  set seen [dict create [lindex $rest 0] 1]; set todo [list [lindex $rest 0]]
  set inrest [dict create]; foreach k $rest { dict set inrest $k 1 }
  while {[llength $todo]} {
    set k [lindex $todo end]; set todo [lrange $todo 0 end-1]
    lassign $k x y
    foreach {dx dy} {1 0 -1 0 0 1 0 -1} {
      set n "[expr {$x + $dx}] [expr {$y + $dy}]"
      if {[dict exists $inrest $n] && ![dict exists $seen $n]} { dict set seen $n 1; lappend todo $n }
    }
  }
  return [list [expr {[dict size $seen] == [llength $rest]}] $exposed]
}

proc fs_pr_child_rect {cand need margin slrs} {
  set xs [lsort -integer -unique [lmap k [dict keys $cand] { lindex $k 0 }]]
  set ys [lsort -integer -unique [lmap k [dict keys $cand] { lindex $k 1 }]]
  foreach slr $slrs {
    set best ""
    foreach x0 $xs { foreach x1 $xs { if {$x1 < $x0} continue
      foreach y0 $ys { foreach y1 $ys { if {$y1 < $y0} continue
        if {![fs_pr_rect_in $cand $x0 $y0 $x1 $y1 $slr]} continue
        if {![fs_pr_fits [fs_pr_rect_cap $cand $x0 $y0 $x1 $y1] $need $margin]} continue
        lassign [fs_pr_rest $cand $x0 $y0 $x1 $y1 $slr] whole exposed
        set area [expr {($x1 - $x0 + 1) * ($y1 - $y0 + 1)}]
        set side [expr {max($x1 - $x0, $y1 - $y0) + 1}]
        set key [list [expr {!$whole}] [fs_pr_rect_sll $cand $x0 $y0 $x1 $y1] $area $exposed $side $x0 $y0]
        if {$best eq "" || [fs_pr_key_less $key $bkey]} { set best [list $x0 $y0 $x1 $y1 $slr]; set bkey $key }
      } }
    } }
    if {$best ne ""} { return $best }
  }
  return ""
}

proc fs_pr_key_less {a b} {
  foreach p $a q $b { if {$p < $q} { return 1 }; if {$p > $q} { return 0 } }
  return 0
}
