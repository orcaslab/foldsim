// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-fit-ports{model=M with=%s outputs})' | FileCheck %s

// A memory nothing reads (a model bound at a value of a parameter where
// what read it is not there) keeps one bit a word where the widths are
// narrowed, and its write the low bit of its data, the address and the
// enable as they were. (The write's data was demanded at no bits while the
// memory was made of one: an operand not rebuilt, a crash of
// foldsim-fit-ports.)

// CHECK-LABEL: hw.module @M
// CHECK: %ram = seq.firmem 0, 1, undefined, undefined : <4 x 1, mask 1>
// CHECK: seq.firmem.write_port %ram[%wa] = %{{.+}}, clock %clk enable %we : <4 x 1, mask 1>
// CHECK: hw.output %x : i8
hw.module @M(in %clk : !seq.clock, in %x : i8, in %z : i8, in %wa : i2, in %we : i1, out y : i8) {
  %ram = seq.firmem 0, 1, undefined, undefined : <4 x 8, mask 1>
  %d = comb.xor %x, %z : i8
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 8, mask 1>
  hw.output %x : i8
}
