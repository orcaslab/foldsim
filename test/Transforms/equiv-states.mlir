// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=fwd b=rev},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=chain b=chainrev},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=fwd b=other},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=sa b=sb},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=sa b=sc},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SDIFF

// Registers of one name in a module (an array of registers split into its
// elements, each with the array's name) are each a state of its own, and one
// of b is paired with the one of a that computes the same, not the one at its
// place: `fwd` and `rev` hold three elements written at three addresses, in
// either order. (One state for the three, or a pairing by order, would show
// "0 against 1 at ... addr=..": an element written in one, kept in the
// other.) `chain`, `chainrev`: a shift chain of one name, told apart round by
// round from its head. `other` writes its third element at another address:
// refused with that element's name.

// A struct-typed state or input is its bits (`sa`, `sb`: one bit of a field
// selected two ways, enumerated; `sc` reads the other field: refused with a
// counterexample).

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=pa b=pb},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=pa b=pc},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=PDIFF

// A memory read (or written) at several ports -- one memory read in each
// body of a module united over an enable's values -- has its ports paired
// by what they are given, not by the order written (`pa`, `pb`: two reads
// and two writes in either order, the second address made another way; a
// pairing by order would show "mem:ram:read0:1: .. against .."). `pc` reads
// at another address: refused with the port.

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=ua b=ub},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=ua b=uc},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SDIFF

// Registers of one name written alike (the copies of one register in the
// bodies of a module united over an enable's values: the same next value,
// each read by its body) are told apart by what reads them (`ua`, `ub`: two
// copies, the output selecting one; declared in either order, the written
// value in another form. Paired by order: "out:q: .. against .."). `uc`
// reads one of them inverted: refused.

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=va b=vb},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME

// The same where few inputs let the read through (`va`, `vb`: the output
// reads the selected copy only when a word of 32 bits is one value, so
// that no copy at another value moves it in a few rounds): the copies are
// told apart by the arm of the select they are read through, and the
// copies of a second register `p`, read by nothing but the first's, by
// which of those reads them, a pass later.

// PDIFF: error: foldsim-equiv: the two modules differ: mem:ram:read{{[01]}}:1: {{.*}} against

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=ma b=mb},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=ma b=mc},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=MDIFF

// A memory of both is one state: what a read port gives is a shared input,
// what the ports are given is compared (`ma`, `mb`: words of 3 and of 4 bits,
// the wider written with a zero above, its address made another way; `mc`
// writes at another address: refused with the port).

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=ka b=kb},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME

// Memories of one name (a memory split in banks, each with its name) are
// each a state of their own and paired by what is written to them, as
// registers of one name are (`ka`, `kb`: two banks named alike, one written
// with the data and one with its inverse, declared in either order).

// A memory of one name with rows that only one side has (`ma`: 4 rows, `md`:
// 3, a depth that is no power of two; a model bound at a value has the rows
// its address can name): paired where the depths round up to one power of
// two, the same while no address reaches the rows past the fewer, which is
// said and not checked (as foldsim-same-model has it). `me`, 8 rows: not
// paired, refused.
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=ma b=md},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=ROWS
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=ma b=me},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=MDEEP
// ROWS: warning: foldsim-equiv: memory 'ram': 3 rows against 4, the same if no address is past row 2
// ROWS: foldsim-equiv: the same
// MDEEP: error: foldsim-equiv: the two modules differ
// MDIFF: error: foldsim-equiv: the two modules differ: mem:ram:write0:1:
// SAME: foldsim-equiv: the same
// SAME-NOT: error
// DIFF: error: foldsim-equiv: the two modules differ: next:step#{{[0-9]}}: {{.*}} against
// SDIFF: error: foldsim-equiv: the two modules differ: out:q: {{.*}} against

hw.module @fwd(in %clk : !seq.clock, in %addr : i2, in %we : i1, in %d : i2, out q : i6) {
  %c1 = hw.constant 1 : i2
  %c2 = hw.constant 2 : i2
  %c3 = hw.constant 3 : i2
  %h0 = comb.icmp eq %addr, %c1 : i2
  %h1 = comb.icmp eq %addr, %c2 : i2
  %h2 = comb.icmp eq %addr, %c3 : i2
  %w0 = comb.and %h0, %we : i1
  %w1 = comb.and %h1, %we : i1
  %w2 = comb.and %h2, %we : i1
  %n0 = comb.mux %w0, %d, %s0 : i2
  %n1 = comb.mux %w1, %d, %s1 : i2
  %n2 = comb.mux %w2, %d, %s2 : i2
  %s0 = seq.firreg %n0 clock %clk {name = "step"} : i2
  %s1 = seq.firreg %n1 clock %clk {name = "step"} : i2
  %s2 = seq.firreg %n2 clock %clk {name = "step"} : i2
  %q = comb.concat %s2, %s1, %s0 : i2, i2, i2
  hw.output %q : i6
}

