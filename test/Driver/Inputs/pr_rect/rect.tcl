# The child partition's rectangle (flow/xrt-pr/pr_child_rect.tcl) on made-up grids of clock regions.
#   tclsh rect.tcl <pr_child_rect.tcl>
source [lindex $argv 0]
proc grid {slr xs ys lut {sllys {}}} {
  set g [dict create]
  foreach x $xs { foreach y $ys {
    dict set g "$x $y" [dict create slr $slr sll [expr {$y in $sllys}] \
      cap [dict create lut $lut lutram 0 ff [expr {2 * $lut}] bram 10 uram 0 dsp 20]]
  } }
  return $g
}
proc need {lut} { dict create lut $lut lutram 0 ff 0 bram 0 uram 0 dsp 0 }
# 1. 3 columns x 4 rows, 4 regions needed: the middle column's strip would cut the outer columns apart (refused);
#    the edge strips and the corner blocks share 4 sides with the rest: the squarer, a corner block.
puts "split: [fs_pr_child_rect [grid SLR1 {0 1 2} {4 5 6 7} 100] [need 260] 1.5 SLR1]"
# 2. Only columns 2..3 are candidates: a 2x2 block at the bottom shares 2 sides with the rest, a strip 4.
set g [grid SLR1 {2 3} {4 5 6 7} 100]
puts "block: [fs_pr_child_rect $g [need 260] 1.5 SLR1]"
# 3. The SLR's edge rows (4, 7) hold SLR-crossing sites: the block keeps to rows 5..6 though it shares more sides.
puts "laguna: [fs_pr_child_rect [grid SLR1 {1 2 3} {4 5 6 7} 100 {4 7}] [need 260] 1.5 SLR1]"
# 4. The SLRs in order: the first that has a rectangle (SLR0's two regions do not hold 390); none fits -> empty.
set g [dict merge [grid SLR0 {1 2} {1} 100] [grid SLR1 {1 2 3} {4 5 6 7} 100]]
puts "order: [fs_pr_child_rect $g [need 260] 1.5 {SLR0 SLR1}]"
puts "none: <[fs_pr_child_rect $g [need 2000] 1.5 {SLR0 SLR1}]>"
# 5. Every resource counts: 1.5 x 40 DSPs need 3 regions of 20 although one region holds the LUTs.
puts "dsp: [fs_pr_child_rect [grid SLR1 {1 2 3} {4 5 6 7} 1000] [dict create lut 100 dsp 40] 1.5 SLR1]"
