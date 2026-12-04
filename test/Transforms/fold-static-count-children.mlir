// REQUIRES: foldscout
// runtime-counts, nested: a count of each parent's children needs the same
// number under every parent. Two cores of two leaves and one of one (another
// netlist with the same logic's model): refused by name. With the cores
// alike, the count is of the leaves under each.
// RUN: not foldsim-opt %s --pass-pipeline="builtin.module(foldsim-fold-static{module=Top schedule-only nest runtime-counts=Leaf:1})" -o /dev/null 2>&1 | FileCheck %s
// RUN: sed 's/@Small(clk:/@Core(clk:/' %s > %t.mlir
// RUN: foldsim-opt %t.mlir --pass-pipeline="builtin.module(foldsim-fold-static{module=Top schedule-only nest runtime-counts=Leaf:1 report=%t.rpt})" -o /dev/null 2>&1
// RUN: FileCheck %s --check-prefix=ALIKE < %t.rpt
// CHECK: runtime-counts: model 'Leaf' has not the same number of instances under every 'Core_model'
// ALIKE: runtime count Leaf: 1..2 under each of 3 Core_model
// ALIKE-NEXT: count 1: frame
// ALIKE-NEXT: count 2: frame
hw.module @Leaf(in %clk : !seq.clock, in %d : i8, out q : i8) {
  %r = seq.firreg %d clock %clk : i8
  %0 = comb.add %d, %r : i8
  hw.output %0 : i8
}
hw.module private @Core_model(in %clk : !seq.clock, in %x : i8, in %last : i8, out o : i8) {
  %0 = comb.xor %last, %x : i8
  %acc = seq.firreg %0 clock %clk : i8
  %1 = comb.add %acc, %last : i8
  hw.output %1 : i8
}
hw.module @Core(in %clk : !seq.clock, in %x : i8, out o : i8) attributes {foldsim.netlist} {
  %g_0.l.q = hw.instance "g_0.l" @Leaf(clk: %clk: !seq.clock, d: %x: i8) -> (q: i8)
  %g_1.l.q = hw.instance "g_1.l" @Leaf(clk: %clk: !seq.clock, d: %g_0.l.q: i8) -> (q: i8)
  %logic.o = hw.instance "logic" @Core_model(clk: %clk: !seq.clock, x: %x: i8, last: %g_1.l.q: i8) -> (o: i8)
  hw.output %logic.o : i8
}
hw.module @Small(in %clk : !seq.clock, in %x : i8, out o : i8) attributes {foldsim.netlist} {
  %g_0.l.q = hw.instance "g_0.l" @Leaf(clk: %clk: !seq.clock, d: %x: i8) -> (q: i8)
  %logic.o = hw.instance "logic" @Core_model(clk: %clk: !seq.clock, x: %x: i8, last: %g_0.l.q: i8) -> (o: i8)
  hw.output %logic.o : i8
}
hw.module private @Top_model(in %clk : !seq.clock, in %x : i8, in %first : i8, in %last : i8, out y : i8, out z : i8) {
  hw.output %last, %first : i8, i8
}
hw.module @Top(in %clk : !seq.clock, in %x : i8, out y : i8, out z : i8) attributes {foldsim.netlist} {
  %k_0.core.o = hw.instance "k_0.core" @Core(clk: %clk: !seq.clock, x: %x: i8) -> (o: i8)
  %k_1.core.o = hw.instance "k_1.core" @Core(clk: %clk: !seq.clock, x: %k_0.core.o: i8) -> (o: i8)
  %k_2.core.o = hw.instance "k_2.core" @Small(clk: %clk: !seq.clock, x: %k_1.core.o: i8) -> (o: i8)
  %logic.y, %logic.z = hw.instance "logic" @Top_model(clk: %clk: !seq.clock, x: %x: i8, first: %k_0.core.o: i8, last: %k_2.core.o: i8) -> (y: i8, z: i8)
  hw.output %logic.y, %logic.z : i8, i8
}
