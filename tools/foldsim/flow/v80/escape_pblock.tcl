# escape_pblock.tcl: a place_design pre-step (sourced on the opt checkpoint, before placement). Puts the kernel's leaf
# cells that sit OUTSIDE every fs_pblock_SLR<n> (floorplan.tcl with FOLDSIM_SLR_PBLOCKS=1) but whose logic belongs to
# one SLR group into that group's pblock, by connectivity. No netlist change.
# Why: the AFU is synthesized with -flatten_hierarchy rebuilt, which moves boundary logic across instance boundaries.
# In a 16-SM image the simulator's vmem room compares/ANDs (vm<k>_free = vmem_on ? free : 0, then > 11, ANDed into
# the frame terms of foldsim_slr0) were rebuilt into inst/ctrl, which the floorplan does not assign, and 97 of them
# were placed in SLR0 while every load and every free register sat in SLR2: four SLR crossings in one combinational
# path (-3.148 ns at 9.524 ns). The floorplan assigns hierarchies, so such cells escape it.
# Rule (generic, any RTL): for each unassigned leaf under FS_ESCAPE_ROOT (default the V80 image's kernel instance),
# count the fs pblock of every leaf on its signal nets of fan-out <= 64; when at least a third of those neighbours
# are assigned and >= 2/3 of the assigned ones (at least 2, or the only one of a cell with <= 2 neighbours) are in one
# fs pblock, the cell joins it. Up to 8 passes, so chains of escaped cells (a compare carry chain) fill in from their
# assigned ends. A proc: a caller's variables are left alone.
proc esc_pb_of {c} {
  global esc_pb
  set parts [split $c /]
  for {set i [llength $parts]} {$i > 0} {incr i -1} {
    set h [join [lrange $parts 0 [expr {$i - 1}]] /]
    if {[info exists esc_pb($h)]} { return $esc_pb($h) }
  }
  return ""
}

proc fs_escape_pblock {} {
  set esc_root [expr {[info exists ::env(FS_ESCAPE_ROOT)] ? $::env(FS_ESCAPE_ROOT) : "top_i/slash/foldsim_afu_0/inst"}]
  set esc_fspb [get_pblocks -quiet fs_pblock_SLR*]
  if {[llength $esc_fspb] == 0} { puts "ESCAPE: no fs_pblock_SLR* pblocks: nothing done"; return }
  # Hierarchical cells (and leaves) assigned to each fs pblock: a leaf's pblock is that of its nearest assigned ancestor
  # (hash lookup up the hierarchy: O(depth)).
  global esc_pb
  array unset esc_pb; array set esc_pb {}
  set esc_nas 0
  foreach pb $esc_fspb { foreach c [get_cells -quiet -of_objects $pb] { set esc_pb([get_property NAME $c]) [get_property NAME $pb]; incr esc_nas } }
  puts "ESCAPE: $esc_nas cells assigned to [llength $esc_fspb] fs pblocks"
  set esc_free {}
  foreach c [get_cells -quiet -hierarchical -filter "PRIMITIVE_LEVEL == LEAF && NAME =~ $esc_root/*"] {
    if {[string match "$esc_root/sim/*" $c] || [string match "$esc_root/g_vg*" $c] || [string match "$esc_root/mem_*" $c]} continue
    if {[esc_pb_of $c] eq "" && [llength [get_pblocks -quiet -of_objects $c]] <= 1} { lappend esc_free $c }
  }
  puts "ESCAPE: [llength $esc_free] kernel leaves outside the simulator / vmem groups / memory endpoints with no fs pblock"
  set esc_total 0
  for {set pass 1} {$pass <= 8} {incr pass} {
    array unset add; array set add {}
    set left {}
    foreach c $esc_free {
      array unset v; array set v {}; set n 0
      foreach net [get_nets -quiet -of_objects [get_pins -quiet -of_objects [get_cells $c]] -filter {TYPE == SIGNAL && FLAT_PIN_COUNT <= 65}] {
        foreach p [get_pins -quiet -leaf -of_objects $net] {
          set esc_o [get_cells -of_objects $p]
          if {$esc_o eq $c} continue
          incr n
          set q [esc_pb_of $esc_o]
          if {$q ne ""} { incr v($q) }
        }
      }
      set best ""; set bn 0
      foreach k [array names v] { if {$v($k) > $bn} { set bn $v($k); set best $k } }
      set na 0; foreach k [array names v] { incr na $v($k) }
      if {$best ne "" && 3 * $bn >= 2 * $na && 3 * $na >= $n && ($bn >= 2 || $n <= 2)} { lappend add($best) $c } else { lappend left $c }
    }
    set k 0
    foreach pb [array names add] {
      add_cells_to_pblock [get_pblocks $pb] [get_cells $add($pb)]
      foreach c $add($pb) { set esc_pb($c) $pb }
      puts "ESCAPE: pass $pass: [llength $add($pb)] cells -> $pb (e.g. [lindex $add($pb) 0])"
      incr k [llength $add($pb)]
    }
    incr esc_total $k
    set esc_free $left
    if {$k == 0} break
  }
  puts "ESCAPE: $esc_total escaped cells assigned; [llength $esc_free] stay unassigned (the kernel's own logic: AXI-Lite, endpoints)"
}
fs_escape_pblock
