// A multicycle class (foldsim-fold-static `multicycle`) whose logic holds a
// wire: an SV attribute keeps it though nothing reads it. A wire is a named
// value of the path, not its end: the class still evaluates over 6 host
// cycles, the wire kept, and nothing else changes (the same leaf without the
// wire builds the same schedule).
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-fold-static{module=Top stage-levels=2 multicycle=Leaf})' 2>&1 | FileCheck %s
// RUN: grep -v hw.wire %s | foldsim-opt --pass-pipeline='builtin.module(foldsim-fold-static{module=Top stage-levels=2 multicycle=Leaf})' 2>&1 | FileCheck %s --check-prefix=NOWIRE
// CHECK-NOT: error
// CHECK: Leaf x2 state gap 7 stages 7 multicycle 6
// CHECK: Leaf multicycle 6: 16 capture bits (2 registers), 8 end bits (1 registers)
// CHECK: hw.wire {{%.+}} {sv.attributes = [#sv.attribute<"note" = "\22x\22">]} : i8
// NOWIRE: Leaf x2 state gap 7 stages 7 multicycle 6
// NOWIRE: Leaf multicycle 6: 16 capture bits (2 registers), 8 end bits (1 registers)

hw.module @Leaf(in %clk : !seq.clock, in %d : i8, out q : i8) {
  %r = seq.firreg %n clock %clk : i8
  %m = comb.mul %r, %d : i8
  %a = comb.add %m, %d : i8
  %n = comb.mul %a, %r : i8
  %seen = hw.wire %a {sv.attributes = [#sv.attribute<"note" = "\22x\22">]} : i8
  hw.output %r : i8
}
hw.module @Top(in %clk : !seq.clock, in %x : i8, out y : i8) {
  %a = hw.instance "l0" @Leaf(clk: %clk: !seq.clock, d: %x: i8) -> (q: i8)
  %b = hw.instance "l1" @Leaf(clk: %clk: !seq.clock, d: %a: i8) -> (q: i8)
  hw.output %b : i8
}
