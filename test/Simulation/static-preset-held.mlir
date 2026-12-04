// REQUIRES: verilator
// A register no instance writes, with a preset (Leaf's k: k <= k, preset
// 8'h5a): it holds the design's initial value for ever. The fold makes it
// that constant at every instance (no store, which would start at the
// memory's or register's own value, not the preset), so the simulator
// matches the design (firtool's target honours the preset) in each store
// form: one copy, two copies modulo, paged, state in RAM. (Before, the
// simulator's k was 0: MISMATCH from the first compared cycle.) A design
// through the front end never has it (a never-written register is made a
// constant there); the IR is valid input to the pass.
// RUN: rm -rf %t && mkdir -p %t/one %t/c2 %t/pg %t/sir
// RUN: firtool --format=mlir %s -o %t/target.sv
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-fold-static{module=Top})' -o %t/one.mlir 2> /dev/null
// RUN: FileCheck %s --check-prefix=FOLD < %t/one.mlir
// RUN: firtool --format=mlir %t/one.mlir -o %t/one.sv
// RUN: %verilator --binary --timing -Wno-fatal -Wno-lint --x-initial unique --top-module tb -Mdir %t/one/obj %S/Inputs/tb_late.sv %t/target.sv %t/one.sv > %t/one.log 2>&1
// RUN: %t/one/obj/Vtb +verilator+rand+reset+0 +verilator+seed+1 | FileCheck %s
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-fold-static{module=Top copies=Leaf:2 modulo})' -o %t/c2.mlir 2> /dev/null
// RUN: firtool --format=mlir %t/c2.mlir -o %t/c2.sv
// RUN: %verilator --binary --timing -Wno-fatal -Wno-lint --x-initial unique --top-module tb -Mdir %t/c2/obj %S/Inputs/tb_late.sv %t/target.sv %t/c2.sv > %t/c2.log 2>&1
// RUN: %t/c2/obj/Vtb +verilator+rand+reset+0 +verilator+seed+2 +stall=20 | FileCheck %s
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-fold-static{module=Top page=Leaf:2})' -o %t/pg.mlir 2> /dev/null
// RUN: firtool --format=mlir %t/pg.mlir -o %t/pg.sv
// RUN: %verilator --binary --timing -Wno-fatal -Wno-lint --x-initial unique --top-module tb -Mdir %t/pg/obj %S/Inputs/tb_late.sv %t/target.sv %t/pg.sv > %t/pg.log 2>&1
// RUN: %t/pg/obj/Vtb +verilator+rand+reset+0 +verilator+seed+3 +stall=20 | FileCheck %s
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-fold-static{module=Top state-in-ram=Leaf})' -o %t/sir.mlir 2> /dev/null
// RUN: firtool --format=mlir %t/sir.mlir -o %t/sir.sv
// RUN: %verilator --binary --timing -Wno-fatal -Wno-lint --x-initial unique --top-module tb -Mdir %t/sir/obj %S/Inputs/tb_late.sv %t/target.sv %t/sir.sv > %t/sir.log 2>&1
// RUN: %t/sir/obj/Vtb +verilator+rand+reset+0 +verilator+seed+4 +stall=20 | FileCheck %s
// CHECK: MATCH
// CHECK-NOT: MISMATCH
// FOLD: hw.module @Leaf_static
// FOLD-NOT: %k
// FOLD: hw.constant 90 : i8

hw.module @Leaf(in %clk : !seq.clock, in %d : i8, out q : i8) {
  %k = seq.firreg %k clock %clk preset 90 : i8
  %e = comb.extract %r from 0 : (i8) -> i7
  %f = comb.extract %r from 7 : (i8) -> i1
  %c = comb.concat %e, %f : i7, i1
  %x = comb.xor %d, %k, %c : i8
  %r = seq.firreg %x clock %clk : i8
  hw.output %r : i8
}
hw.module @Top(in %clk : !seq.clock, in %x : i8, out y : i8) {
  %a = hw.instance "l0" @Leaf(clk: %clk: !seq.clock, d: %x: i8) -> (q: i8)
  %b = hw.instance "l1" @Leaf(clk: %clk: !seq.clock, d: %a: i8) -> (q: i8)
  %c = hw.instance "l2" @Leaf(clk: %clk: !seq.clock, d: %b: i8) -> (q: i8)
  %e = hw.instance "l3" @Leaf(clk: %clk: !seq.clock, d: %c: i8) -> (q: i8)
  hw.output %e : i8
}
