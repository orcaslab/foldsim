// REQUIRES: verilator
// RUN: rm -rf %t && mkdir -p %t && cat %S/Inputs/fold_box_always_model.mlir %s > %t/in.mlir
// RUN: firtool --format=mlir %t/in.mlir -o %t/target.sv
// Black boxes with their clock enable tied high, in a pipeline on no enable:
// folded (one copy of each box), not rejected as boxes of a threaded model.
// The pipeline is 10 layers deep, so outputs are compared from cycle 16.
// RUN: foldsim-opt %t/in.mlir --foldsim-extract-models="module=Top models=Model netlist" --foldsim-compose="module=Top region-loads=16 registered-state commit-select state-stages=2 pipeline-multipliers staged-ram-writes staged-tokens fold-pipelines" -o %t/sim.mlir
// RUN: FileCheck %s --check-prefix=FOLD < %t/sim.mlir
// RUN: firtool --format=mlir %t/sim.mlir -o %t/sim.sv
// RUN: %verilator -DW=16 --binary --timing -Wno-fatal -Wno-lint --x-initial unique --top-module tb -Mdir %t/obj %S/Inputs/tb_fold.sv %S/Inputs/xbox.sv %t/target.sv %t/sim.sv > %t/build.log 2>&1
// RUN: %t/obj/Vtb +verilator+rand+reset+2 +verilator+seed+1 | FileCheck %s
// RUN: %t/obj/Vtb +verilator+rand+reset+2 +verilator+seed+2 | FileCheck %s

// CHECK: MATCH 4 outputs

// FOLD-DAG: hw.instance "box1_fold" @XBox
// FOLD-DAG: hw.instance "box2_fold" @XBox

hw.module @Top(in %clk : !seq.clock, in %reset : i1, in %a : i8, in %en : i4, in %v : i4, out y0 : i32, out y1 : i32, out y2 : i32, out y3 : i32) {
  %c1 = hw.constant 1 : i8
  %c2 = hw.constant 2 : i8
  %c3 = hw.constant 3 : i8
  %e0 = comb.extract %en from 0 : (i4) -> i1
  %e1 = comb.extract %en from 1 : (i4) -> i1
  %e2 = comb.extract %en from 2 : (i4) -> i1
  %e3 = comb.extract %en from 3 : (i4) -> i1
  %v0 = comb.extract %v from 0 : (i4) -> i1
  %v1 = comb.extract %v from 1 : (i4) -> i1
  %v2 = comb.extract %v from 2 : (i4) -> i1
  %v3 = comb.extract %v from 3 : (i4) -> i1
  %a1 = comb.xor %a, %c1 : i8
  %a2 = comb.xor %a, %c2 : i8
  %a3 = comb.xor %a, %c3 : i8
  %y0 = hw.instance "m0" @Model(clk: %clk: !seq.clock, reset: %reset: i1, a: %a: i8, en: %e0: i1, v: %v0: i1) -> (y: i32)
  %y1 = hw.instance "m1" @Model(clk: %clk: !seq.clock, reset: %reset: i1, a: %a1: i8, en: %e1: i1, v: %v1: i1) -> (y: i32)
  %y2 = hw.instance "m2" @Model(clk: %clk: !seq.clock, reset: %reset: i1, a: %a2: i8, en: %e2: i1, v: %v2: i1) -> (y: i32)
  %y3 = hw.instance "m3" @Model(clk: %clk: !seq.clock, reset: %reset: i1, a: %a3: i8, en: %e3: i1, v: %v3: i1) -> (y: i32)
  hw.output %y0, %y1, %y2, %y3 : i32, i32, i32, i32
}
