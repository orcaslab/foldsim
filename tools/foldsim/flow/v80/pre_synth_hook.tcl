# Sourced by slashkit via --pre-synth-tcls, after the linker has created the
# project and its runs but before it launches them.

# FOLDSIM_IMPL_STRATEGY replaces the shell's implementation strategy. A
# strategy resets every step property, so it is applied before the hooks below
# set theirs.
if {[info exists ::env(FOLDSIM_IMPL_STRATEGY)] && $::env(FOLDSIM_IMPL_STRATEGY) ne ""} {
    set_property strategy $::env(FOLDSIM_IMPL_STRATEGY) [get_runs impl_1]
    puts "INFO: impl_1 strategy $::env(FOLDSIM_IMPL_STRATEGY)"
}

# The native flow's hook: the pre-opt utilization report and post-route
# phys_opt_design -directive AggressiveExplore.
set fs_hook_dir [file dirname [file normalize [info script]]]
source [file join $fs_hook_dir aved pre_synth_hook.tcl]

# An image with a floorplan (foldsim --slr-groups) applies it before
# opt_design, after the native pre-opt hook.
if {[info exists ::env(FOLDSIM_FLOORPLAN)] && $::env(FOLDSIM_FLOORPLAN) ne ""} {
    set_property STEPS.OPT_DESIGN.TCL.PRE [file join $fs_hook_dir pre_opt_hook.tcl] [get_runs impl_1]
    puts "INFO: foldsim floorplan $::env(FOLDSIM_FLOORPLAN) attached to impl_1"
}

# A simulator of several schedules (foldsim --key-schedules, FOLDSCOUT_MULTISCHED):
# the paths that no key takes are not timed, from before placement on.
if {[info exists ::env(FOLDSIM_KEY_MODES)] && $::env(FOLDSIM_KEY_MODES) ne ""} {
    set_property STEPS.PLACE_DESIGN.TCL.PRE [file join $fs_hook_dir key_modes_hook.tcl] [get_runs impl_1]
    puts "INFO: foldsim key modes $::env(FOLDSIM_KEY_MODES) attached to impl_1"
}

# FOLDSIM_STOP_AFTER=place|phys_opt stops the implementation after that step
# (a placement-only image), its checkpoint and reports written. Attached after
# the strategy, which decides whether phys_opt_design runs at all.
if {[info exists ::env(FOLDSIM_STOP_AFTER)] && $::env(FOLDSIM_STOP_AFTER) ne ""} {
    set fs_stop $::env(FOLDSIM_STOP_AFTER)
    if {$fs_stop ni {place phys_opt}} { error "FOLDSIM_STOP_AFTER must be place or phys_opt, not $fs_stop" }
    if {$fs_stop eq "phys_opt" && ![get_property STEPS.PHYS_OPT_DESIGN.IS_ENABLED [get_runs impl_1]]} {
        error "FOLDSIM_STOP_AFTER=phys_opt, but impl_1's strategy does not run phys_opt_design"
    }
    set fs_prop STEPS.[string toupper $fs_stop]_DESIGN.TCL.POST
    if {[get_property $fs_prop [get_runs impl_1]] ne ""} { error "FOLDSIM_STOP_AFTER: impl_1 already has a $fs_prop" }
    set_property $fs_prop [file join $fs_hook_dir stop_after_hook.tcl] [get_runs impl_1]
    puts "INFO: impl_1 stops after ${fs_stop}_design"
}

# The kernel's out-of-context synthesis sees its clock (the IP's OOC XDC) and
# retimes against it: a threaded model's registered state is retimable.
foreach run [get_runs -quiet -filter {IS_SYNTHESIS} *foldsim_afu*] {
    set_property STEPS.SYNTH_DESIGN.ARGS.GLOBAL_RETIMING on $run
    puts "INFO: global retiming on for $run"
}

# FOLDSIM_AFU_SYNTH_PRE = a Tcl file sourced by the foldsim_afu synthesis run right before
# synth_design (STEPS.SYNTH_DESIGN.TCL.PRE), e.g. set_param general.maxThreads 1: synth_design's parallel task workers
# (Synth 8-7079) each held a copy of a partition (R128w4b: main 84 GB + a 73 GB worker); one process bounds the peak.
if {[info exists ::env(FOLDSIM_AFU_SYNTH_PRE)] && $::env(FOLDSIM_AFU_SYNTH_PRE) ne ""} {
    foreach run [get_runs -quiet -filter {IS_SYNTHESIS} *foldsim_afu*] {
        set_property STEPS.SYNTH_DESIGN.TCL.PRE $::env(FOLDSIM_AFU_SYNTH_PRE) $run
        puts "INFO: $run synth_design pre-hook $::env(FOLDSIM_AFU_SYNTH_PRE)"
    }
}

# Fallback, OFF unless FOLDSIM_AFU_FLATTEN is set: the
# foldsim_afu synthesis run's -flatten_hierarchy (E2: Vivado's ramAssert, HARTGURamGen.cxx:1493 in Cross
# Boundary/Area Optimization after URAM inference, is passed only with -flatten_hierarchy none on the INT32 slice).
if {[info exists ::env(FOLDSIM_AFU_FLATTEN)] && $::env(FOLDSIM_AFU_FLATTEN) ne ""} {
    foreach run [get_runs -quiet -filter {IS_SYNTHESIS} *foldsim_afu*] {
        set_property STEPS.SYNTH_DESIGN.ARGS.FLATTEN_HIERARCHY $::env(FOLDSIM_AFU_FLATTEN) $run
        puts "INFO: $run synth_design -flatten_hierarchy $::env(FOLDSIM_AFU_FLATTEN) (FOLDSIM_AFU_FLATTEN)"
    }
}
