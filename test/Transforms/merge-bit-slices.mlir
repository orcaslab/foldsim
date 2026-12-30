// RUN: foldsim-opt %s --pass-pipeline='builtin.module(hw.module(foldsim-merge-bit-slices),canonicalize,cse)' | FileCheck %s

// A per-bit result select (a generate loop over the bits): bits 3..2 are
// mux(t, mux(s, w | x[k], ~w & y[k]), e[k]), bits 1..0 mux(t, l[k+1], e[k]).
// Merged, one 4-bit mux on t, its true arm a 2-bit mux on s over word-level
// or/and (w and ~w replicated) and a slice of l; no 1-bit mux is left.
// CHECK-LABEL: hw.module @PerBit(
// CHECK-NOT:     comb.mux {{.*}} : i1
// CHECK-DAG:     comb.mux %s, {{.*}} : i2
// CHECK-DAG:     comb.mux %t, {{.*}} : i4
// CHECK-NOT:     comb.mux {{.*}} : i1
// CHECK:         hw.output
hw.module @PerBit(in %t : i1, in %s : i1, in %w : i1, in %x : i4, in %y : i4,
                  in %l : i5, in %e : i4, out o : i4) {
  %true = hw.constant true
  %nw = comb.xor %w, %true : i1
  %x3 = comb.extract %x from 3 : (i4) -> i1
  %x2 = comb.extract %x from 2 : (i4) -> i1
  %y3 = comb.extract %y from 3 : (i4) -> i1
  %y2 = comb.extract %y from 2 : (i4) -> i1
  %o3 = comb.or %w, %x3 : i1
  %o2 = comb.or %w, %x2 : i1
  %a3 = comb.and %nw, %y3 : i1
  %a2 = comb.and %nw, %y2 : i1
  %h3 = comb.mux %s, %o3, %a3 : i1
  %h2 = comb.mux %s, %o2, %a2 : i1
  %l2 = comb.extract %l from 2 : (i5) -> i1
  %l1 = comb.extract %l from 1 : (i5) -> i1
  %e3 = comb.extract %e from 3 : (i4) -> i1
  %e2 = comb.extract %e from 2 : (i4) -> i1
  %e1 = comb.extract %e from 1 : (i4) -> i1
  %e0 = comb.extract %e from 0 : (i4) -> i1
  %b3 = comb.mux %t, %h3, %e3 : i1
  %b2 = comb.mux %t, %h2, %e2 : i1
  %b1 = comb.mux %t, %l2, %e1 : i1
  %b0 = comb.mux %t, %l1, %e0 : i1
  %o = comb.concat %b3, %b2, %b1, %b0 : i1, i1, i1, i1
  hw.output %o : i4
}

// Muxes on different conditions are not one operation: left as they are.
// CHECK-LABEL: hw.module @TwoConditions(
// CHECK-COUNT-2: comb.mux {{.*}} : i1
// CHECK:         comb.concat
hw.module @TwoConditions(in %c : i1, in %d : i1, in %a : i2, in %b : i2, out o : i2) {
  %a1 = comb.extract %a from 1 : (i2) -> i1
  %a0 = comb.extract %a from 0 : (i2) -> i1
  %b1 = comb.extract %b from 1 : (i2) -> i1
  %b0 = comb.extract %b from 0 : (i2) -> i1
  %m1 = comb.mux %c, %a1, %b1 : i1
  %m0 = comb.mux %d, %a0, %b0 : i1
  %o = comb.concat %m1, %m0 : i1, i1
  hw.output %o : i2
}

// A bit used elsewhere too is not merged (that would compute it twice).
// CHECK-LABEL: hw.module @SharedBit(
// CHECK-COUNT-2: comb.mux {{.*}} : i1
// CHECK:         comb.concat
hw.module @SharedBit(in %c : i1, in %a : i2, in %b : i2, out o : i2, out p : i1) {
  %a1 = comb.extract %a from 1 : (i2) -> i1
  %a0 = comb.extract %a from 0 : (i2) -> i1
  %b1 = comb.extract %b from 1 : (i2) -> i1
  %b0 = comb.extract %b from 0 : (i2) -> i1
  %m1 = comb.mux %c, %a1, %b1 : i1
  %m0 = comb.mux %c, %a0, %b0 : i1
  %o = comb.concat %m1, %m0 : i1, i1
  hw.output %o, %m1 : i2, i1
}

// Arms that fold into nothing (unrelated bits): two concatenations of two
// for one of two, no gain, left as they are.
// CHECK-LABEL: hw.module @NoGain(
// CHECK-COUNT-2: comb.mux {{.*}} : i1
// CHECK:         comb.concat
hw.module @NoGain(in %c : i1, in %p : i1, in %q : i1, in %r : i1, in %u : i1, out o : i2) {
  %m1 = comb.mux %c, %p, %q : i1
  %m0 = comb.mux %c, %r, %u : i1
  %o = comb.concat %m1, %m0 : i1, i1
  hw.output %o : i2
}

// Only muxes, ands, ors and xors merge: bit-wise adds or compares are left as
// they are, though one wider op would be smaller.
// CHECK-LABEL: hw.module @OtherOps(
// CHECK-COUNT-2: comb.add {{.*}} : i1
// CHECK-COUNT-2: comb.icmp eq {{.*}} : i1
// CHECK:         comb.concat
hw.module @OtherOps(in %a : i2, in %b : i2, out o : i2, out p : i2) {
  %a1 = comb.extract %a from 1 : (i2) -> i1
  %a0 = comb.extract %a from 0 : (i2) -> i1
  %b1 = comb.extract %b from 1 : (i2) -> i1
  %b0 = comb.extract %b from 0 : (i2) -> i1
  %s1 = comb.add %a1, %b1 : i1
  %s0 = comb.add %a0, %b0 : i1
  %e1 = comb.icmp eq %a1, %b1 : i1
  %e0 = comb.icmp eq %a0, %b0 : i1
  %o = comb.concat %s1, %s0 : i1, i1
  %p = comb.concat %e1, %e0 : i1, i1
  hw.output %o, %p : i2, i2
}

// Ands of one width, one operand shared: an and with its replicate.
// CHECK-LABEL: hw.module @SharedOperand(
// CHECK:         [[R:%.+]] = comb.replicate %g : (i1) -> i3
// CHECK:         [[A:%.+]] = comb.and [[R]], %v : i3
// CHECK:         hw.output [[A]] : i3
hw.module @SharedOperand(in %g : i1, in %v : i3, out o : i3) {
  %v2 = comb.extract %v from 2 : (i3) -> i1
  %v1 = comb.extract %v from 1 : (i3) -> i1
  %v0 = comb.extract %v from 0 : (i3) -> i1
  %a2 = comb.and %g, %v2 : i1
  %a1 = comb.and %g, %v1 : i1
  %a0 = comb.and %g, %v0 : i1
  %o = comb.concat %a2, %a1, %a0 : i1, i1, i1
  hw.output %o : i3
}
