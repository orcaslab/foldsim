// REQUIRES: profile
// RUN: rm -f %t.json && foldsim-opt %s --pass-pipeline='builtin.module(foldsim-lift-counters{watch report=%t.json})' | FileCheck %s --check-prefix=WATCH
// RUN: FileCheck %s --check-prefix=REPORT < %t.json
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-lift-counters{cut})' | FileCheck %s --check-prefix=CUT

// A struct register whose fields count (`n` by an event, `m` down by two)
// beside one that does not (`v`, a value loaded), read out only, through a
// bitcast, onto `q`. watch: the register stays the target's (kind reg),
// its type kept. cut: its readout reads a zero of its type (a bitcast of an
// integer's zero; a struct has no integer constant) and it is lifted with
// the dead (kind cnt).
hw.module @M(in %clk : !seq.clock, in %rst : i1, in %e : i1, in %d : i4, out q : i14) {
  %c0 = hw.aggregate_constant [0 : i6, 0 : i4, 0 : i4] : !hw.struct<n: i6, m: i4, v: i4>
  %c1_i6 = hw.constant 1 : i6
  %c2_i4 = hw.constant 2 : i4
  %n = hw.struct_extract %s["n"] : !hw.struct<n: i6, m: i4, v: i4>
  %n1 = comb.add %n, %c1_i6 : i6
  %nn = comb.mux %e, %n1, %n : i6
  %m = hw.struct_extract %s["m"] : !hw.struct<n: i6, m: i4, v: i4>
  %m1 = comb.sub %m, %c2_i4 : i4
  %new = hw.struct_create (%nn, %m1, %d) : !hw.struct<n: i6, m: i4, v: i4>
  %next = comb.mux %rst, %c0, %new : !hw.struct<n: i6, m: i4, v: i4>
  %s = seq.firreg %next clock %clk : !hw.struct<n: i6, m: i4, v: i4>
  %q = hw.bitcast %s : (!hw.struct<n: i6, m: i4, v: i4>) -> i14
  hw.output %q : i14
}
// WATCH: %foldsim_obs_reg__s = seq.firreg %{{.*}} : !hw.struct<n: i6, m: i4, v: i4>
// WATCH: hw.bitcast %foldsim_obs_reg__s
// (The counting fields, each at its bits: the first field highest.)
// REPORT: "fields": [
// REPORT: "field": "m",
// REPORT-NEXT: "lsb": 4,
// REPORT-NEXT: "width": 4
// REPORT: "field": "n",
// REPORT-NEXT: "lsb": 8,
// REPORT-NEXT: "width": 6
// REPORT: "kind": "reg",
// REPORT-NOT: "v"
// CUT-DAG: %foldsim_obs_cnt__s = seq.firreg %{{.*}} : !hw.struct<n: i6, m: i4, v: i4>
// CUT-DAG: %[[Z:.*]] = hw.bitcast %c0_i14 : (i14) -> !hw.struct<n: i6, m: i4, v: i4>
// CUT-DAG: %[[Q:.*]] = hw.bitcast %[[Z]] : (!hw.struct<n: i6, m: i4, v: i4>) -> i14
// CUT: hw.output %[[Q]] : i14