hw.module @rev(in %clk : !seq.clock, in %addr : i2, in %we : i1, in %d : i2, out q : i6) {
  %c1 = hw.constant 1 : i2
  %c2 = hw.constant 2 : i2
  %c3 = hw.constant 3 : i2
  %s2 = seq.firreg %n2 clock %clk {name = "step"} : i2
  %h2 = comb.icmp eq %addr, %c3 : i2
  %w2 = comb.and %we, %h2 : i1
  %n2 = comb.mux %w2, %d, %s2 : i2
  %s1 = seq.firreg %n1 clock %clk {name = "step"} : i2
  %h1 = comb.icmp eq %addr, %c2 : i2
  %w1 = comb.and %we, %h1 : i1
  %n1 = comb.mux %w1, %d, %s1 : i2
  %s0 = seq.firreg %n0 clock %clk {name = "step"} : i2
  %h0 = comb.icmp eq %addr, %c1 : i2
  %w0 = comb.and %we, %h0 : i1
  %n0 = comb.mux %w0, %d, %s0 : i2
  %q = comb.concat %s2, %s1, %s0 : i2, i2, i2
  hw.output %q : i6
}

hw.module @other(in %clk : !seq.clock, in %addr : i2, in %we : i1, in %d : i2, out q : i6) {
  %c0 = hw.constant 0 : i2
  %c1 = hw.constant 1 : i2
  %c2 = hw.constant 2 : i2
  %h0 = comb.icmp eq %addr, %c1 : i2
  %h1 = comb.icmp eq %addr, %c2 : i2
  %h2 = comb.icmp eq %addr, %c0 : i2
  %w0 = comb.and %h0, %we : i1
  %w1 = comb.and %h1, %we : i1
  %w2 = comb.and %h2, %we : i1
  %n0 = comb.mux %w0, %d, %s0 : i2
  %n1 = comb.mux %w1, %d, %s1 : i2
  %n2 = comb.mux %w2, %d, %s2 : i2
  %s0 = seq.firreg %n0 clock %clk {name = "step"} : i2
  %s1 = seq.firreg %n1 clock %clk {name = "step"} : i2
  %s2 = seq.firreg %n2 clock %clk {name = "step"} : i2
  %q = comb.concat %s2, %s1, %s0 : i2, i2, i2
  hw.output %q : i6
}

hw.module @chain(in %clk : !seq.clock, in %d : i3, out q : i3) {
  %p0 = seq.firreg %d clock %clk {name = "pipe"} : i3
  %p1 = seq.firreg %p0 clock %clk {name = "pipe"} : i3
  %p2 = seq.firreg %p1 clock %clk {name = "pipe"} : i3
  %p3 = seq.firreg %p2 clock %clk {name = "pipe"} : i3
  hw.output %p3 : i3
}

hw.module @chainrev(in %clk : !seq.clock, in %d : i3, out q : i3) {
  %p3 = seq.firreg %p2 clock %clk {name = "pipe"} : i3
  %p2 = seq.firreg %p1 clock %clk {name = "pipe"} : i3
  %p1 = seq.firreg %p0 clock %clk {name = "pipe"} : i3
  %p0 = seq.firreg %d clock %clk {name = "pipe"} : i3
  hw.output %p3 : i3
}

hw.module @sa(in %clk : !seq.clock, in %in : !hw.struct<tag: i2, flag: i1>, in %sel : i1, out q : i1) {
  %r = seq.firreg %in clock %clk {name = "info_r"} : !hw.struct<tag: i2, flag: i1>
  %tag = hw.struct_extract %r["tag"] : !hw.struct<tag: i2, flag: i1>
  %t0 = comb.extract %tag from 0 : (i2) -> i1
  %t1 = comb.extract %tag from 1 : (i2) -> i1
  %q = comb.mux %sel, %t1, %t0 : i1
  hw.output %q : i1
}

hw.module @sb(in %clk : !seq.clock, in %in : !hw.struct<tag: i2, flag: i1>, in %sel : i1, out q : i1) {
  %r = seq.firreg %in clock %clk {name = "info_r"} : !hw.struct<tag: i2, flag: i1>
  %tag = hw.struct_extract %r["tag"] : !hw.struct<tag: i2, flag: i1>
  %z = hw.constant 0 : i1
  %amt = comb.concat %z, %sel : i1, i1
  %sh = comb.shru %tag, %amt : i2
  %q = comb.extract %sh from 0 : (i2) -> i1
  hw.output %q : i1
}

