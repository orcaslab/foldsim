// RUN: foldsim-opt %s --pass-pipeline='builtin.module(hw.module(foldsim-split-false-loops),canonicalize,cse)' | FileCheck %s
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(hw.module(foldsim-split-false-loops))' | FileCheck %s --check-prefix=RAW

// Two stages of an unrolled iteration packed in one vector, selected as a
// whole by a mux: stage 1 is computed from stage 0 of the same vector, a
// cycle of values (%v -> %s0 -> %s1 -> %cat -> %v) though no bit depends on
// itself. Split, each stage reads the bits it needs and no cycle is left.
// CHECK-LABEL: hw.module @Stages(
// CHECK-DAG:     [[S0:%.+]] = comb.mux %c, %a, %b : i8
// CHECK-DAG:     [[S1:%.+]] = comb.add [[S0]], %a : i8
// CHECK-DAG:     [[HI:%.+]] = comb.mux %c, [[S1]], %b : i8
// CHECK:         hw.output [[S0]], [[HI]] : i8, i8
hw.module @Stages(in %c : i1, in %a : i8, in %b : i8, out lo : i8, out hi : i8) {
  %s0 = comb.extract %v from 0 : (i16) -> i8
  %s1 = comb.add %s0, %a : i8
  %cat = comb.concat %s1, %a : i8, i8
  %other = comb.concat %b, %b : i8, i8
  %v = comb.mux %c, %cat, %other : i16
  %hi = comb.extract %v from 8 : (i16) -> i8
  hw.output %s0, %hi : i8, i8
}

// The low bits of a sum read only the low bits of its operands; an and and
// an extract of an extract are split too: the low half of %v reads %a only.
// CHECK-LABEL: hw.module @Arith(
// CHECK-DAG:     [[M:%.+]] = comb.extract %m from 0 : (i8) -> i4
// CHECK-DAG:     [[X:%.+]] = comb.and %a, [[M]] : i4
// CHECK-DAG:     [[S:%.+]] = comb.add [[X]], [[M]] : i4
// CHECK:         hw.output [[S]] : i4
hw.module @Arith(in %a : i4, in %m : i8, out o : i4) {
  %lo = comb.extract %v from 0 : (i8) -> i4
  %lo2 = comb.extract %lo from 0 : (i4) -> i2
  %z = comb.concat %lo2, %c0_i2, %a : i2, i2, i4
  %c0_i2 = hw.constant 0 : i2
  %x = comb.and %z, %m : i8
  %v = comb.add %x, %m : i8
  hw.output %lo : i4
}

// A loop bit by bit (a bit computed from itself) is left a loop.
// RAW-LABEL: hw.module @TrueLoop(
// RAW-NEXT:      [[B:%.+]] = comb.xor [[B]], %a : i1
// RAW-NEXT:      hw.output [[B]] : i1
hw.module @TrueLoop(in %a : i1, out o : i1) {
  %v = comb.concat %b, %a : i1, i1
  %x = comb.extract %v from 1 : (i2) -> i1
  %b = comb.xor %x, %a : i1
  hw.output %b : i1
}

// Values on no cycle are not touched.
// RAW-LABEL: hw.module @NoCycle(
// RAW-NEXT:      [[V:%.+]] = comb.mux %c, %a, %b : i8
// RAW-NEXT:      [[X:%.+]] = comb.extract [[V]] from 4 : (i8) -> i4
// RAW-NEXT:      hw.output [[X]] : i4
hw.module @NoCycle(in %c : i1, in %a : i8, in %b : i8, out o : i4) {
  %v = comb.mux %c, %a, %b : i8
  %x = comb.extract %v from 4 : (i8) -> i4
  hw.output %x : i4
}
