// RUN: foldsim-opt %s --foldsim-extract-models="module=Seq models=Port absorb-logic=8" | FileCheck %s

// Each port's input is the same logic op for op -- an XOR of bit 0 of a value
// with `m` -- but bit 0 of a 16-bit input at u0 and of a 2-bit input at u1:
// the extracts are the same op with the same result type, their operands are
// not. A leaf of another type is other logic, so nothing is absorbed (taken
// in, the model's new input would have u0's 16 bits and u1 would give it 2:
// an invalid hw.instance). The XORs stay in the parent.
// CHECK-LABEL: hw.module @Port(in %clk : !seq.clock, in %d : i1, out q : i1)
// CHECK-LABEL: hw.module @Seq(
// CHECK:         comb.xor
// CHECK:         comb.xor
hw.module @Port(in %clk : !seq.clock, in %d : i1, out q : i1) {
  %q = seq.firreg %d clock %clk : i1
  hw.output %q : i1
}
hw.module @Seq(in %clk : !seq.clock, in %p : i16, in %r : i2, in %m : i1, out z0 : i1, out z1 : i1) {
  %b0 = comb.extract %p from 0 : (i16) -> i1
  %b1 = comb.extract %r from 0 : (i2) -> i1
  %x0 = comb.xor %b0, %m : i1
  %x1 = comb.xor %b1, %m : i1
  %u0.q = hw.instance "u0" @Port(clk: %clk: !seq.clock, d: %x0: i1) -> (q: i1)
  %u1.q = hw.instance "u1" @Port(clk: %clk: !seq.clock, d: %x1: i1) -> (q: i1)
  hw.output %u0.q, %u1.q : i1, i1
}
