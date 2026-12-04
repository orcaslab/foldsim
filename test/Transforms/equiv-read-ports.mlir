// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=more b=fewer},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=fewer b=more},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=other b=fewer},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=fewer b=other},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=smore b=sfewer},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME

// A memory with more read ports in one module than in the other: `more`
// reads its memory at three ports, two of them at addresses that are one
// value made two ways, where `fewer` (the same design, its passes having made
// the two one read) reads at two. Each read of the one with more stands for
// the read of the other given the same values, the address of each compared
// with that read's: the same, either way round. (By the number of ports alone:
// "mem:ram:read2:1: in one module alone".) `other` reads its third port at
// another address: refused. `smore`, `sfewer`: reads with a latency.

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=unused b=fewer},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=fewer b=unused},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME

// A read that stands for none of the other's (`unused`: a third read at
// another address, selected by a condition that never holds -- a read of a
// model made for every value, of no use at the value bound): its data is an
// input of its own, and the two are the same where nothing compared depends
// on it. `other` uses such a read: refused.

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=twin b=single},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=single b=twin},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=twinother b=single},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF

// Two reads that are one by induction over the cycles (`twin`: a list walked
// through a memory of next indices, twice -- each read's address a function
// of what that same read gave the cycle before; `single` walks it once): no
// comparison of expressions makes the two one, each standing on itself. The
// reads with a latency of one memory are one class while what they are given
// is the same with each class one value: `twin` is `single`. `twinother`
// walks the second from another start: two reads, refused.

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=fielda b=fieldb},canonicalize,cse)' | FileCheck %s --check-prefix=FORM

// One form in both (`fielda`: words padded with zeros and selected, OR-ed,
// one operation said to be of two states; `fieldb`: the fields OR-ed and
// concatenated): after the build step and the usual passes the two outputs
// are one value, with no proof.
// FORM: hw.output [[Q:%.+]], [[Q]] :

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=lone b=plain},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=plain b=lone},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=loneused b=plain},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=LONE

// A state of one module alone that the logic compared reads (`lone`: a
// counter and a memory added and taken away again, and a register that
// follows them) is no difference where every pair compared is shown the
// same at every value of it: nothing compared depends on it. `loneused`
// gives the counter out: refused, the state named with the difference.
// LONE: error: foldsim-equiv: the two modules differ: out:q:
// LONE-SAME: next:r: in one module alone

// SAME: foldsim-equiv: the same
// SAME-NOT: error
// DIFF: error: foldsim-equiv: the two modules differ:

hw.module @more(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %pick : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %rb = comb.xor %ra, %s : i2
  %or = comb.or %ra, %s : i2
  %and = comb.and %ra, %s : i2
  %rc = comb.sub %or, %and : i2
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %r0 = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  %r2 = seq.firmem.read_port %ram[%rc], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  %x = comb.mux %pick, %r1, %r0 : i3
  %y = comb.mux %pick, %r2, %r0 : i3
  %q = comb.mux %sel, %x, %y : i3
  hw.output %q : i3
}

hw.module @fewer(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %pick : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %rb = comb.xor %s, %ra : i2
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  %r0 = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  %q = comb.mux %pick, %r1, %r0 : i3
  hw.output %q : i3
}

hw.module @other(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %pick : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %rb = comb.xor %ra, %s : i2
  %rc = comb.add %ra, %s : i2
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %r0 = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  %r2 = seq.firmem.read_port %ram[%rc], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  %x = comb.mux %pick, %r1, %r0 : i3
  %y = comb.mux %pick, %r2, %r0 : i3
  %q = comb.mux %sel, %x, %y : i3
  hw.output %q : i3
}

hw.module @smore(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %rb = comb.xor %ra, %s : i2
  %or = comb.or %ra, %s : i2
  %and = comb.and %ra, %s : i2
  %rc = comb.sub %or, %and : i2
  %ram = seq.firmem name "ram" 1, 1, new, undefined : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  %r2 = seq.firmem.read_port %ram[%rc], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  %q = comb.mux %sel, %r1, %r2 : i3
  hw.output %q : i3
}

hw.module @sfewer(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %rb = comb.xor %ra, %s : i2
  %ram = seq.firmem name "ram" 1, 1, new, undefined : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  hw.output %r1 : i3
}

hw.module @unused(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %pick : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %rb = comb.xor %ra, %s : i2
  %or = comb.or %ra, %s : i2
  %and = comb.and %ra, %s : i2
  %rc = comb.sub %or, %and : i2
  %rd = comb.add %ra, %s : i2
  %never = comb.icmp ne %rb, %rc : i2
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %r0 = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  %r2 = seq.firmem.read_port %ram[%rd], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  %x = comb.mux %pick, %r1, %r0 : i3
  %q = comb.mux %never, %r2, %x : i3
  hw.output %q : i3
}

