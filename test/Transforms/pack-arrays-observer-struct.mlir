// REQUIRES: profile
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-pack-arrays{model=Leaf})' | FileCheck %s
// FOLDSIM_PROFILE: foldsim-pack-arrays splits a lifted counter of a struct
// type (a dead observer, kind cnt) into a register per field, and keeps
// every field's register: a sampled observer's element is the profile's,
// though nothing in the model reads it (the sweep of element registers no
// output reads would drop both). A plain register that nothing reads is
// still dropped.
// CHECK-LABEL: hw.module @Leaf
// CHECK-DAG: %foldsim_obs_cnt__s.n = seq.firreg
// CHECK-DAG: %foldsim_obs_cnt__s.m = seq.firreg
// CHECK-NOT: %dropme
// CHECK: hw.output
module {
  hw.module @Leaf(in %clk : !seq.clock, in %rst : i1, in %e : i1, in %d : i8, out q : i8) {
    %c0 = hw.aggregate_constant [0 : i6, 0 : i4] : !hw.struct<n: i6, m: i4>
    %c1_i6 = hw.constant 1 : i6
    %n = hw.struct_extract %foldsim_obs_cnt__s["n"] : !hw.struct<n: i6, m: i4>
    %n1 = comb.add %n, %c1_i6 : i6
    %i = hw.struct_inject %foldsim_obs_cnt__s["n"], %n1 : !hw.struct<n: i6, m: i4>
    %x = comb.mux %e, %i, %foldsim_obs_cnt__s : !hw.struct<n: i6, m: i4>
    %next = comb.mux %rst, %c0, %x : !hw.struct<n: i6, m: i4>
    %foldsim_obs_cnt__s = seq.firreg %next clock %clk : !hw.struct<n: i6, m: i4>
    %r = seq.firreg %d clock %clk : i8
    %dropme = seq.firreg %next clock %clk : !hw.struct<n: i6, m: i4>
    %t = seq.firreg %t1 clock %clk {name = "foldsim_obs_tick__t"} : i16
    %c1_i16 = hw.constant 1 : i16
    %t1 = comb.add %t, %c1_i16 : i16
    hw.output %r : i8
  }
  hw.module @Top(in %clk : !seq.clock, in %rst : i1, in %e : i1, in %d : i8, out q : i8) {
    %l.q = hw.instance "l" @Leaf(clk: %clk: !seq.clock, rst: %rst: i1, e: %e: i1, d: %d: i8) -> (q: i8)
    hw.output %l.q : i8
  }
}
