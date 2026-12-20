// RUN: foldsim-opt %s --pass-pipeline='builtin.module(hw.module(foldsim-remove-dead-state{keep-memories}))' | FileCheck %s --check-prefix=MEM
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(hw.module(foldsim-remove-dead-state))' | FileCheck %s --check-prefix=NOMEM

// A flat test harness that reports through its memory: its output is a
// constant and no logic reads the result the core writes. With keep-memories
// the memory is live (the host checks the result by its path), and so are
// its write and the core's counter that drives it; a register only a dead
// one reads still goes. Without, all of it is dead.

// MEM-LABEL:   hw.module @Harness
// MEM-DAG:       %pc = seq.firreg
// MEM-DAG:       %mem = seq.firmem
// MEM-DAG:       seq.firmem.write_port %mem[%pc]
// MEM-NOT:       name "dead"
// MEM:           hw.output
// NOMEM-LABEL: hw.module @Harness
// NOMEM-NOT:     seq.firmem
// NOMEM-NOT:     seq.firreg
// NOMEM:         hw.output
hw.module @Harness(in %clock : !seq.clock, out success : i1) {
  %false = hw.constant false
  %true = hw.constant true
  %c1_i4 = hw.constant 1 : i4
  %pc = seq.firreg %next clock %clock : i4
  %next = comb.add %pc, %c1_i4 : i4
  %wdata = comb.concat %pc, %pc : i4, i4
  %mem = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  seq.firmem.write_port %mem[%pc] = %wdata, clock %clock enable %true : <16 x 8>
  %d = seq.firreg %d2 clock %clock {name = "dead"} : i4
  %d2 = comb.add %d, %c1_i4 : i4
  hw.output %false : i1
}
