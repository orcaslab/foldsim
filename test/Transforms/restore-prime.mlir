// RUN: foldsim-opt %s --split-input-file --verify-diagnostics --pass-pipeline="builtin.module(foldsim-restore-prime{top=Top})" | FileCheck %s

// State restore (C10): the design's hold input. Every module that keeps state
// (itself or below it) gains `restore_prime`, its parent passing its own; at 1
// every register keeps its value (next: itself; its reset off), no memory is
// written and no registered read takes a new word; a combinational read and
// a module without state are unchanged.

// CHECK-LABEL: hw.module @Leaf(
// CHECK-SAME: in %restore_prime : i1
// CHECK: %[[NOT:.+]] = comb.xor %restore_prime, %true
// CHECK: %[[NEXT:.+]] = comb.mux %restore_prime, %r, %d
// CHECK: %[[RST:.+]] = comb.and %rst, %[[NOT]]
// CHECK: %r = seq.firreg %[[NEXT]] clock %clk reset sync %[[RST]], %c0_i8
// CHECK: %[[RE:.+]] = comb.and %re, %[[NOT]]
// CHECK: seq.firmem.read_port %mem[%a], clock %clk enable %[[RE]]
// CHECK: seq.firmem.read_port %comb[%a], clock %clk :
// CHECK: %[[WE:.+]] = comb.and %we, %[[NOT]]
// CHECK: seq.firmem.write_port %mem[%a] = %d, clock %clk enable %[[WE]]
// CHECK: seq.firmem.write_port %comb[%a] = %d, clock %clk enable %[[NOT]]
// CHECK-LABEL: hw.module @Pure(
// CHECK-NOT: restore_prime
// CHECK-LABEL: hw.module @Mid(
// CHECK-SAME: in %restore_prime : i1
// CHECK: hw.instance "leaf" @Leaf({{.*}}restore_prime: %restore_prime: i1)
// CHECK: hw.instance "pure" @Pure(
// CHECK-NOT: restore_prime
// CHECK-LABEL: hw.module @Top(
// CHECK-SAME: in %restore_prime : i1
// CHECK: hw.instance "mid" @Mid({{.*}}restore_prime: %restore_prime: i1)
hw.module @Leaf(in %clk : !seq.clock, in %rst : i1, in %d : i8, in %a : i2, in %we : i1, in %re : i1, out q : i8, out p : i8, out o : i8) {
  %c0_i8 = hw.constant 0 : i8
  %r = seq.firreg %d clock %clk reset sync %rst, %c0_i8 : i8
  %mem = seq.firmem 1, 1, undefined, undefined : <4 x 8, mask 1>
  %0 = seq.firmem.read_port %mem[%a], clock %clk enable %re : <4 x 8, mask 1>
  %comb = seq.firmem 0, 1, undefined, undefined : <4 x 8, mask 1>
  %1 = seq.firmem.read_port %comb[%a], clock %clk : <4 x 8, mask 1>
  seq.firmem.write_port %mem[%a] = %d, clock %clk enable %we : <4 x 8, mask 1>
  seq.firmem.write_port %comb[%a] = %d, clock %clk : <4 x 8, mask 1>
  hw.output %r, %0, %1 : i8, i8, i8
}
hw.module @Pure(in %d : i8, out q : i8) {
  hw.output %d : i8
}
hw.module @Mid(in %clk : !seq.clock, in %rst : i1, in %d : i8, out q : i8) {
  %a = hw.constant 1 : i2
  %t = hw.constant true
  %leaf.q, %leaf.p, %leaf.o = hw.instance "leaf" @Leaf(clk: %clk: !seq.clock, rst: %rst: i1, d: %d: i8, a: %a: i2, we: %t: i1, re: %t: i1) -> (q: i8, p: i8, o: i8)
  %pure.q = hw.instance "pure" @Pure(d: %leaf.q: i8) -> (q: i8)
  hw.output %pure.q : i8
}
hw.module @Top(in %clk : !seq.clock, in %rst : i1, in %d : i8, out q : i8) {
  %mid.q = hw.instance "mid" @Mid(clk: %clk: !seq.clock, rst: %rst: i1, d: %d: i8) -> (q: i8)
  hw.output %mid.q : i8
}

// -----

// A register under an enable keeps that form (its enable off under the hold:
// a folded pipeline's stage is still one). A registered read whose address is
// logic of a register's next value (a register retimed into the memory, which
// the design reads combinationally) reads again under the hold, at that
// register's held next value -- its value -- so that its word is the
// restored state's (the report says which reads do).
// RUN: foldsim-opt %s --split-input-file --verify-diagnostics --pass-pipeline="builtin.module(foldsim-restore-prime{top=Top report=%t.json})" > /dev/null
// RUN: FileCheck %s --check-prefix=REPORT < %t.json
// REPORT: "Top": {
// REPORT-DAG: "kept": "hold"
// REPORT-DAG: "retimed": "reread"
// CHECK-LABEL: hw.module @Top(
// CHECK: %[[NOT:.+]] = comb.xor %restore_prime, %true
// CHECK: %[[EN:.+]] = comb.and %en, %[[NOT]]
// CHECK: %[[ENEXT:.+]] = comb.mux %[[EN]], %d, %e
// CHECK: %e = seq.firreg %[[ENEXT]]
// CHECK: %[[HELD:.+]] = comb.mux %restore_prime, %a, %an
// CHECK: %[[ADDR:.+]] = comb.xor %[[HELD]], %c1_i2
// CHECK: seq.firmem.read_port %retimed[%[[ADDR]]], clock %clk :
// CHECK: %[[RE:.+]] = comb.and %en, %[[NOT]]
// CHECK: seq.firmem.read_port %kept[%a], clock %clk enable %[[RE]]
hw.module @Top(in %clk : !seq.clock, in %en : i1, in %d : i8, in %an : i2, out q : i8, out p : i8, out o : i8) {
  %c1_i2 = hw.constant 1 : i2
  %0 = comb.mux %en, %d, %e : i8
  %e = seq.firreg %0 clock %clk : i8
  %a = seq.firreg %an clock %clk : i2
  %1 = comb.xor %an, %c1_i2 : i2
  %retimed = seq.firmem 1, 1, new, undefined : <4 x 8, mask 1>
  %2 = seq.firmem.read_port %retimed[%1], clock %clk : <4 x 8, mask 1>
  %kept = seq.firmem 1, 1, old, undefined : <4 x 8, mask 1>
  %3 = seq.firmem.read_port %kept[%a], clock %clk enable %en : <4 x 8, mask 1>
  hw.output %e, %2, %3 : i8, i8, i8
}

// -----

// Refused by name: a module without a body (its state is not the design's to
// hold) and an asynchronous reset.
hw.module.extern @Box(in %clk : !seq.clock, in %d : i8, out q : i8)
hw.module @Top(in %clk : !seq.clock, in %rst : i1, in %d : i8, out q : i8, out r : i8) {
  // expected-error @+1 {{foldsim-restore-prime: instance 'box' of Box, a module without a body: its state cannot be held}}
  %box.q = hw.instance "box" @Box(clk: %clk: !seq.clock, d: %d: i8) -> (q: i8)
  %c0_i8 = hw.constant 0 : i8
  // expected-error @+1 {{foldsim-restore-prime: register 'r' of Top: an asynchronous reset cannot be held}}
  %r = seq.firreg %d clock %clk reset async %rst, %c0_i8 : i8
  hw.output %box.q, %r : i8, i8
}
