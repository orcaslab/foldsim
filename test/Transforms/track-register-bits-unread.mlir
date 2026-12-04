// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-track-register-bits{step=start},hw.module(hw-expand-array-writes),foldsim-track-register-bits{step=after pass=hw-expand-array-writes},foldsim-track-register-bits{step=end report=%t.json})' -o /dev/null
// RUN: FileCheck %s < %t.json
// C10-E: a pass other than foldsim-remove-dead-state that removes a register
// (hw-expand-array-writes' canonicalization: a register whose next value is
// itself). `g/dead` was unread before it (it feeds only itself and a struct
// nothing reads): removed as dead state, its bits unread ('d'), not refused.
// `g/held` is read (an output): its bits stay unknown (refused by name later).
// CHECK-DAG: {"at_module":"M","at_name":"g/dead","gone":{"0":"d","1":"d","2":"d"},"kept":[],"live":false,"merged":false,"module":"M","name":"g/dead","reset":"xxx","unknown":""
// CHECK-DAG: "name":"g/held","reset":"xxx","unknown":"removed by hw-expand-array-writes"
// CHECK-DAG: "name":"g/live","reset":"xxx","unknown":"","width":3
hw.module @M(in %clk : !seq.clock, in %a : i3, out y : i3, out z : i3) {
  %false = hw.constant false
  %0 = comb.mux bin %false, %a, %dead : i3
  %dead = seq.firreg %0 clock %clk {name = "g/dead"} : i3
  %s = hw.struct_create (%dead) : !hw.struct<id: i3>
  %1 = comb.mux bin %false, %a, %held : i3
  %held = seq.firreg %1 clock %clk {name = "g/held"} : i3
  %live = seq.firreg %a clock %clk {name = "g/live"} : i3
  hw.output %live, %held : i3, i3
}
