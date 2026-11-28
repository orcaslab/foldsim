// An ultra RAM read through two ports and written through one is built as one
// copy per read port, each taking the write: a URAM288 has two ports, and
// Vivado builds a three-port memory marked ultra of block RAM. A block RAM,
// and an ultra one read once, stay one memory. Every copy takes the write.
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-fold-static{module=Top storage=Leaf:mem=ultra,Leaf:one=ultra})' | FileCheck %s
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-fold-static{module=Top storage=Leaf:mem=block,Leaf:one=ultra})' | FileCheck %s --check-prefix=BLOCK
// CHECK-DAG: %mem = seq.firmem {{.*}}ultra
// CHECK-DAG: %mem_r1 = seq.firmem {{.*}}ultra
// CHECK-DAG: seq.firmem.write_port %mem[
// CHECK-DAG: seq.firmem.write_port %mem_r1[
// CHECK-DAG: seq.firmem.read_port %mem[
// CHECK-DAG: seq.firmem.read_port %mem_r1[
// CHECK-NOT: %one_r1
// BLOCK-NOT: %mem_r1
// BLOCK-NOT: %one_r1
module {
  hw.module @Leaf(in %clk : !seq.clock, in %d : i8, out q : i8) {
    %c1_i11 = hw.constant 1 : i11
    %c3_i11 = hw.constant 3 : i11
    %mem = seq.firmem name "mem" 1, 1, old, undefined : <2048 x 8, mask 1>
    %one = seq.firmem name "one" 1, 1, old, undefined : <2048 x 8, mask 1>
    seq.firmem.write_port %mem[%waddr] = %d, clock %clk : <2048 x 8, mask 1>
    seq.firmem.write_port %one[%waddr] = %d, clock %clk : <2048 x 8, mask 1>
    %0 = comb.add %waddr, %c1_i11 : i11
    %waddr = seq.firreg %0 clock %clk : i11
    %1 = comb.add %waddr, %c3_i11 : i11
    %2 = seq.firmem.read_port %mem[%0], clock %clk : <2048 x 8, mask 1>
    %3 = seq.firmem.read_port %mem[%1], clock %clk : <2048 x 8, mask 1>
    %5 = seq.firmem.read_port %one[%1], clock %clk : <2048 x 8, mask 1>
    %4 = comb.xor %2, %3, %5 : i8
    %held = seq.firreg %4 clock %clk : i8
    hw.output %held : i8
  }
  hw.module private @Top_model(in %clk : !seq.clock, in %x : i8, in %l3_q : i8, out y : i8) {
    hw.output %l3_q : i8
  }
  hw.module @Top(in %clk : !seq.clock, in %x : i8, out y : i8) attributes {foldsim.netlist} {
    %l0.q = hw.instance "l0" @Leaf(clk: %clk: !seq.clock, d: %x: i8) -> (q: i8)
    %l1.q = hw.instance "l1" @Leaf(clk: %clk: !seq.clock, d: %l0.q: i8) -> (q: i8)
    %l2.q = hw.instance "l2" @Leaf(clk: %clk: !seq.clock, d: %l1.q: i8) -> (q: i8)
    %l3.q = hw.instance "l3" @Leaf(clk: %clk: !seq.clock, d: %l2.q: i8) -> (q: i8)
    %logic.y = hw.instance "logic" @Top_model(clk: %clk: !seq.clock, x: %x: i8, l3_q: %l3.q: i8) -> (y: i8)
    hw.output %logic.y : i8
  }
}
