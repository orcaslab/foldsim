// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-ports-like{like=%S/Inputs/form-like.mlir})' | FileCheck %s --check-prefix=PORTS
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-states-like{like=%S/Inputs/form-like.mlir above=n})' | FileCheck %s --check-prefix=STATES
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-open-instances)' | FileCheck %s --check-prefix=OPEN
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-pad-array-reads)' 2>&1 | FileCheck %s --check-prefix=PAD
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-mux-fields,canonicalize)' | FileCheck %s --check-prefix=FIELDS
// The passes that bring two modules to where they can be compared one at a
// time by what they compute (PortsLike.cpp): FoldScout's check that a
// rewrite ahead of its per-value checks made the design it was given.

// foldsim-ports-like. M has, in place of the record port `r` of the other
// file, a port a field, and `o` as a word: it is given `r` and the array
// back, the record taken apart inside and the word cast; Top's instance puts
// the record together of what it gave and reads the word out of the array.
// PORTS-LABEL: hw.module @M(in %clk : !seq.clock, in %r : !hw.struct<id: i4, pay: i8>, in %w : i12, out o : !hw.array<2xi4>, out q : i8)
// PORTS-DAG: %[[ID:.+]] = hw.struct_extract %r["id"]
// PORTS-DAG: %[[PAY:.+]] = hw.struct_extract %r["pay"]
// PORTS-DAG: comb.concat %[[ID]], %[[PAY]], %w
// PORTS: hw.bitcast %{{.+}} : (i8) -> !hw.array<2xi4>
// PORTS-LABEL: hw.module @Top
// PORTS: %[[R:.+]] = hw.struct_create (%id, %pay) : !hw.struct<id: i4, pay: i8>
// PORTS: hw.instance "m" @M(clk: %clk: !seq.clock, r: %[[R]]: !hw.struct<id: i4, pay: i8>, w: %w: i12) -> (o: !hw.array<2xi4>, q: i8)
// PORTS: hw.bitcast %m.o : (!hw.array<2xi4>) -> i8

// foldsim-states-like. S's states in the pieces the other file's S holds
// them in: the word `s` its two pieces from the low bit, the record `a` its
// fields, the array `v` its elements; `n`, which the other holds in 3 bits
// (above=n), those and the two above them a state of their own, given its
// complement. A piece of a select is the select of the pieces.
// STATES-LABEL: hw.module @S
// STATES-DAG: %s__w0 = seq.firreg %{{.+}} clock %clk : i2
// STATES-DAG: %s__w1 = seq.firreg %{{.+}} clock %clk : i6
// STATES-DAG: %a.x = seq.firreg %{{.+}} clock %clk : i4
// STATES-DAG: %a.y = seq.firreg %{{.+}} clock %clk : i4
// STATES-DAG: seq.firreg %{{.+}} clock %clk {name = "v[0]"} : i4
// STATES-DAG: seq.firreg %{{.+}} clock %clk {name = "v[1]"} : i4
// STATES-DAG: %n = seq.firreg %{{.+}} clock %clk : i3
// STATES-DAG: %[[ABOVE:.+]] = seq.firreg %[[NOT:.+]] clock %clk {name = "n:above"} : i2
// STATES-DAG: %[[NOT]] = comb.xor %[[ABOVE]], %{{.+}} : i2
// STATES-DAG: comb.concat %s__w1, %s__w0 : i6, i2
// STATES-DAG: comb.mux %en, %{{.+}}, %{{.+}} : i2
// STATES-DAG: comb.mux %en, %{{.+}}, %{{.+}} : i6
// STATES-NOT: %s = seq.firreg

// foldsim-open-instances. Top's instance of M is its ports: the results
// inputs, the operands outputs, by the instance's and the module's names.
// OPEN-LABEL: hw.module @Top
// OPEN-SAME: in %{{.+}} "m:M.o" : i8, in %{{.+}} "m:M.q" : i8
// OPEN-SAME: out "m:M.clk" : !seq.clock, out "m:M.r_id" : i4, out "m:M.r_pay" : i8, out "m:M.w" : i12
// OPEN-NOT: hw.instance

// foldsim-pad-array-reads. Three elements read at an index of two bits:
// four, the last zeros; a condition.
// PAD: warning: foldsim-pad-array-reads: 'P': an array of 3 elements read at an index of 2 bits: the same while no index passes its array
// PAD: %[[PADDED:.+]] = hw.array_concat %{{.+}}, %t : !hw.array<1xi4>, !hw.array<3xi4>
// PAD: hw.array_get %[[PADDED]][%i] : !hw.array<4xi4>, i2

// foldsim-mux-fields. A select of a word put together of two fields: the
// fields' selects.
// FIELDS-LABEL: hw.module @F
// FIELDS-DAG: %[[HI:.+]] = comb.mux %c, %a, %{{.+}} : i4
// FIELDS-DAG: %[[LO:.+]] = comb.mux %c, %b, %{{.+}} : i4
// FIELDS-DAG: comb.concat %[[HI]], %[[LO]] : i4, i4

hw.module @M(in %clk : !seq.clock, in %r_id : i4, in %r_pay : i8, in %w : i12, out o : i8, out q : i8) {
  %0 = comb.concat %r_id, %r_pay, %w : i4, i8, i12
  %1 = comb.extract %0 from 4 : (i24) -> i8
  hw.output %r_pay, %1 : i8, i8
}
hw.module @Top(in %clk : !seq.clock, in %id : i4, in %pay : i8, in %w : i12, out y : i8) {
  %m.o, %m.q = hw.instance "m" @M(clk: %clk: !seq.clock, r_id: %id: i4, r_pay: %pay: i8, w: %w: i12) -> (o: i8, q: i8)
  %0 = comb.xor %m.o, %m.q : i8
  hw.output %0 : i8
}
hw.module @S(in %clk : !seq.clock, in %d : i8, in %en : i1, out q : i8) {
  %0 = comb.mux %en, %d, %s : i8
  %s = seq.firreg %0 clock %clk : i8
  %lo = comb.extract %d from 0 : (i8) -> i4
  %hi = comb.extract %d from 4 : (i8) -> i4
  %1 = hw.struct_create (%lo, %hi) : !hw.struct<x: i4, y: i4>
  %a = seq.firreg %1 clock %clk : !hw.struct<x: i4, y: i4>
  %2 = hw.array_create %hi, %lo : i4
  %v = seq.firreg %2 clock %clk : !hw.array<2xi4>
  %3 = comb.extract %d from 0 : (i8) -> i5
  %n = seq.firreg %3 clock %clk : i5
  %ax = hw.struct_extract %a["x"] : !hw.struct<x: i4, y: i4>
  %i = comb.extract %d from 7 : (i8) -> i1
  %vi = hw.array_get %v[%i] : !hw.array<2xi4>, i1
  %4 = comb.concat %ax, %vi : i4, i4
  %5 = comb.concat %c0, %n : i3, i5
  %c0 = hw.constant 0 : i3
  %6 = comb.xor %s, %4, %5 : i8
  hw.output %6 : i8
}
hw.module @P(in %t : !hw.array<3xi4>, in %i : i2, out q : i4) {
  %0 = hw.array_get %t[%i] : !hw.array<3xi4>, i2
  hw.output %0 : i4
}
hw.module @F(in %c : i1, in %a : i4, in %b : i4, in %w : i8, out q : i8) {
  %0 = comb.concat %a, %b : i4, i4
  %1 = comb.mux %c, %0, %w : i8
  hw.output %1 : i8
}
