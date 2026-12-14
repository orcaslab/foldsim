// RUN: foldsim-opt %s --foldsim-firrtl-to-hw | FileCheck %s

// What foldsim-firrtl-to-hw leaves of firtool --ir-hw --lower-to-core: the
// design without its prints, assertions and stops (with the formats, streams,
// clock conversions and logic only they read), without its OM classes and
// Emit ops; a DPI call and the logic the design reads stay, and so do the
// registers, memories and instances.

// CHECK-NOT: om.
// CHECK-NOT: emit.
// CHECK-LABEL: hw.module @Top
// CHECK-NOT: sim.fmt
// CHECK-NOT: sim.triggered
// CHECK-NOT: sim.proc.print
// CHECK-NOT: sim.clocked_terminate
// CHECK-NOT: verif.
// CHECK-NOT: seq.from_clock
// CHECK-DAG: %r = seq.firreg %[[NEXT:.+]] clock %clock reset sync %reset, %c0_i8 : i8
// CHECK-DAG: %[[NEXT]] = comb.add %r, %in : i8
// CHECK-DAG: %m = seq.firmem 1, 1, undefined, port_order : <16 x 8>
// CHECK-DAG: seq.firmem.read_port %m[%in4], clock %clock
// CHECK-DAG: sim.func.dpi.call @mix(%r) : (i8) -> i8
// CHECK-DAG: hw.instance "leaf" @Leaf
// CHECK-NOT: comb.icmp
// CHECK: hw.output
// CHECK-NOT: om.
// CHECK-NOT: emit.

sim.func.dpi private @mix(in %a : i8, return r : i8)
hw.module private @Leaf(in %clock : !seq.clock, in %x : i8, out y : i8) {
  %y = seq.firreg %x clock %clock : i8
  hw.output %y : i8
}
hw.module @Top(in %clock : !seq.clock, in %reset : i1, in %in : i8, in %in4 : i4, out out : i8, out rd : i8, out d : i8, out l : i8) {
  %c0_i8 = hw.constant 0 : i8
  %c3_i8 = hw.constant 3 : i8
  %true = hw.constant true
  %r = seq.firreg %0 clock %clock reset sync %reset, %c0_i8 : i8
  %0 = comb.add %r, %in : i8
  %m = seq.firmem 1, 1, undefined, port_order : <16 x 8>
  %1 = seq.firmem.read_port %m[%in4], clock %clock : <16 x 8>
  seq.firmem.write_port %m[%in4] = %r, clock %clock enable %true : <16 x 8>
  %2 = sim.func.dpi.call @mix(%r) : (i8) -> i8
  %leaf.y = hw.instance "leaf" @Leaf(clock: %clock: !seq.clock, x: %r: i8) -> (y: i8)
  // a printf
  %lit = sim.fmt.literal "r = "
  %dec = sim.fmt.dec %r : i8
  %msg = sim.fmt.concat (%lit, %dec)
  %err = sim.stderr_stream
  %clk = seq.from_clock %clock
  sim.triggered %clock if %reset {
    sim.proc.print %msg to %err
  }
  // an assert, and a stop
  %ok = comb.icmp ult %r, %c3_i8 : i8
  verif.clocked_assert %ok if %true, posedge %clk : i1
  sim.clocked_terminate %clock, %reset, success, verbose
  hw.output %r, %1, %2, %leaf.y : i8, i8, i8, i8
}
om.class @Top_Class(%basepath: !om.basepath) {
  om.class.fields
}
emit.file "x.txt" {
  emit.verbatim "x"
}
