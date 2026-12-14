// RUN: foldsim-opt %s --foldsim-forward-clocks | FileCheck %s

// foldsim-forward-clocks: a clock output that is a clock input as it is
// (Node: directly; Wrap: through a wire and Node's instance) is read at its
// source by every user, and the port goes; a clock made by logic (Gate) is
// left as it is.

// CHECK-LABEL: hw.module private @Node(in %clock : !seq.clock, in %x : i1, out y : i1)
// CHECK: hw.output %x : i1
hw.module private @Node(in %clock : !seq.clock, in %x : i1, out clock_out : !seq.clock, out y : i1) {
  hw.output %clock, %x : !seq.clock, i1
}

// CHECK-LABEL: hw.module private @Wrap(in %c : !seq.clock, in %x : i1)
// CHECK: %n.y = hw.instance "n" @Node(clock: %c: !seq.clock, x: %x: i1) -> (y: i1)
// CHECK: hw.output
// CHECK-LABEL: hw.module private @Gate(in %clock : !seq.clock, in %en : i1, out g : !seq.clock)
hw.module private @Wrap(in %c : !seq.clock, in %x : i1, out o : !seq.clock) {
  %n.clock_out, %n.y = hw.instance "n" @Node(clock: %c: !seq.clock, x: %x: i1) -> (clock_out: !seq.clock, y: i1)
  %w = hw.wire %n.clock_out : !seq.clock
  hw.output %w : !seq.clock
}

hw.module private @Gate(in %clock : !seq.clock, in %en : i1, out g : !seq.clock) {
  %g = seq.clock_gate %clock, %en
  hw.output %g : !seq.clock
}

// CHECK-LABEL: hw.module @Top(
// CHECK: hw.instance "wrap" @Wrap(c: %clk: !seq.clock, x: %x: i1) -> ()
// CHECK: %r1 = seq.firreg %x clock %clk : i1
// CHECK: %r2 = seq.firreg %x clock %clk : i1
// CHECK: %r3 = seq.firreg %x clock %gate.g : i1
hw.module @Top(in %clk : !seq.clock, in %x : i1, out a : i1, out b : i1, out c : i1) {
  %node.clock_out, %node.y = hw.instance "node" @Node(clock: %clk: !seq.clock, x: %x: i1) -> (clock_out: !seq.clock, y: i1)
  %wrap.o = hw.instance "wrap" @Wrap(c: %clk: !seq.clock, x: %x: i1) -> (o: !seq.clock)
  %gate.g = hw.instance "gate" @Gate(clock: %clk: !seq.clock, en: %x: i1) -> (g: !seq.clock)
  %r1 = seq.firreg %x clock %node.clock_out : i1
  %r2 = seq.firreg %x clock %wrap.o : i1
  %r3 = seq.firreg %x clock %gate.g : i1
  hw.output %r1, %r2, %r3 : i1, i1, i1
}


// A clock input every instance ties low (Sink's slow, through Mid) is that
// constant inside, and the port goes; what it clocks keeps its initial value
// (r: zero; p: its preset; m's write port: erased); a register with an
// asynchronous reset on it is left (a); one Mixed instance ties its input to
// the clock, so Mixed keeps the port.

