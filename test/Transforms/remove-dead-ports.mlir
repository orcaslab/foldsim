// RUN: foldsim-opt %s --pass-pipeline="builtin.module(foldsim-remove-dead-ports{top=Top})" | FileCheck %s

// Dead state across module boundaries. Child (two instances) hands back on
// `y` a register of its input `b`; Top's only reader of `c.y` is a counter
// no output observes, and `d.y` has no reader: `y` is dead in both
// instances, so are Child's register `s` and input `b`, and Top's register
// `q` that only fed `b`. foldsim-remove-dead-state, a module at a time,
// keeps all of it (every port is live to it). `x` stays: `c.x` and `d.x`
// reach Top's outputs; the clock input stays though nothing would read it.
// Top's ports stay (`top`), as do those of an instance with a symbol (Keep)
// and of a module outside the design (Ext).

// CHECK-LABEL: hw.module private @Child(in %clock : !seq.clock, in %a : i8, out x : i8)
// CHECK-NEXT:    %r = seq.firreg %a clock %clock : i8
// CHECK-NEXT:    hw.output %r : i8
hw.module private @Child(in %clock : !seq.clock, in %a : i8, in %b : i8, out x : i8, out y : i8) {
  %r = seq.firreg %a clock %clock : i8
  %s = seq.firreg %b clock %clock : i8
  %t = comb.add %s, %r : i8
  hw.output %r, %t : i8, i8
}

// CHECK-LABEL: hw.module private @Keep(in %clock : !seq.clock, in %a : i8, in %b : i8, out x : i8)
hw.module private @Keep(in %clock : !seq.clock, in %a : i8, in %b : i8, out x : i8) {
  %r = seq.firreg %a clock %clock : i8
  hw.output %r : i8
}

hw.module.extern private @Ext(in %a : i8, out x : i8)

// CHECK-LABEL: hw.module @Top(in %clock : !seq.clock, in %i : i8, in %unused : i8, out o : i8, out p : i8)
// CHECK-NOT:     seq.firreg %i
// CHECK:         %c.x = hw.instance "c" @Child(clock: %clock: !seq.clock, a: %i: i8) -> (x: i8)
// CHECK-NEXT:    %d.x = hw.instance "d" @Child(clock: %clock: !seq.clock, a: %i: i8) -> (x: i8)
// CHECK-NEXT:    %k.x = hw.instance "k" sym @k @Keep(clock: %clock: !seq.clock, a: %i: i8, b: %i: i8) -> (x: i8)
// CHECK-NEXT:    %e.x = hw.instance "e" @Ext(a: %i: i8) -> (x: i8)
// CHECK-NOT:     seq.firreg
// CHECK:         hw.output
hw.module @Top(in %clock : !seq.clock, in %i : i8, in %unused : i8, out o : i8, out p : i8) {
  %q = seq.firreg %i clock %clock : i8
  %c.x, %c.y = hw.instance "c" @Child(clock: %clock: !seq.clock, a: %i: i8, b: %q: i8) -> (x: i8, y: i8)
  %d.x, %d.y = hw.instance "d" @Child(clock: %clock: !seq.clock, a: %i: i8, b: %i: i8) -> (x: i8, y: i8)
  %k.x = hw.instance "k" sym @k @Keep(clock: %clock: !seq.clock, a: %i: i8, b: %i: i8) -> (x: i8)
  %e.x = hw.instance "e" @Ext(a: %i: i8) -> (x: i8)
  %cnt = seq.firreg %inc clock %clock : i8
  %inc = comb.add %cnt, %c.y : i8
  %0 = comb.add %c.x, %d.x : i8
  hw.output %0, %0 : i8, i8
}