hw.module @sc(in %clk : !seq.clock, in %in : !hw.struct<tag: i2, flag: i1>, in %sel : i1, out q : i1) {
  %r = seq.firreg %in clock %clk {name = "info_r"} : !hw.struct<tag: i2, flag: i1>
  %tag = hw.struct_extract %r["tag"] : !hw.struct<tag: i2, flag: i1>
  %flag = hw.struct_extract %r["flag"] : !hw.struct<tag: i2, flag: i1>
  %t0 = comb.extract %tag from 0 : (i2) -> i1
  %q = comb.mux %sel, %flag, %t0 : i1
  hw.output %q : i1
}

hw.module @pa(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %rb = comb.xor %ra, %s : i2
  %nwe = comb.xor %we, %sel : i1
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %r0 = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  seq.firmem.write_port %ram[%s] = %r0, clock %clk enable %nwe : <4 x 3>
  %q = comb.mux %sel, %r0, %r1 : i3
  hw.output %q : i3
}

hw.module @pb(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %or = comb.or %ra, %s : i2
  %and = comb.and %ra, %s : i2
  %rb = comb.sub %or, %and : i2
  %nwe = comb.xor %sel, %we : i1
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  %r0 = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%s] = %r0, clock %clk enable %nwe : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  %q = comb.mux %sel, %r0, %r1 : i3
  hw.output %q : i3
}

hw.module @pc(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %sel : i1, in %d : i3, out q : i3) {
  %s = seq.firreg %wa clock %clk {name = "s"} : i2
  %rb = comb.add %ra, %s : i2
  %nwe = comb.xor %we, %sel : i1
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %r0 = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  %r1 = seq.firmem.read_port %ram[%rb], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  seq.firmem.write_port %ram[%s] = %r0, clock %clk enable %nwe : <4 x 3>
  %q = comb.mux %sel, %r0, %r1 : i3
  hw.output %q : i3
}

hw.module @ua(in %clk : !seq.clock, in %we : i1, in %sel : i1, in %d : i3, in %e : i3, out q : i3) {
  %x = comb.xor %d, %e : i3
  %n0 = comb.mux %we, %x, %r0 : i3
  %n1 = comb.mux %we, %x, %r1 : i3
  %r0 = seq.firreg %n0 clock %clk {name = "r"} : i3
  %r1 = seq.firreg %n1 clock %clk {name = "r"} : i3
  %q = comb.mux %sel, %r1, %r0 : i3
  hw.output %q : i3
}

hw.module @ub(in %clk : !seq.clock, in %we : i1, in %sel : i1, in %d : i3, in %e : i3, out q : i3) {
  %or = comb.or %d, %e : i3
  %and = comb.and %d, %e : i3
  %x = comb.sub %or, %and : i3
  %n1 = comb.mux %we, %x, %r1 : i3
  %n0 = comb.mux %we, %x, %r0 : i3
  %r1 = seq.firreg %n1 clock %clk {name = "r"} : i3
  %r0 = seq.firreg %n0 clock %clk {name = "r"} : i3
  %q = comb.mux %sel, %r1, %r0 : i3
  hw.output %q : i3
}

hw.module @uc(in %clk : !seq.clock, in %we : i1, in %sel : i1, in %d : i3, in %e : i3, out q : i3) {
  %ones = hw.constant -1 : i3
  %x = comb.xor %d, %e : i3
  %n1 = comb.mux %we, %x, %r1 : i3
  %n0 = comb.mux %we, %x, %r0 : i3
  %r1 = seq.firreg %n1 clock %clk {name = "r"} : i3
  %r0 = seq.firreg %n0 clock %clk {name = "r"} : i3
  %i = comb.xor %r0, %ones : i3
  %q = comb.mux %sel, %r1, %i : i3
  hw.output %q : i3
}

hw.module @va(in %clk : !seq.clock, in %we : i1, in %sel : i1, in %d : i3, in %k : i32, out q : i3) {
  %key = hw.constant 305419896 : i32
  %zero = hw.constant 0 : i3
  %rare = comb.icmp eq %k, %key : i32
  %m0 = comb.mux %we, %d, %p0 : i3
  %m1 = comb.mux %we, %d, %p1 : i3
  %p0 = seq.firreg %m0 clock %clk {name = "p"} : i3
  %p1 = seq.firreg %m1 clock %clk {name = "p"} : i3
  %n0 = comb.mux %we, %p0, %r0 : i3
  %n1 = comb.mux %we, %p1, %r1 : i3
  %r0 = seq.firreg %n0 clock %clk {name = "r"} : i3
  %r1 = seq.firreg %n1 clock %clk {name = "r"} : i3
  %one = comb.mux %sel, %r1, %r0 : i3
  %q = comb.mux %rare, %one, %zero : i3
  hw.output %q : i3
}

