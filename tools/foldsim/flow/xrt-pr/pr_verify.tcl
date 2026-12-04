# pr_verify.tcl: FOLDSCOUT_PR's XRT flow (pr_build.sh --verify, a check for the flow's own development, not a step of
# a user's build): every further backend's configuration against B0's with pr_verify. A configuration implemented
# against an abstract shell is not comparable with the full design (HDPRVerify-14/15/22), so each backend's routed
# module is read back into B0's full routed design in the child's place (UG909: an abstract-shell module assembled
# with the full static design) and the assembled designs are compared.
#   vivado -mode batch -source pr_verify.tcl -tclargs OUT KID B0 "V..."
lassign $argv OUT KID B0 VALUES
set others {}
foreach v $VALUES {
  open_checkpoint $OUT/top_b$B0.dcp
  update_design -cell $KID -black_box
  read_checkpoint -cell $KID $OUT/r$v/rm_routed_$v.dcp
  write_checkpoint -force $OUT/full_b$v.dcp
  close_design
  lappend others $OUT/full_b$v.dcp
}
pr_verify -initial $OUT/top_b$B0.dcp -additional $others -file $OUT/pr_verify.log
