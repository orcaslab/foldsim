// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-share-alternatives{param=EN},canonicalize)' | FileCheck %s
// The logic that an enable's two bodies compute alike but for what one of
// them has apart, built once: the select by the selected value moves to the
// operand that differs.
//
// Deep: each body adds the shared `x` to its own unit's result and XORs the
// sum with the shared `y`. One add and one xor over a select of the units'
// results, where there were two of each and a select after.
// CHECK-LABEL: hw.module @Deep
// CHECK: %[[U:.+]] = comb.mux %foldscout_EN, %ua, %ub : i8
// CHECK: %[[S:.+]] = comb.add %x, %[[U]] : i8
// CHECK: %[[R:.+]] = comb.xor %[[S]], %y : i8
// CHECK-NOT: comb.add
// CHECK-NOT: comb.mux
// CHECK: hw.output %[[R]] : i8
hw.module @Deep(in %foldscout_EN : i1, in %x : i8, in %y : i8, in %ua : i8, in %ub : i8, out o : i8) {
  %0 = comb.add %x, %ua : i8
  %1 = comb.xor %0, %y : i8
  %2 = comb.add %x, %ub : i8
  %3 = comb.xor %2, %y : i8
  %4 = comb.mux %foldscout_EN, %1, %3 : i8
  hw.output %4 : i8
}
// Read: a body's sum is read by something else too (the output `side`): it
// stays, so the bodies stay apart and the select where it was.
// CHECK-LABEL: hw.module @Read
// CHECK: %[[A:.+]] = comb.add %x, %ua : i8
// CHECK: %[[B:.+]] = comb.add %x, %ub : i8
// CHECK: %[[M:.+]] = comb.mux %foldscout_EN, %[[A]], %[[B]] : i8
// CHECK: hw.output %[[M]], %[[A]] : i8, i8
hw.module @Read(in %foldscout_EN : i1, in %x : i8, in %ua : i8, in %ub : i8, out o : i8, out side : i8) {
  %0 = comb.add %x, %ua : i8
  %1 = comb.add %x, %ub : i8
  %2 = comb.mux %foldscout_EN, %0, %1 : i8
  hw.output %2, %0 : i8, i8
}
// Dear: one compare of a bit against selects of both its wide operands costs
// more than the two compares and the select of their results: left.
// CHECK-LABEL: hw.module @Dear
// CHECK: comb.icmp eq %a0, %a1 : i64
// CHECK: comb.icmp eq %b0, %b1 : i64
// CHECK: comb.mux %foldscout_EN
hw.module @Dear(in %foldscout_EN : i1, in %a0 : i64, in %a1 : i64, in %b0 : i64, in %b1 : i64, out o : i1) {
  %0 = comb.icmp eq %a0, %a1 : i64
  %1 = comb.icmp eq %b0, %b1 : i64
  %2 = comb.mux %foldscout_EN, %0, %1 : i1
  hw.output %2 : i1
}
// Other: a select by anything but the selected value is not the enable's:
// as it was. And state ends the descent: registers of the two bodies are a
// select, the logic after them one.
// CHECK-LABEL: hw.module @Other
// CHECK: %[[A:.+]] = comb.add %x, %ua : i8
// CHECK: %[[B:.+]] = comb.add %x, %ub : i8
// CHECK: comb.mux %c, %[[A]], %[[B]] : i8
// CHECK: %[[Q:.+]] = comb.mux %foldscout_EN, %ra, %rb : i8
// CHECK: %[[N:.+]] = comb.sub %[[Q]], %x : i8
// CHECK: hw.output %{{.+}}, %[[N]] : i8, i8
hw.module @Other(in %clk : !seq.clock, in %foldscout_EN : i1, in %c : i1, in %x : i8, in %ua : i8, in %ub : i8, out o : i8, out p : i8) {
  %0 = comb.add %x, %ua : i8
  %1 = comb.add %x, %ub : i8
  %2 = comb.mux %c, %0, %1 : i8
  %ra = seq.firreg %ua clock %clk : i8
  %rb = seq.firreg %ub clock %clk : i8
  %3 = comb.sub %ra, %x : i8
  %4 = comb.sub %rb, %x : i8
  %5 = comb.mux %foldscout_EN, %3, %4 : i8
  hw.output %2, %5 : i8, i8
}
// Narrow: one body's word has a bit less and is read zero-extended. The
// register's two next values are the same load by the same control: one
// load of a select of the two words formed (the narrower zero-extended);
// the hold is the register's low bits under its top bit or zero.
// CHECK-LABEL: hw.module @Narrow
// CHECK-DAG: %[[ZB:.+]] = comb.concat %false, %wb : i1, i7
// CHECK-DAG: %[[W:.+]] = comb.mux %foldscout_EN, %wa, %[[ZB]] : i8
// CHECK-DAG: %[[LOW:.+]] = comb.extract %r from 0 : (i8) -> i7
// CHECK-DAG: %[[TOP:.+]] = comb.extract %r from 7 : (i8) -> i1
// CHECK-DAG: %[[T:.+]] = comb.and %foldscout_EN, %[[TOP]] : i1
// CHECK-DAG: %[[H:.+]] = comb.concat %[[T]], %[[LOW]] : i1, i7
// CHECK-DAG: %[[N:.+]] = comb.mux %load, %[[W]], %[[H]] : i8
// CHECK-DAG: %r = seq.firreg %[[N]] clock %clk : i8
hw.module @Narrow(in %clk : !seq.clock, in %foldscout_EN : i1, in %load : i1, in %wa : i8, in %wb : i7, out o : i8) {
  %false = hw.constant false
  %r = seq.firreg %4 clock %clk : i8
  %0 = comb.mux %load, %wa, %r : i8
  %1 = comb.extract %r from 0 : (i8) -> i7
  %2 = comb.mux %load, %wb, %1 : i7
  %3 = comb.concat %false, %2 : i1, i7
  %4 = comb.mux %foldscout_EN, %0, %3 : i8
  hw.output %r : i8
}