hw.module @twin(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %go : i1, in %d : i2, out q : i2, out p : i2) {
  %s = seq.firreg %n0 clock %clk {name = "s"} : i2
  %nxt = seq.firmem name "nxt" 1, 1, new, undefined : <4 x 2>
  %a0 = comb.mux %go, %ra, %r0 : i2
  %a1 = comb.mux %go, %ra, %r1 : i2
  %r0 = seq.firmem.read_port %nxt[%a0], clock %clk : <4 x 2>
  %r1 = seq.firmem.read_port %nxt[%a1], clock %clk : <4 x 2>
  seq.firmem.write_port %nxt[%wa] = %d, clock %clk enable %we : <4 x 2>
  %n0 = comb.xor %r0, %s : i2
  hw.output %r1, %s : i2, i2
}

hw.module @single(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %go : i1, in %d : i2, out q : i2, out p : i2) {
  %s = seq.firreg %n0 clock %clk {name = "s"} : i2
  %nxt = seq.firmem name "nxt" 1, 1, new, undefined : <4 x 2>
  %a0 = comb.mux %go, %ra, %r0 : i2
  %r0 = seq.firmem.read_port %nxt[%a0], clock %clk : <4 x 2>
  seq.firmem.write_port %nxt[%wa] = %d, clock %clk enable %we : <4 x 2>
  %n0 = comb.xor %r0, %s : i2
  hw.output %r0, %s : i2, i2
}

hw.module @twinother(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %go : i1, in %d : i2, out q : i2, out p : i2) {
  %s = seq.firreg %n0 clock %clk {name = "s"} : i2
  %nxt = seq.firmem name "nxt" 1, 1, new, undefined : <4 x 2>
  %a0 = comb.mux %go, %ra, %r0 : i2
  %a1 = comb.mux %go, %wa, %r1 : i2
  %r0 = seq.firmem.read_port %nxt[%a0], clock %clk : <4 x 2>
  %r1 = seq.firmem.read_port %nxt[%a1], clock %clk : <4 x 2>
  seq.firmem.write_port %nxt[%wa] = %d, clock %clk enable %we : <4 x 2>
  %n0 = comb.xor %r0, %s : i2
  hw.output %r1, %s : i2, i2
}

hw.module @fielda(in %clk : !seq.clock, in %x : i6, in %y : i6, in %s : i2, in %c : i1, out q : i8) {
  %z2 = hw.constant 0 : i2
  %z6 = hw.constant 0 : i6
  %mx = comb.mux bin %c, %x, %z6 : i6
  %nc = comb.icmp eq %c, %f : i1
  %f = hw.constant false
  %my = comb.mux %nc, %y, %z6 : i6
  %wx = comb.concat %z2, %mx : i2, i6
  %wy = comb.concat %z2, %my : i2, i6
  %ws = comb.concat %s, %z6 : i2, i6
  %q = comb.or bin %wx, %wy, %ws : i8
  hw.output %q : i8
}

hw.module @fieldb(in %clk : !seq.clock, in %x : i6, in %y : i6, in %s : i2, in %c : i1, out q : i8) {
  %z6 = hw.constant 0 : i6
  %mx = comb.mux %c, %x, %z6 : i6
  %nc = comb.icmp eq %c, %f : i1
  %f = hw.constant false
  %my = comb.mux %nc, %y, %z6 : i6
  %o = comb.or %mx, %my : i6
  %q = comb.concat %s, %o : i2, i6
  hw.output %q : i8
}

hw.module @lone(in %clk : !seq.clock, in %d : i3, in %wa : i2, in %we : i1, out q : i3) {
  %one = hw.constant 1 : i3
  %r = seq.firreg %rn clock %clk {name = "r"} : i3
  %rn = comb.add %r, %one : i3
  %ram = seq.firmem name "side" 0, 1, undefined, undefined : <4 x 3>
  %m = seq.firmem.read_port %ram[%wa], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %r, clock %clk enable %we : <4 x 3>
  %t = seq.firreg %tn clock %clk {name = "t"} : i3
  %tn = comb.xor %m, %r : i3
  %x = comb.add %d, %r, %m, %t : i3
  %y = comb.add %r, %m, %t : i3
  %q = comb.sub %x, %y : i3
  hw.output %q : i3
}

hw.module @plain(in %clk : !seq.clock, in %d : i3, in %wa : i2, in %we : i1, out q : i3) {
  hw.output %d : i3
}

hw.module @loneused(in %clk : !seq.clock, in %d : i3, in %wa : i2, in %we : i1, out q : i3) {
  %one = hw.constant 1 : i3
  %r = seq.firreg %rn clock %clk {name = "r"} : i3
  %rn = comb.add %r, %one : i3
  %q = comb.add %d, %r : i3
  hw.output %q : i3
}
