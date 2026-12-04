// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-model-wiring{inputs=Top:Side:rdy,Top:Cell:a reader})' 2> %t.rpt | FileCheck %s
// RUN: FileCheck %s --check-prefix=RPT < %t.rpt
// Wiring into an instance's input made in the READER (reader): Side, the
// only instance of its module, takes the wiring's source -- the port `ready`
// of Top, a word -- in place of its port `rdy` and cuts its bit itself. Side
// is a netlist: the wiring is its own, and goes on into the instances that
// read it there -- Lsu (one instance: its input `r` is the source `ready`,
// the extract in its logic) and Side's own model (its input `rdy`). No value
// passes through Top's model. Cell has two instances: its inputs stay the
// holder's model's.
// RPT: model-wiring: Top side rdy (in Side)
// RPT-DAG: model-wiring: Side lsu r (in Lsu)
// RPT-DAG: model-wiring: Side logic rdy (in Side_model)
// RPT: model-wiring: Top c0 a
// CHECK-LABEL: hw.module @Lsu(in %x : i4, in %ready : i2, out q : i4)
// CHECK: %[[B:.+]] = comb.extract %ready from 1 : (i2) -> i1
// CHECK: comb.mux %[[B]], %x
// CHECK-LABEL: hw.module private @Side_model(in %x : i4, in %ready : i2, out o : i1)
// CHECK: comb.extract %ready from 1 : (i2) -> i1
// CHECK-LABEL: hw.module @Side(in %x : i4, in %ready : i2, out q : i4, out o : i1)
// CHECK: hw.instance "logic" @Side_model(x: %x: i4, ready: %ready: i2)
// CHECK: hw.instance "lsu" @Lsu(x: %x: i4, ready: %ready: i2)
// CHECK-LABEL: hw.module private @Top_model(in %x : i4, in %ready : i2, out o : i4, out c0_a : i4, out c1_a : i4)
// CHECK-LABEL: hw.module @Top
// CHECK: hw.instance "side" @Side(x: %x: i4, ready: %ready: i2)
hw.module @Lsu(in %x : i4, in %r : i1, out q : i4) {
  %c0 = hw.constant 0 : i4
  %0 = comb.mux %r, %x, %c0 : i4
  hw.output %0 : i4
}
hw.module private @Side_model(in %x : i4, in %rdy : i1, out o : i1) {
  %0 = comb.extract %x from 0 : (i4) -> i1
  %1 = comb.and %0, %rdy : i1
  hw.output %1 : i1
}
hw.module @Side(in %x : i4, in %rdy : i1, out q : i4, out o : i1) attributes {foldsim.netlist} {
  %logic.o = hw.instance "logic" @Side_model(x: %x: i4, rdy: %rdy: i1) -> (o: i1)
  %lsu.q = hw.instance "lsu" @Lsu(x: %x: i4, r: %rdy: i1) -> (q: i4)
  hw.output %lsu.q, %logic.o : i4, i1
}
hw.module @Cell(in %a : i4, in %b : i4, out q : i4) {
  %0 = comb.add %a, %b : i4
  hw.output %0 : i4
}
hw.module private @Top_model(in %x : i4, out o : i4) {
  hw.output %x : i4
}
hw.module @Top(in %x : i4, in %ready : i2, out o : i4, out p : i4, out s : i1) attributes {foldsim.netlist} {
  %logic.o = hw.instance "logic" @Top_model(x: %x: i4) -> (o: i4)
  %0 = comb.extract %ready from 1 : (i2) -> i1
  %side.q, %side.o = hw.instance "side" @Side(x: %x: i4, rdy: %0: i1) -> (q: i4, o: i1)
  %1 = comb.concat %ready, %ready : i2, i2
  %c0.q = hw.instance "c0" @Cell(a: %1: i4, b: %x: i4) -> (q: i4)
  %c1.q = hw.instance "c1" @Cell(a: %1: i4, b: %side.q: i4) -> (q: i4)
  %2 = comb.xor %c0.q, %c1.q : i4
  hw.output %logic.o, %2, %side.o : i4, i4, i1
}
