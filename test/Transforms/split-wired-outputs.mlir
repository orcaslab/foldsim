// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-split-wired-outputs{ports=Side:req,Side:one,Ctl:s},canonicalize)' 2> %t.rpt | FileCheck %s
// RUN: FileCheck %s --check-prefix=RPT < %t.rpt
// Outputs put together by wiring, a port a field: Side's `req`, an array of
// two words {rw, data, tag} of the class Unit's results (a field a run of
// consecutive bits of one value, counted from the low bit; the tag of u0
// taken in two pieces of one result is one field), and `one`, a single
// value (one field, renamed alike). `own` is not named: kept. Each instance
// of Side puts the old value back together for what reads it. Ctl's `s`, of
// struct type, is cut into its leaf fields by name (a nested struct's too),
// what Side reads of it then the fields themselves.
// RPT: split-wired-outputs: Ctl s 3
// RPT: split-wired-outputs: Side req 6
// RPT: split-wired-outputs: Side one 1
// CHECK-LABEL: hw.module @Ctl
// CHECK-SAME: out s_m : i4, out s_inner_a : i2, out s_inner_b : i1
// CHECK: hw.output %{{.+}}, %{{.+}}, %{{.+}} : i4, i2, i1
// CHECK-LABEL: hw.module @Side
// CHECK-SAME: out req_0 : i3, out req_1 : i8, out req_2 : i1, out req_3 : i3, out req_4 : i8, out req_5 : i1, out one_0 : i4, out own : i2, out m : i4, out b : i1
// CHECK: %cu.s_m, %cu.s_inner_a, %cu.s_inner_b = hw.instance "cu" @Ctl
// CHECK: hw.output %u0.tag, %u0.data, %u0.rw, %u1.tag, %u1.data, %u1.rw, %u1.data4, %{{.+}}, %cu.s_m, %cu.s_inner_b : i3, i8, i1, i3, i8, i1, i4, i2, i4, i1
// CHECK-LABEL: hw.module @Top
// CHECK: %side.req_0, %side.req_1, %side.req_2, %side.req_3, %side.req_4, %side.req_5, %side.one_0, %side.own, %side.m, %side.b = hw.instance "side" @Side
// CHECK: comb.concat %side.req_5, %side.req_4, %side.req_3, %side.req_2, %side.req_1, %side.req_0 : i1, i8, i3, i1, i8, i3
hw.module @Unit(in %x : i8, out rw : i1, out data : i8, out tag : i3, out data4 : i4) {
  %0 = comb.extract %x from 0 : (i8) -> i1
  %1 = comb.extract %x from 1 : (i8) -> i3
  %2 = comb.extract %x from 4 : (i8) -> i4
  hw.output %0, %x, %1, %2 : i1, i8, i3, i4
}
hw.module @Ctl(in %x : i8, out s : !hw.struct<m: i4, inner: !hw.struct<a: i2, b: i1>>) {
  %0 = comb.extract %x from 0 : (i8) -> i4
  %1 = comb.extract %x from 4 : (i8) -> i2
  %2 = comb.extract %x from 7 : (i8) -> i1
  %in = hw.struct_create (%1, %2) : !hw.struct<a: i2, b: i1>
  %s = hw.struct_create (%0, %in) : !hw.struct<m: i4, inner: !hw.struct<a: i2, b: i1>>
  hw.output %s : !hw.struct<m: i4, inner: !hw.struct<a: i2, b: i1>>
}
hw.module @Side(in %x : i8, in %y : i8, out req : !hw.array<2xi12>, out one : i4, out own : i2, out m : i4, out b : i1) {
  %cu.s = hw.instance "cu" @Ctl(x: %y: i8) -> (s: !hw.struct<m: i4, inner: !hw.struct<a: i2, b: i1>>)
  %sb = hw.bitcast %cu.s : (!hw.struct<m: i4, inner: !hw.struct<a: i2, b: i1>>) -> i7
  %m = comb.extract %sb from 3 : (i7) -> i4
  %b = comb.extract %sb from 0 : (i7) -> i1
  %u0.rw, %u0.data, %u0.tag, %u0.data4 = hw.instance "u0" @Unit(x: %x: i8) -> (rw: i1, data: i8, tag: i3, data4: i4)
  %u1.rw, %u1.data, %u1.tag, %u1.data4 = hw.instance "u1" @Unit(x: %y: i8) -> (rw: i1, data: i8, tag: i3, data4: i4)
  %t_hi = comb.extract %u0.tag from 1 : (i3) -> i2
  %t_lo = comb.extract %u0.tag from 0 : (i3) -> i1
  %e0 = comb.concat %u0.rw, %u0.data, %t_hi, %t_lo : i1, i8, i2, i1
  %e1 = comb.concat %u1.rw, %u1.data, %u1.tag : i1, i8, i3
  %arr = hw.array_create %e1, %e0 : i12
  %own = comb.extract %x from 0 : (i8) -> i2
  hw.output %arr, %u1.data4, %own, %m, %b : !hw.array<2xi12>, i4, i2, i4, i1
}
hw.module @Top(in %x : i8, in %y : i8, out o : !hw.array<2xi12>, out p : i4, out q : i2, out r : i4, out t : i1) {
  %side.req, %side.one, %side.own, %side.m, %side.b = hw.instance "side" @Side(x: %x: i8, y: %y: i8) -> (req: !hw.array<2xi12>, one: i4, own: i2, m: i4, b: i1)
  hw.output %side.req, %side.one, %side.own, %side.m, %side.b : !hw.array<2xi12>, i4, i2, i4, i1
}
