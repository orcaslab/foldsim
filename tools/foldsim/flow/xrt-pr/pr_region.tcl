# pr_region.tcl: FOLDSCOUT_PR's XRT flow (pr_build.sh), step 3: ONE further backend, region only, against the
# child partition's abstract shell (pr_bit_pre.tcl: the static design abstracted to what implementing the child
# needs, already locked), as its own Vivado process so that backends are built side by side:
#   vivado -mode batch -source pr_region.tcl -tclargs SHELL RM_DCP KID OUT V
# RM_DCP: the backend's out-of-context module (pr_ooc.tcl); KID: the child partition's cell. Writes OUT/top_b<V>.dcp,
# OUT/rm_routed_<V>.dcp (the routed module alone: pr_verify.tcl), OUT/child_<V>.bit, OUT/b<V>_{route,timing}.rpt,
# OUT/region.status.
lassign $argv SHELL RM_DCP KID OUT V
file mkdir $OUT
proc st {msg} {
  puts "FOLDSCOUT_PR region: $msg"
  set f [open $::OUT/region.status a]; puts $f "[clock format [clock seconds] -format {%Y-%m-%d %H:%M:%S}] $msg"; close $f
}
st "backend $V: start (region only, against $SHELL)"
open_checkpoint $SHELL
if {![get_property IS_BLACKBOX [get_cells $KID]]} { update_design -cell $KID -black_box }
read_checkpoint -cell $KID $RM_DCP
opt_design
place_design
phys_opt_design
route_design
report_route_status -file $OUT/b${V}_route.rpt
report_timing_summary -file $OUT/b${V}_timing.rpt
write_checkpoint -force $OUT/top_b$V.dcp
write_checkpoint -force -cell $KID $OUT/rm_routed_$V.dcp
write_bitstream -force -cell $KID $OUT/child_$V.bit
st "configuration $V: [lindex [split [exec grep -m1 -A3 {WNS(ns)} $OUT/b${V}_timing.rpt] \n] 2]; child_$V.bit"
st "REGION OK"
