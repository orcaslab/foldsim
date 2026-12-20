// RUN: foldsim-opt %s --pass-pipeline='builtin.module(hw.module(foldsim-mem-write-flag))' | FileCheck %s
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(hw.module(foldsim-mem-write-flag{output-name=wrote}))' | FileCheck %s --check-prefix=NAME

// A module whose memories have write ports gains a register of whether the
// last edge wrote one of them, and an output of it: a write port writes
// when enabled with a mask not all zero, a read-write port also only in
// write mode, a port without an enable or a mask on every edge it has.

// CHECK-LABEL: hw.module @Ports
// CHECK-SAME: out fscpu_mem_written : i1
// CHECK-DAG: %[[M0:.+]] = comb.icmp ne %mask, %{{.+}}
// CHECK-DAG: %[[W0:.+]] = comb.and bin %en, %[[M0]]
// CHECK-DAG: %[[M1:.+]] = comb.icmp ne %rmask, %{{.+}}
// CHECK-DAG: %[[W1:.+]] = comb.and bin %mode, %ren, %[[M1]]
// CHECK-DAG: %[[ANY:.+]] = comb.or bin %[[W0]], %[[W1]]
// CHECK-DAG: %[[F:.+]] = seq.firreg %[[ANY]] clock %clk : i1
// CHECK: hw.output %{{.+}}, %[[F]] : i8, i1
// NAME-LABEL: hw.module @Ports
// NAME-SAME: out wrote : i1
hw.module @Ports(in %clk: !seq.clock, in %a: i4, in %d: i8, in %en: i1, in %mask: i2,
                 in %ra: i4, in %mode: i1, in %ren: i1, in %rmask: i2, out r: i8) {
  %m = seq.firmem 1, 1, undefined, undefined : <16 x 8, mask 2>
  seq.firmem.write_port %m[%a] = %d, clock %clk enable %en mask %mask : <16 x 8, mask 2>, i2
  %rw = seq.firmem.read_write_port %m[%ra] = %d if %mode, clock %clk enable %ren mask %rmask : <16 x 8, mask 2>, i2
  hw.output %rw : i8
}

// A write port without an enable or a mask writes on every edge.
// CHECK-LABEL: hw.module @Always
// CHECK-SAME: out fscpu_mem_written : i1
// CHECK: %[[T:.+]] = hw.constant true
// CHECK: %[[F:.+]] = seq.firreg %[[T]] clock %clk : i1
// CHECK: hw.output %{{.+}}, %[[F]] : i8, i1
hw.module @Always(in %clk: !seq.clock, in %a: i4, in %d: i8, out r: i8) {
  %m = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  seq.firmem.write_port %m[%a] = %d, clock %clk : <16 x 8>
  %r = seq.firmem.read_port %m[%a], clock %clk : <16 x 8>
  hw.output %r : i8
}

// Left as they are: no write port, write ports on two clocks, the output
// name taken.
// CHECK-LABEL: hw.module @ReadOnly
// CHECK-NOT: fscpu_mem_written
// CHECK-LABEL: hw.module @TwoClocks
// CHECK-NOT: fscpu_mem_written
// CHECK-LABEL: hw.module @Taken
// CHECK-SAME: out fscpu_mem_written : i1
// CHECK-NOT: fscpu_mem_written
// CHECK: hw.output %en : i1
hw.module @ReadOnly(in %clk: !seq.clock, in %a: i4, out r: i8) {
  %m = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  %r = seq.firmem.read_port %m[%a], clock %clk : <16 x 8>
  hw.output %r : i8
}
hw.module @TwoClocks(in %c0: !seq.clock, in %c1: !seq.clock, in %a: i4, in %d: i8, in %en: i1) {
  %m = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  seq.firmem.write_port %m[%a] = %d, clock %c0 enable %en : <16 x 8>
  seq.firmem.write_port %m[%a] = %d, clock %c1 enable %en : <16 x 8>
  hw.output
}
hw.module @Taken(in %clk: !seq.clock, in %a: i4, in %d: i8, in %en: i1, out fscpu_mem_written: i1) {
  %m = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  seq.firmem.write_port %m[%a] = %d, clock %clk enable %en : <16 x 8>
  hw.output %en : i1
}

// An instance (a FIRRTL_Memory generated module is a memory the flag would
// not cover): left as it is.
// CHECK-LABEL: hw.module @WithInstance
// CHECK-NOT: fscpu_mem_written
// CHECK: hw.output
hw.module.extern @Ext(in %a: i4, out r: i8)
hw.module @WithInstance(in %clk: !seq.clock, in %a: i4, in %d: i8, in %en: i1, out r: i8) {
  %m = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  seq.firmem.write_port %m[%a] = %d, clock %clk enable %en : <16 x 8>
  %r = hw.instance "x" @Ext(a: %a: i4) -> (r: i8)
  hw.output %r : i8
}
