# Runs on impl_1 immediately before place_design, attached by pre_synth_hook.tcl when the simulator has several
# schedules (foldsim --key-schedules: <gen>/foldsim_modes.txt, FOLDSIM_KEY_MODES): the paths that no key takes are
# not timed from placement on (key_modes.tcl).
set fs_hook_dir [file dirname [file normalize [info script]]]
# The variable reaches the run from the linker's environment; a run without it would silently time the union.
if {![info exists ::env(FOLDSIM_KEY_MODES)] || $::env(FOLDSIM_KEY_MODES) eq ""} {
    error "FOLDSIM_KEY_MODES is not set in the implementation run"
}
source [file join $fs_hook_dir key_modes.tcl]
fs_key_modes_apply $::env(FOLDSIM_KEY_MODES) [file join [pwd] key_modes]
