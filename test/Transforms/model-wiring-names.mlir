// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-model-wiring{inputs=Row:Cell:a})' 2> %t.rpt | FileCheck %s
// RUN: FileCheck %s --check-prefix=RPT < %t.rpt
// The ports foldsim-model-wiring makes are named as foldsim-extract-models
// names a model's ports for an instance: the instance's name with every
// character that is no letter, digit or underscore an underscore
// (`g/lane_0.c` is `g_lane_0_c`). An input that is the model's logic at one
// value of a parameter (that pass's output, as `g/lane_1.c`'s here) and
// wiring at another (this pass's) is then one port of one name at both, as
// the count check needs it. The same for an input added for an instance's
// result (`g_lane_0_c_q`).
// And an output of the model read only by wiring that is moved (Cast's
// `g_cast_0_c_a`, the input's value before a cast to its array type, as
// foldsim-extract-models leaves it) gives its place and its name to the
// output made, of the input's type; one that something else reads too
// (`g_cast_1_c_a`, the design's output `r`) stays, the output made named
// apart.
// RPT: model-wiring: Row g/lane_0.c a
// RPT: model-wiring: Row g/lane_2.c a
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-model-wiring{inputs=Top:Cast:a})' | FileCheck %s --check-prefix=CAST
// CAST-LABEL: hw.module private @Top_model(in %x : i2, out g_cast_0_c_a : !hw.array<1xi2>, out g_cast_1_c_a : i2, out g_cast_1_c_a_w0 : !hw.array<1xi2>)
// CAST: %[[N:.+]] = comb.xor %x
// CAST: %[[A:.+]] = hw.bitcast %[[N]] : (i2) -> !hw.array<1xi2>
// CAST: %[[B:.+]] = hw.bitcast %x : (i2) -> !hw.array<1xi2>
// CAST: hw.output %[[A]], %x, %[[B]] : !hw.array<1xi2>, i2, !hw.array<1xi2>
// CAST-LABEL: hw.module @Top
// CAST-NOT: hw.bitcast
// CAST: %logic.g_cast_0_c_a, %logic.g_cast_1_c_a, %logic.g_cast_1_c_a_w0 = hw.instance "logic" @Top_model(x: %x: i2)
// CAST: hw.instance "g/cast_0.c" @Cast(a: %logic.g_cast_0_c_a: !hw.array<1xi2>)
// CAST: hw.instance "g/cast_1.c" @Cast(a: %logic.g_cast_1_c_a_w0: !hw.array<1xi2>)
// CAST: hw.output %{{.+}}, %logic.g_cast_1_c_a : i2, i2
// CHECK-LABEL: hw.module private @Row_model(in %x : i4, in %y : i2, in %g_lane_0_c_q : i4, out o : i4, out g_lane_0_c_a : i4, out g_lane_1_c_a : i4, out g_lane_2_c_a : i4)
// CHECK-LABEL: hw.module @Row
// CHECK: hw.instance "logic" @Row_model(x: %x: i4, y: %y: i2, g_lane_0_c_q: %{{.+}}: i4) -> (o: i4, g_lane_0_c_a: i4, g_lane_1_c_a: i4, g_lane_2_c_a: i4)
hw.module @Cell(in %a : i4, in %b : i4, out q : i4) {
  %0 = comb.add %a, %b : i4
  hw.output %0 : i4
}
hw.module private @Row_model(in %x : i4, out o : i4, out g_lane_1_c_a : i4) {
  %c1 = hw.constant 1 : i4
  %0 = comb.add %x, %c1 : i4
  hw.output %x, %0 : i4, i4
}
hw.module @Row(in %x : i4, in %y : i2, out o : i4, out p : i4) {
  %logic.o, %logic.lane_1_a = hw.instance "logic" @Row_model(x: %x: i4) -> (o: i4, g_lane_1_c_a: i4)
  %0 = comb.extract %x from 2 : (i4) -> i2
  %1 = comb.concat %y, %0 : i2, i2
  %lane_0.q = hw.instance "g/lane_0.c" @Cell(a: %1: i4, b: %x: i4) -> (q: i4)
  %lane_1.q = hw.instance "g/lane_1.c" @Cell(a: %logic.lane_1_a: i4, b: %x: i4) -> (q: i4)
  %2 = comb.xor %logic.lane_1_a, %lane_0.q : i4
  %lane_2.q = hw.instance "g/lane_2.c" @Cell(a: %2: i4, b: %x: i4) -> (q: i4)
  hw.output %logic.o, %lane_2.q : i4, i4
}
hw.module @Cast(in %a : !hw.array<1xi2>, out q : i2) {
  %0 = hw.bitcast %a : (!hw.array<1xi2>) -> i2
  hw.output %0 : i2
}
hw.module private @Top_model(in %x : i2, out g_cast_0_c_a : i2, out g_cast_1_c_a : i2) {
  %c1 = hw.constant 1 : i2
  %0 = comb.xor %x, %c1 : i2
  hw.output %0, %x : i2, i2
}
hw.module @Top(in %x : i2, out o : i2, out r : i2) {
  %logic.a0, %logic.a1 = hw.instance "logic" @Top_model(x: %x: i2) -> (g_cast_0_c_a: i2, g_cast_1_c_a: i2)
  %0 = hw.bitcast %logic.a0 : (i2) -> !hw.array<1xi2>
  %1 = hw.bitcast %logic.a1 : (i2) -> !hw.array<1xi2>
  %c0.q = hw.instance "g/cast_0.c" @Cast(a: %0: !hw.array<1xi2>) -> (q: i2)
  %c1.q = hw.instance "g/cast_1.c" @Cast(a: %1: !hw.array<1xi2>) -> (q: i2)
  %2 = comb.xor %c0.q, %c1.q : i2
  hw.output %2, %logic.a1 : i2, i2
}
