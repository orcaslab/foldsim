// RUN: foldsim-opt %s --foldsim-extract-models="module=Top models=Child netlist" --foldsim-compose="module=Top registered-state commit-select state-stages=2 block-state-depth=2" | FileCheck %s --check-prefix=BLOCK
// RUN: foldsim-opt %s --foldsim-extract-models="module=Top models=Child netlist" --foldsim-compose="module=Top registered-state commit-select state-stages=2 block-state-depth=2 block-state-budget=1" | FileCheck %s --check-prefix=BUDGET
// RUN: foldsim-opt %s --foldsim-extract-models="module=Top models=Child netlist" --foldsim-compose="module=Top registered-state commit-select state-stages=2 block-state-depth=2 block-state-width=8" | FileCheck %s --check-prefix=WIDTH

// Two threads of `Child`, with an 80-bit and an 8-bit register and a 1-bit
// fired flag per port.

// All thread state in block RAM.
// BLOCK-LABEL: hw.module @Child_threaded(
// BLOCK-DAG:     %r = seq.firmem {{.*}}"ram_style" = "\22block\22"{{.*}} : <2 x 80
// BLOCK-DAG:     %s = seq.firmem {{.*}}"ram_style" = "\22block\22"{{.*}} : <2 x 8
// BLOCK-DAG:     %a_fired = seq.firmem {{.*}}"ram_style" = "\22block\22"{{.*}} : <2 x 1

// A budget of one RAMB36: the 80-bit register, two of them, past it in ultra
// RAM; the stores under 72 bits stay in block RAM past the budget.
// BUDGET-LABEL: hw.module @Child_threaded(
// BUDGET-DAG:    %r = seq.firmem {{.*}}"ram_style" = "\22ultra\22"{{.*}} : <2 x 80
// BUDGET-DAG:    %s = seq.firmem {{.*}}"ram_style" = "\22block\22"{{.*}} : <2 x 8
// BUDGET-DAG:    %a_fired = seq.firmem {{.*}}"ram_style" = "\22block\22"{{.*}} : <2 x 1

// At least 8 bits in block RAM; the fired flags keep the default storage.
// WIDTH-LABEL: hw.module @Child_threaded(
// WIDTH-DAG:     %r = seq.firmem {{.*}}"ram_style" = "\22block\22"{{.*}} : <2 x 80
// WIDTH-DAG:     %s = seq.firmem {{.*}}"ram_style" = "\22block\22"{{.*}} : <2 x 8
// WIDTH-DAG:     %a_fired = seq.firmem 0, 1, undefined, undefined : <2 x 1

hw.module private @Child(in %clk : !seq.clock, in %a : i80, in %b : i8, out y : i80, out z : i8) {
  %r = seq.firreg %a clock %clk : i80
  %s = seq.firreg %b clock %clk : i8
  hw.output %r, %s : i80, i8
}

hw.module @Top(in %clk : !seq.clock, in %a : i80, in %b : i8, out y : i80, out z : i8) {
  %c0.y, %c0.z = hw.instance "c0" @Child(clk: %clk: !seq.clock, a: %a: i80, b: %b: i8) -> (y: i80, z: i8)
  %c1.y, %c1.z = hw.instance "c1" @Child(clk: %clk: !seq.clock, a: %c0.y: i80, b: %c0.z: i8) -> (y: i80, z: i8)
  hw.output %c1.y, %c1.z : i80, i8
}
