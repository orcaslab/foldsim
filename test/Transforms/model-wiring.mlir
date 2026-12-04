// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-model-wiring{inputs=Row:Cell:a})' 2> %t.rpt | FileCheck %s
// RUN: FileCheck %s --check-prefix=RPT < %t.rpt
// Wiring into an instance's input moved into the module's model: the input
// `a` of every Cell in Row. lane_0's is wiring of a port the model takes
// (its input inside) and of a port it does not (a new input, named for the
// port); lane_1's is already the model's; lane_2's reads the model's own
// output and another instance's result (a new input `lane_0_q`). The new
// outputs come where foldsim-extract-models has an instance's inputs: after
// the module's own, the instances in order.
// RPT: model-wiring: Row lane_0 a
// RPT: model-wiring: Row lane_2 a
// CHECK-LABEL: hw.module @Cell
// CHECK-LABEL: hw.module private @Row_model(in %x : i4, in %y : i2, in %lane_0_q : i4, out o : i4, out lane_0_a : i4, out lane_1_a : i4, out lane_2_a : i4)
// CHECK: %[[P:.+]] = comb.extract %x from 2 : (i4) -> i2
// CHECK: %[[A0:.+]] = comb.concat %y, %[[P]] : i2, i2
// CHECK: %[[A2:.+]] = comb.xor %[[N:.+]], %lane_0_q : i4
// CHECK: hw.output %x, %[[A0]], %[[N]], %[[A2]] : i4, i4, i4, i4
// CHECK-LABEL: hw.module @Row
// CHECK: %logic.o, %logic.lane_0_a, %logic.lane_1_a, %logic.lane_2_a = hw.instance "logic" @Row_model(x: %x: i4, y: %y: i2, lane_0_q: %lane_0.q: i4)
// CHECK: hw.instance "lane_0" @Cell(a: %logic.lane_0_a: i4, b: %x: i4)
// CHECK: hw.instance "lane_1" @Cell(a: %logic.lane_1_a: i4, b: %x: i4)
// CHECK: hw.instance "lane_2" @Cell(a: %logic.lane_2_a: i4, b: %x: i4)
hw.module @Cell(in %a : i4, in %b : i4, out q : i4) {
  %0 = comb.add %a, %b : i4
  hw.output %0 : i4
}
hw.module private @Row_model(in %x : i4, out o : i4, out lane_1_a : i4) {
  %c1 = hw.constant 1 : i4
  %0 = comb.add %x, %c1 : i4
  hw.output %x, %0 : i4, i4
}
hw.module @Row(in %x : i4, in %y : i2, out o : i4, out p : i4) {
  %logic.o, %logic.lane_1_a = hw.instance "logic" @Row_model(x: %x: i4) -> (o: i4, lane_1_a: i4)
  %0 = comb.extract %x from 2 : (i4) -> i2
  %1 = comb.concat %y, %0 : i2, i2
  %lane_0.q = hw.instance "lane_0" @Cell(a: %1: i4, b: %x: i4) -> (q: i4)
  %lane_1.q = hw.instance "lane_1" @Cell(a: %logic.lane_1_a: i4, b: %x: i4) -> (q: i4)
  %2 = comb.xor %logic.lane_1_a, %lane_0.q : i4
  %lane_2.q = hw.instance "lane_2" @Cell(a: %2: i4, b: %x: i4) -> (q: i4)
  hw.output %logic.o, %lane_2.q : i4, i4
}
