# Runs on impl_1 right after the step FOLDSIM_STOP_AFTER names (place or
# phys_opt), attached by pre_synth_hook.tcl: a placement-only image. It writes
# the step's checkpoint under the run's own name (an image resumed later picks
# it up there), the timing and per-SLR utilization of the placed design, then
# stops the run. Routing is the longest step of a large image; a placement
# answers whether a floorplan fits and how far its paths reach.

# (11-16: a placement trial resumed as a full image runs without FOLDSIM_STOP_AFTER: the hook its synthesis attached
# to impl_1 then does nothing.)
if {![info exists ::env(FOLDSIM_STOP_AFTER)] || $::env(FOLDSIM_STOP_AFTER) eq ""} { return }
set fs_step $::env(FOLDSIM_STOP_AFTER)
set fs_top [get_property TOP [current_design]]
set fs_dcp [dict get {place placed phys_opt physopt} $fs_step]
write_checkpoint -force ${fs_top}_${fs_dcp}.dcp
report_timing_summary -max_paths 100 -report_unconstrained -file fs_stop_timing_summary.rpt
report_utilization -slr -file fs_stop_utilization_slr.rpt
# (Congestion levels and the placed design's SLR crossings.)
catch { report_design_analysis -congestion -file fs_stop_congestion.rpt }
catch { report_design_analysis -complexity -file fs_stop_complexity.rpt }
foreach pb [get_pblocks -quiet fs_pblock_*] { catch { report_utilization -pblocks $pb -file fs_stop_utilization_$pb.rpt } }
puts "INFO: FOLDSIM_STOP_AFTER=$fs_step: ${fs_top}_${fs_dcp}.dcp and fs_stop_*.rpt written"
error "FOLDSIM_STOP_AFTER=$fs_step: the run stops after ${fs_step}_design (placement-only image)"
