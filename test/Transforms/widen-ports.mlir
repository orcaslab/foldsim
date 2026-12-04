// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-widen-ports{ports=Src:a=5,Dst:k=4,ADst:w=10})' 2> %t.rpt | FileCheck %s
// RUN: FileCheck %s --check-prefix=RPT < %t.rpt
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-widen-ports{ports=Src:b=4})' 2>&1 | FileCheck %s --check-prefix=WIRED
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-widen-ports{ports=Dst:x=9})' 2>&1 | FileCheck %s --check-prefix=ROOT
// A port given more bits than its own, along its link. Src's output `a` (3
// bits, logic) goes through the netlist Mid's port to Dst's input `a` in the
// netlist Top: all of them 5 bits, Src zero-extending what it gave, Dst
// reading the 3 bits it had (named in foldsim.widened_inputs). Dst's input
// `k`, tied to a constant in Top: the constant at 4 bits. Src's `b` reaches
// Dst through a concat in Top (wiring that is no straight connection), and
// Dst's `x` is fed by Top's own port, the design's root: both refused.
// An array port (ADst's `w`, two words of 4 bits) becomes the word of the
// most bits, as does ASrc's word that ATop casts to it: the cast is gone.
// RPT-DAG: widen-ports: ADst w 8 -> 10
// RPT-DAG: widen-ports: ASrc w 8 -> 10
// RPT-DAG: widen-ports: Src a 3 -> 5
// RPT-DAG: widen-ports: Mid a 3 -> 5
// RPT-DAG: widen-ports: Dst a 3 -> 5
// RPT-DAG: widen-ports: Dst k 2 -> 4
// CHECK-LABEL: hw.module @Src(in %x : i8, out a : i5, out b : i2)
// CHECK: %[[A:.+]] = comb.extract %x from 0 : (i8) -> i3
// CHECK: %[[Z:.+]] = comb.concat %{{.+}}, %[[A]] : i2, i3
// CHECK: hw.output %[[Z]], %{{.+}} : i5, i2
// CHECK-LABEL: hw.module @Dst(in %a : i5, in %k : i4, in %bb : i3, in %x : i8, out y : i8)
// CHECK-SAME: foldsim.widened_inputs = ["a=3", "k=2"]
// CHECK-DAG: comb.extract %a from 0 : (i5) -> i3
// CHECK-DAG: comb.extract %k from 0 : (i4) -> i2
// CHECK-LABEL: hw.module @Mid(in %x : i8, out a : i5, out b : i2)
// CHECK: %s.a, %s.b = hw.instance "s" @Src(x: %x: i8) -> (a: i5, b: i2)
// CHECK: hw.output %s.a, %s.b : i5, i2
// CHECK-LABEL: hw.module @Top
// CHECK: %m.a, %m.b = hw.instance "m" @Mid(x: %x: i8) -> (a: i5, b: i2)
// CHECK: hw.instance "d" @Dst(a: %m.a: i5, k: %{{.+}}: i4, bb: %{{.+}}: i3, x: %x: i8)
// CHECK-LABEL: hw.module @ASrc(in %x : i8, out w : i10)
// CHECK-LABEL: hw.module @ADst(in %w : i10, out y : i4)
// CHECK: %[[L:.+]] = comb.extract %w from 0 : (i10) -> i8
// CHECK: hw.bitcast %[[L]] : (i8) -> !hw.array<2xi4>
// CHECK-LABEL: hw.module @ATop
// CHECK: %s.w = hw.instance "s" @ASrc(x: %x: i8) -> (w: i10)
// CHECK-NOT: hw.bitcast
// CHECK: hw.instance "d" @ADst(w: %s.w: i10)
// WIRED: foldsim-widen-ports: port 'b' of 'Mid': its link passes through wiring in 'Top' (not a straight connection: not supported)
// ROOT: foldsim-widen-ports: port 'x' of 'Top': a port of the design's root has more bits at another value than at the largest
hw.module @Src(in %x : i8, out a : i3, out b : i2) {
  %0 = comb.extract %x from 0 : (i8) -> i3
  %1 = comb.extract %x from 3 : (i8) -> i2
  hw.output %0, %1 : i3, i2
}
hw.module @Dst(in %a : i3, in %k : i2, in %bb : i3, in %x : i8, out y : i8) {
  %0 = comb.concat %a, %k, %bb : i3, i2, i3
  %1 = comb.xor %0, %x : i8
  hw.output %1 : i8
}
hw.module @Mid(in %x : i8, out a : i3, out b : i2) attributes {foldsim.netlist} {
  %s.a, %s.b = hw.instance "s" @Src(x: %x: i8) -> (a: i3, b: i2)
  hw.output %s.a, %s.b : i3, i2
}
hw.module @Top(in %x : i8, out y : i8) attributes {foldsim.netlist} {
  %m.a, %m.b = hw.instance "m" @Mid(x: %x: i8) -> (a: i3, b: i2)
  %c = hw.constant 2 : i2
  %f = hw.constant false
  %w = comb.concat %f, %m.b : i1, i2
  %d.y = hw.instance "d" @Dst(a: %m.a: i3, k: %c: i2, bb: %w: i3, x: %x: i8) -> (y: i8)
  hw.output %d.y : i8
}
hw.module @ASrc(in %x : i8, out w : i8) {
  hw.output %x : i8
}
hw.module @ADst(in %w : !hw.array<2xi4>, out y : i4) {
  %t = hw.constant true
  %0 = hw.array_get %w[%t] : !hw.array<2xi4>, i1
  hw.output %0 : i4
}
hw.module @ATop(in %x : i8, out y : i4) attributes {foldsim.netlist} {
  %s.w = hw.instance "s" @ASrc(x: %x: i8) -> (w: i8)
  %0 = hw.bitcast %s.w : (i8) -> !hw.array<2xi4>
  %d.y = hw.instance "d" @ADst(w: %0: !hw.array<2xi4>) -> (y: i4)
  hw.output %d.y : i4
}
