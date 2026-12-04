# pr_ooc.tcl: FOLDSCOUT_PR's XRT flow (pr_build.sh), step 1: each backend's region synthesized out of context (the
# child partition's reconfigurable modules OUT/rm_<v>.dcp), and the child's need (each resource, the largest backend)
# written to OUT/need.tcl for the implementation hook (pr_opt_pre.tcl).
#   vivado -mode batch -source pr_ooc.tcl -tclargs OUT PART COPY "VALUES" REGIONS PARAM
# REGIONS/<PARAM>_<v>/*.sv: backend v's region (foldsim --reconfigurable), its top module COPY.
lassign $argv OUT PART COPY VALUES REGIONS PARAM
file mkdir $OUT
proc st {msg} {
  puts "FOLDSCOUT_PR: $msg"
  set f [open $::OUT/pr.status a]; puts $f "[clock format [clock seconds] -format {%Y-%m-%d %H:%M:%S}] $msg"; close $f
}
proc count {cells pat} { llength [filter $cells "REF_NAME =~ $pat"] }
proc resources {cells} {
  set lutram [expr {[count $cells RAM32M*] + [count $cells RAM64M*] + [count $cells RAM*X1*]}]
  dict create lut [expr {[count $cells LUT*] + 8 * $lutram}] lutram [expr {8 * $lutram}] \
    ff [count $cells FD*] bram [expr {[count $cells RAMB36*] + 0.5 * [count $cells RAMB18*]}] \
    uram [count $cells URAM288*] dsp [count $cells DSP48E2*]
}
set need [dict create lut 0 lutram 0 ff 0 bram 0 uram 0 dsp 0]
foreach v $VALUES {
  create_project -in_memory -part $PART
  read_verilog -sv [glob $REGIONS/${PARAM}_$v/*.sv]
  synth_design -mode out_of_context -top $COPY -part $PART -flatten_hierarchy rebuilt
  write_checkpoint -force $OUT/rm_$v.dcp
  report_utilization -file $OUT/rm_$v.util.rpt
  set r [resources [get_cells -hier -filter {IS_PRIMITIVE}]]
  dict for {k n} $r { if {$n > [dict get $need $k]} { dict set need $k $n } }
  st "backend $v synthesized: $r"
  close_project
}
set f [open $OUT/need.tcl w]; puts $f [list set NEED $need]; close $f
st "the child must hold (each resource, largest backend): $need"
