# key-modes.test: flow/v80/key_modes.tcl's parent, with the modes' lists of dead pins given (as a mode's timing run
# leaves them) and Vivado's commands stood in for: the exceptions it sets.
#   tclsh run.tcl <key_modes.tcl> <modes file> <dir of dead_<i>.txt>
lassign $argv tcl modes work
set argv {}
proc get_param {name} { return 500 }
proc set_param {name value} {}
proc get_pins {args} { return [lindex $args end] }
proc set_false_path {args} {
    set line "set_false_path"
    foreach {opt pins} $args { append line " $opt {[lsort $pins]}" }
    puts $line
}
set ::env(XILINX_VIVADO) /nonexistent
set ::env(FOLDSIM_KEY_MODES_REUSE) 1
source $tcl
foreach mode [fs_key_modes_read $modes] { puts "mode: $mode" }
puts "exceptions: [fs_key_modes_apply $modes $work $work/none.dcp]"
