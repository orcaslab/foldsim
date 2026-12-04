# pr_bit_pre.tcl: FOLDSCOUT_PR's XRT flow (pr_build.sh), v++'s hook before write_bitstream
# (--vivado.prop run.impl_1.STEPS.WRITE_BITSTREAM.TCL.PRE): the nested parent is routed, backend B0 in the child.
#   OUT/top_b<B0>.dcp      the routed nested design (pr_verify's initial configuration)
#   OUT/child_<B0>.bit     the child's partial of backend B0 (a swap back to B0)
#   OUT/abs_child.dcp      the child partition's ABSTRACT SHELL (UG909: nested DFX with abstract shells on
#                          UltraScale+): every further backend is implemented against it (pr_region.tcl)
# then pr_recombine of the ULP (the ULP its pblock again), so that v++'s own write_bitstream -cell of the ULP writes
# the parent's partial with B0 in the child: the xclbin v++ packages is the parent.
set FS_PR_DIR [file dirname [info script]]
source [file join $FS_PR_DIR pr_cfg.tcl]
proc pst {msg} {
  puts "FOLDSCOUT_PR: $msg"
  set f [open $::OUT/pr.status a]; puts $f "[clock format [clock seconds] -format {%Y-%m-%d %H:%M:%S}] $msg"; close $f
}
source $OUT/child.tcl
report_timing_summary -file $OUT/b${B0}_timing.rpt
report_utilization -pblocks [get_pblocks pblock_foldscout_pr] -file $OUT/child_util.rpt
write_checkpoint -force $OUT/top_b$B0.dcp
write_bitstream -force -cell $KID $OUT/child_$B0.bit
pst "parent routed once (B0 = $B0 in the child): top_b$B0.dcp, child_$B0.bit"
write_abstract_shell -force -cell $KID $OUT/abs_child.dcp
pst "abstract shell of $KID: abs_child.dcp ([expr {[file size $OUT/abs_child.dcp] >> 20}] MB)"
pr_recombine -cell $ULP
if {[get_pblocks -quiet -of_objects [get_cells $ULP]] eq ""} { add_cells_to_pblock [get_pblocks $ULP_PB] [get_cells $ULP] }
pst "recombined: v++ writes the ULP's partial (the parent's bitstream, B0 in the child)"
