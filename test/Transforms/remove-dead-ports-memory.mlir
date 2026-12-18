// RUN: foldsim-opt %s --pass-pipeline="builtin.module(foldsim-remove-dead-ports{top=Harness keep-memories})" | FileCheck %s --check-prefix=MEM
// RUN: foldsim-opt %s --pass-pipeline="builtin.module(foldsim-remove-dead-ports{top=Harness})" | FileCheck %s --check-prefix=NOMEM

// A harness that reports through its memory: its output is a constant, the
// core (a class) reads and writes the memory. With keep-memories the memory
// is live (the host loads the program and checks the result by its path),
// so are its write and the core's ports that drive it; without, all of it
// is dead.

// MEM-LABEL:   hw.module private @Core(in %clock : !seq.clock, in %rdata : i32, out waddr : i4, out wdata : i32)
// MEM:           comb.add %rdata
// NOMEM-LABEL: hw.module private @Core(in %clock : !seq.clock)
// NOMEM-NEXT:    hw.output
hw.module private @Core(in %clock : !seq.clock, in %rdata : i32, out waddr : i4, out wdata : i32) {
  %c1 = hw.constant 1 : i32
  %pc = seq.firreg %next clock %clock : i4
  %c1_i4 = hw.constant 1 : i4
  %next = comb.add %pc, %c1_i4 : i4
  %sum = comb.add %rdata, %c1 : i32
  hw.output %pc, %sum : i4, i32
}

// MEM-LABEL:   hw.module @Harness
// MEM:           seq.firmem
// MEM:           hw.instance "core" @Core(clock: %clock: !seq.clock, rdata: {{.*}}) -> (waddr: i4, wdata: i32)
// MEM:           seq.firmem.write_port
// NOMEM-LABEL: hw.module @Harness
// NOMEM-NOT:     seq.firmem
// NOMEM:         hw.instance "core" @Core(clock: %clock: !seq.clock) -> ()
hw.module @Harness(in %clock : !seq.clock, out success : i1) {
  %true = hw.constant true
  %false = hw.constant false
  %c0_i4 = hw.constant 0 : i4
  %mem = seq.firmem 0, 1, undefined, undefined : <16 x 32>
  %rd = seq.firmem.read_port %mem[%c0_i4], clock %clock : <16 x 32>
  %core.waddr, %core.wdata = hw.instance "core" @Core(clock: %clock: !seq.clock, rdata: %rd: i32) -> (waddr: i4, wdata: i32)
  seq.firmem.write_port %mem[%core.waddr] = %core.wdata, clock %clock enable %true : <16 x 32>
  hw.output %false : i1
}
