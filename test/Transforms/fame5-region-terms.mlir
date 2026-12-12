// RUN: foldsim-opt %s --foldsim-fame5="module=Terms threads=4 clock-enable thread-index region-loads=8" | FileCheck %s

// A region port's write enable (its term) is the target's own value: here the
// register `e`, threaded after `r` whose write it enables, and the read data
// of the memory `wen`, threaded after `lut`. Each is replaced by its thread
// state, and erased, after the port that reads it is recorded: the staged
// enables read the thread state, never the erased value.
// CHECK-LABEL: hw.module @Terms_threaded_Terms(
// CHECK-DAG: [[WE:%.+]] = comb.extract [[WQ:%.+]] from 0 : (i8) -> i1
// CHECK-DAG: [[E:%.+]] = seq.firmem.read_port %e[%threadIdx_r{{[0-9]+}}], clock %hostClock
// CHECK-DAG: [[WQ]] = seq.firmem.read_port %wen[{{%.+}}], clock %hostClock
// CHECK-DAG: %lut_wen = seq.firreg [[WE]] clock %hostClock preset 0 : i1
// CHECK-DAG: %r_wen = seq.firreg [[E]] clock %hostClock preset 0 : i1
// CHECK-NOT: unrealized_conversion_cast
hw.module @Terms(in %clk : !seq.clock, in %en : i1, in %d : i8, in %waddr : i3, in %raddr : i3, out q : i8, out m : i8) {
  %true = hw.constant true
  %m = comb.mux %e, %d, %r : i8
  %r = seq.firreg %m clock %clk : i8
  %e = seq.firreg %en clock %clk : i1
  %lut = seq.firmem 0, 1, undefined, undefined : <8 x 8>
  %lq = seq.firmem.read_port %lut[%raddr], clock %clk enable %true : <8 x 8>
  %we = comb.extract %wq from 0 : (i8) -> i1
  seq.firmem.write_port %lut[%waddr] = %d, clock %clk enable %we : <8 x 8>
  %wen = seq.firmem 0, 1, undefined, undefined : <8 x 8>
  %wq = seq.firmem.read_port %wen[%raddr], clock %clk enable %true : <8 x 8>
  seq.firmem.write_port %wen[%waddr] = %d, clock %clk enable %en : <8 x 8>
  hw.output %r, %lq : i8, i8
}
