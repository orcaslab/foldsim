// REQUIRES: foldscout
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=left b=right},canonicalize,foldsim-sort,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=right b=left},canonicalize,foldsim-sort,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=left b=leftgone},canonicalize,foldsim-sort,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=leftgone b=left},canonicalize,foldsim-sort,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME

// A pair of outputs that is checked again alone (not shown among the others:
// here over a memory that only one module has, whose read no input stands
// for) keeps its memories whole, every port with what it reads. `left` and
// `right` each keep a word in a memory of their own name and give out a lane
// of it, `left` the low one and `right` the high one: refused, either way
// round. (Taken with the reads alone, each memory was one that nothing writes;
// the canonicalizer makes such a memory's reads zero, in both, and the two
// came out the same whatever each did with its data.) `leftgone` is `left`
// with a memory of its own whose read is added and taken away again: the
// same as `left` at every value of that read, and still shown so -- a
// memory of one module alone is no difference where nothing depends on it.

// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=twice b=lanes},canonicalize,foldsim-sort,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=LANE
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=lanes b=twice},canonicalize,foldsim-sort,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=LANE
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=cleared b=lanes},canonicalize,foldsim-sort,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=lanes b=cleared},canonicalize,foldsim-sort,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME

// A memory that the simulator clears at an apply (`foldsim.cleared_bits`, a
// model bound at a value) against the design's: one memory of both, its read
// one input, as where neither is cleared -- the mark is of what it starts at.
// `lanes` folds the lanes of the word it reads into one; `cleared` is the
// same written in another order, its memory cleared: the same. `twice` reads
// the top lane twice and one lane never: refused, with the inputs at which
// the two differ.
// LANE: error: foldsim-equiv: the two modules differ: out:q: {{.*}} against {{.*}} at {{.*}}mem:ram:read0=

// SAME: foldsim-equiv: the same
// SAME-NOT: error
// DIFF: error: foldsim-equiv: the two modules differ: out:q:

hw.module @left(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i8, out q : i4) {
  %ram = seq.firmem name "left" 1, 1, new, undefined : <4 x 8>
  %r = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 8>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 8>
  %lane = comb.extract %r from 0 : (i8) -> i4
  %x = comb.extract %d from 0 : (i8) -> i4
  %q = comb.xor %lane, %x : i4
  hw.output %q : i4
}

hw.module @right(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i8, out q : i4) {
  %ram = seq.firmem name "right" 1, 1, new, undefined : <4 x 8>
  %r = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 8>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 8>
  %lane = comb.extract %r from 4 : (i8) -> i4
  %x = comb.extract %d from 0 : (i8) -> i4
  %q = comb.xor %lane, %x : i4
  hw.output %q : i4
}

hw.module @leftgone(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i8, out q : i4) {
  %ram = seq.firmem name "left" 1, 1, new, undefined : <4 x 8>
  %r = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 8>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 8>
  %side = seq.firmem name "side" 1, 1, new, undefined : <4 x 4>
  %s = seq.firmem.read_port %side[%wa], clock %clk : <4 x 4>
  %lane = comb.extract %r from 0 : (i8) -> i4
  %x = comb.extract %d from 0 : (i8) -> i4
  seq.firmem.write_port %side[%ra] = %x, clock %clk enable %we : <4 x 4>
  %t = comb.xor %lane, %x : i4
  %up = comb.add %t, %s : i4
  %q = comb.sub %up, %s : i4
  hw.output %q : i4
}

hw.module @lanes(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i12, out q : i4) {
  %ram = seq.firmem name "ram" 1, 1, new, undefined : <4 x 12>
  %r = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 12>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 12>
  %l0 = comb.extract %r from 0 : (i12) -> i4
  %l1 = comb.extract %r from 4 : (i12) -> i4
  %l2 = comb.extract %r from 8 : (i12) -> i4
  %x = comb.extract %d from 0 : (i12) -> i4
  %q = comb.xor %l0, %l1, %l2, %x : i4
  hw.output %q : i4
}

hw.module @cleared(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i12, out q : i4) {
  %ram = seq.firmem name "ram" 1, 1, new, undefined {foldsim.cleared_bits = 12 : i64} : <4 x 12>
  %r = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 12>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 12>
  %l2 = comb.extract %r from 8 : (i12) -> i4
  %l0 = comb.extract %r from 0 : (i12) -> i4
  %l1 = comb.extract %r from 4 : (i12) -> i4
  %x = comb.extract %d from 0 : (i12) -> i4
  %fold = comb.xor %l2, %l0 : i4
  %q = comb.xor %x, %fold, %l1 : i4
  hw.output %q : i4
}

hw.module @twice(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i12, out q : i4) {
  %ram = seq.firmem name "ram" 1, 1, new, undefined {foldsim.cleared_bits = 12 : i64} : <4 x 12>
  %r = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 12>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 12>
  %l2 = comb.extract %r from 8 : (i12) -> i4
  %l0 = comb.extract %r from 0 : (i12) -> i4
  %x = comb.extract %d from 0 : (i12) -> i4
  %fold = comb.xor %l2, %l0 : i4
  %q = comb.xor %x, %fold, %l2 : i4
  hw.output %q : i4
}