// CHECK-LABEL: hw.module private @Sink(in %clock : !seq.clock, in %x : i8, in %rst : i1, out r : i8, out p : i8, out a : i8, out rd : i8)
// CHECK: %[[LOW:.+]] = seq.const_clock low
// CHECK-NOT: seq.firmem.write_port
// CHECK-DAG: %[[ZERO:.+]] = hw.constant 0 : i8
// CHECK-DAG: %[[FIVE:.+]] = hw.constant 5 : i8
// CHECK-DAG: %a = seq.firreg %x clock %[[LOW]] reset async
// CHECK-DAG: %fast = seq.firreg %x clock %clock : i8
// CHECK-NOT: seq.firmem.write_port
// CHECK: hw.output %{{.+}}, %[[FIVE]], %a,
hw.module private @Sink(in %clock : !seq.clock, in %slow : !seq.clock, in %x : i8, in %rst : i1, out r : i8, out p : i8, out a : i8, out rd : i8) {
  %c0_i8 = hw.constant 0 : i8
  %true = hw.constant true
  %r = seq.firreg %x clock %slow : i8
  %p = seq.firreg %x clock %slow preset 5 : i8
  %a = seq.firreg %x clock %slow reset async %rst, %c0_i8 : i8
  %fast = seq.firreg %x clock %clock : i8
  %m = seq.firmem 0, 1, undefined, port_order : <4 x 8>
  %i = comb.extract %x from 0 : (i8) -> i2
  seq.firmem.write_port %m[%i] = %fast, clock %slow enable %true : <4 x 8>
  %rd = seq.firmem.read_port %m[%i], clock %clock : <4 x 8>
  hw.output %r, %p, %a, %rd : i8, i8, i8, i8
}

// CHECK-LABEL: hw.module private @Mid(in %clock : !seq.clock, in %x : i8, out r : i8)
// CHECK: hw.instance "sink" @Sink(clock: %clock: !seq.clock, x: %x: i8, rst: %false: i1) -> (r: i8, p: i8, a: i8, rd: i8)
hw.module private @Mid(in %clock : !seq.clock, in %slow : !seq.clock, in %x : i8, out r : i8) {
  %false = hw.constant false
  %sink.r, %sink.p, %sink.a, %sink.rd = hw.instance "sink" @Sink(clock: %clock: !seq.clock, slow: %slow: !seq.clock, x: %x: i8, rst: %false: i1) -> (r: i8, p: i8, a: i8, rd: i8)
  hw.output %sink.r : i8
}

// CHECK-LABEL: hw.module private @Mixed(in %clock : !seq.clock, in %slow : !seq.clock, in %x : i8, out r : i8)
hw.module private @Mixed(in %clock : !seq.clock, in %slow : !seq.clock, in %x : i8, out r : i8) {
  %r = seq.firreg %x clock %slow : i8
  hw.output %r : i8
}

// CHECK-LABEL: hw.module @Top2(
// CHECK: hw.instance "mid" @Mid(clock: %clk: !seq.clock, x: %x: i8)
hw.module @Top2(in %clk : !seq.clock, in %x : i8, out a : i8, out b : i8, out c : i8) {
  %low = seq.const_clock low
  %mid.r = hw.instance "mid" @Mid(clock: %clk: !seq.clock, slow: %low: !seq.clock, x: %x: i8) -> (r: i8)
  %m1.r = hw.instance "m1" @Mixed(clock: %clk: !seq.clock, slow: %low: !seq.clock, x: %x: i8) -> (r: i8)
  %m2.r = hw.instance "m2" @Mixed(clock: %clk: !seq.clock, slow: %clk: !seq.clock, x: %x: i8) -> (r: i8)
  hw.output %mid.r, %m1.r, %m2.r : i8, i8, i8
}

// A constant clock made bits, passed through an IO cell (Cell) and made a
// clock again is constant too: Pad's clock input goes.

// CHECK-LABEL: hw.module private @Pad(in %x : i8, out r : i8)
// CHECK: hw.constant 0 : i8
hw.module private @Pad(in %slow : !seq.clock, in %x : i8, out r : i8) {
  %r = seq.firreg %x clock %slow : i8
  hw.output %r : i8
}

hw.module private @Cell(in %pad : i1, out i : i1) {
  hw.output %pad : i1
}

// CHECK-LABEL: hw.module @Top3(
// CHECK: hw.instance "pad" @Pad(x: %x: i8)
hw.module @Top3(in %x : i8, out r : i8) {
  %low = seq.const_clock low
  %bits = seq.from_clock %low
  %cell.i = hw.instance "cell" @Cell(pad: %bits: i1) -> (i: i1)
  %clk = seq.to_clock %cell.i
  %pad.r = hw.instance "pad" @Pad(slow: %clk: !seq.clock, x: %x: i8) -> (r: i8)
  hw.output %pad.r : i8
}