hw.module @vb(in %clk : !seq.clock, in %we : i1, in %sel : i1, in %d : i3, in %k : i32, out q : i3) {
  %key = hw.constant 305419896 : i32
  %zero = hw.constant 0 : i3
  %t = hw.constant 1 : i1
  %rare = comb.icmp eq %key, %k : i32
  %nsel = comb.xor %sel, %t : i1
  %mx = comb.mux %we, %d, %px : i3
  %my = comb.mux %we, %d, %py : i3
  %px = seq.firreg %mx clock %clk {name = "p"} : i3
  %py = seq.firreg %my clock %clk {name = "p"} : i3
  %nx = comb.mux %we, %px, %x : i3
  %ny = comb.mux %we, %py, %y : i3
  %x = seq.firreg %nx clock %clk {name = "r"} : i3
  %y = seq.firreg %ny clock %clk {name = "r"} : i3
  %one = comb.mux %nsel, %y, %x : i3
  %q = comb.mux %rare, %one, %zero : i3
  hw.output %q : i3
}

hw.module @ma(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i3, out q : i3) {
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %rd = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <4 x 3>
  hw.output %rd : i3
}

hw.module @mb(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i3, out q : i3) {
  %z = hw.constant 0 : i1
  %c1 = hw.constant 1 : i2
  %wide = comb.concat %z, %d : i1, i3
  %up = comb.add %wa, %c1 : i2
  %addr = comb.sub %up, %c1 : i2
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 4>
  %rd = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 4>
  seq.firmem.write_port %ram[%addr] = %wide, clock %clk enable %we : <4 x 4>
  %q = comb.extract %rd from 0 : (i4) -> i3
  hw.output %q : i3
}

hw.module @mc(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i3, out q : i3) {
  %c1 = hw.constant 1 : i2
  %addr = comb.add %wa, %c1 : i2
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <4 x 3>
  %rd = seq.firmem.read_port %ram[%ra], clock %clk : <4 x 3>
  seq.firmem.write_port %ram[%addr] = %d, clock %clk enable %we : <4 x 3>
  hw.output %rd : i3
}

hw.module @ka(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i3, out q : i6) {
  %ones = hw.constant -1 : i3
  %nd = comb.xor %d, %ones : i3
  %b0 = seq.firmem name "bank" 0, 1, undefined, undefined : <4 x 3>
  %b1 = seq.firmem name "bank" 0, 1, undefined, undefined : <4 x 3>
  %r0 = seq.firmem.read_port %b0[%ra], clock %clk : <4 x 3>
  %r1 = seq.firmem.read_port %b1[%ra], clock %clk : <4 x 3>
  seq.firmem.write_port %b0[%wa] = %d, clock %clk enable %we : <4 x 3>
  seq.firmem.write_port %b1[%wa] = %nd, clock %clk enable %we : <4 x 3>
  %q = comb.concat %r0, %r1 : i3, i3
  hw.output %q : i6
}

hw.module @kb(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i3, out q : i6) {
  %ones = hw.constant -1 : i3
  %nd = comb.xor %d, %ones : i3
  %b1 = seq.firmem name "bank" 0, 1, undefined, undefined : <4 x 3>
  %b0 = seq.firmem name "bank" 0, 1, undefined, undefined : <4 x 3>
  %r1 = seq.firmem.read_port %b1[%ra], clock %clk : <4 x 3>
  %r0 = seq.firmem.read_port %b0[%ra], clock %clk : <4 x 3>
  seq.firmem.write_port %b1[%wa] = %nd, clock %clk enable %we : <4 x 3>
  seq.firmem.write_port %b0[%wa] = %d, clock %clk enable %we : <4 x 3>
  %q = comb.concat %r0, %r1 : i3, i3
  hw.output %q : i6
}

hw.module @md(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i3, out q : i3) {
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <3 x 3>
  %rd = seq.firmem.read_port %ram[%ra], clock %clk : <3 x 3>
  seq.firmem.write_port %ram[%wa] = %d, clock %clk enable %we : <3 x 3>
  hw.output %rd : i3
}

hw.module @me(in %clk : !seq.clock, in %ra : i2, in %wa : i2, in %we : i1, in %d : i3, out q : i3) {
  %z = hw.constant 0 : i1
  %ra3 = comb.concat %z, %ra : i1, i2
  %wa3 = comb.concat %z, %wa : i1, i2
  %ram = seq.firmem name "ram" 0, 1, undefined, undefined : <8 x 3>
  %rd = seq.firmem.read_port %ram[%ra3], clock %clk : <8 x 3>
  seq.firmem.write_port %ram[%wa3] = %d, clock %clk enable %we : <8 x 3>
  hw.output %rd : i3
}
