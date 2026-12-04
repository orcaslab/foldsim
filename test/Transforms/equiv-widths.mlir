// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=narrow b=wide},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=narrowa b=widea},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=narrow b=leaks},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF

// A register of one width in one module and a wider one in the other (a size
// that follows a count): one state of the fewer bits, the wider one's those
// bits with zeros above. `wide` counts modulo 4 in 3 bits, its top bit zero
// from reset on: the same as `narrow`'s 2 bits. `leaks` sets the top bit:
// its next value differs from `narrow`'s with zeros above.

// (`narrowa`, `widea`: the same as arrays of one element, a buffer whose
// word's width follows the count.)

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=fielda b=fieldb},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SAME
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=fielda b=fieldc},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF

// (`fielda`, `fieldb`: a word of fields {flag, tag, data} whose tag is 2 bits
// in one and 3 in the other, behind a second register that copies it: the
// narrower word's bits sit in the wider one's at places that keep their
// order, the tag's third bit zero between -- found from what the two write,
// the copy once the first is known. `fieldc` sets that bit: refused.)

// SAME: foldsim-equiv: the same
// SAME-NOT: error
// DIFF: error: foldsim-equiv

hw.module @narrow(in %clk : !seq.clock, in %reset : i1, in %en : i1, out q : i1) {
  %c0 = hw.constant 0 : i2
  %c1 = hw.constant 1 : i2
  %c3 = hw.constant 3 : i2
  %next = comb.add %cnt, %c1 : i2
  %mux = comb.mux %en, %next, %cnt : i2
  %cnt = seq.firreg %mux clock %clk reset sync %reset, %c0 {name = "cnt"} : i2
  %q = comb.icmp eq %cnt, %c3 : i2
  hw.output %q : i1
}

hw.module @wide(in %clk : !seq.clock, in %reset : i1, in %en : i1, out q : i1) {
  %c0 = hw.constant 0 : i3
  %c1 = hw.constant 1 : i3
  %c3 = hw.constant 3 : i3
  %c4 = hw.constant 4 : i3
  %sum = comb.add %cnt, %c1 : i3
  %next = comb.modu %sum, %c4 : i3
  %mux = comb.mux %en, %next, %cnt : i3
  %cnt = seq.firreg %mux clock %clk reset sync %reset, %c0 {name = "cnt"} : i3
  %q = comb.icmp eq %cnt, %c3 : i3
  hw.output %q : i1
}

hw.module @leaks(in %clk : !seq.clock, in %reset : i1, in %en : i1, out q : i1) {
  %c0 = hw.constant 0 : i3
  %c1 = hw.constant 1 : i3
  %c3 = hw.constant 3 : i3
  %sum = comb.add %cnt, %c1 : i3
  %mux = comb.mux %en, %sum, %cnt : i3
  %cnt = seq.firreg %mux clock %clk reset sync %reset, %c0 {name = "cnt"} : i3
  %q = comb.icmp eq %cnt, %c3 : i3
  hw.output %q : i1
}

hw.module @narrowa(in %clk : !seq.clock, in %reset : i1, in %d : i2, out q : i2) {
  %c0 = hw.aggregate_constant [0 : i2] : !hw.array<1xi2>
  %a = hw.array_create %d : i2
  %buf = seq.firreg %a clock %clk reset sync %reset, %c0 {name = "buf"} : !hw.array<1xi2>
  %i = hw.constant 0 : i0
  %q = hw.array_get %buf[%i] : !hw.array<1xi2>, i0
  hw.output %q : i2
}

hw.module @widea(in %clk : !seq.clock, in %reset : i1, in %d : i2, out q : i2) {
  %c0 = hw.aggregate_constant [0 : i3] : !hw.array<1xi3>
  %z = hw.constant 0 : i1
  %w = comb.concat %z, %d : i1, i2
  %a = hw.array_create %w : i3
  %buf = seq.firreg %a clock %clk reset sync %reset, %c0 {name = "buf"} : !hw.array<1xi3>
  %i = hw.constant 0 : i0
  %e = hw.array_get %buf[%i] : !hw.array<1xi3>, i0
  %q = comb.extract %e from 0 : (i3) -> i2
  hw.output %q : i2
}

hw.module @fielda(in %clk : !seq.clock, in %reset : i1, in %en : i1, in %f : i1, in %t : i2, in %d : i3, out q : i3, out qt : i2, out qf : i1) {
  %c0 = hw.constant 0 : i6
  %w = comb.concat %f, %t, %d : i1, i2, i3
  %n = comb.mux %en, %w, %word : i6
  %word = seq.firreg %n clock %clk reset sync %reset, %c0 {name = "word"} : i6
  %copy = seq.firreg %word clock %clk reset sync %reset, %c0 {name = "copy"} : i6
  %q = comb.extract %copy from 0 : (i6) -> i3
  %qt = comb.extract %copy from 3 : (i6) -> i2
  %qf = comb.extract %copy from 5 : (i6) -> i1
  hw.output %q, %qt, %qf : i3, i2, i1
}

hw.module @fieldb(in %clk : !seq.clock, in %reset : i1, in %en : i1, in %f : i1, in %t : i2, in %d : i3, out q : i3, out qt : i2, out qf : i1) {
  %c0 = hw.constant 0 : i7
  %z = hw.constant 0 : i1
  %w = comb.concat %f, %z, %t, %d : i1, i1, i2, i3
  %n = comb.mux %en, %w, %word : i7
  %word = seq.firreg %n clock %clk reset sync %reset, %c0 {name = "word"} : i7
  %copy = seq.firreg %word clock %clk reset sync %reset, %c0 {name = "copy"} : i7
  %q = comb.extract %copy from 0 : (i7) -> i3
  %qt = comb.extract %copy from 3 : (i7) -> i2
  %qf = comb.extract %copy from 6 : (i7) -> i1
  hw.output %q, %qt, %qf : i3, i2, i1
}

hw.module @fieldc(in %clk : !seq.clock, in %reset : i1, in %en : i1, in %f : i1, in %t : i2, in %d : i3, out q : i3, out qt : i2, out qf : i1) {
  %c0 = hw.constant 0 : i7
  %top = comb.extract %d from 2 : (i3) -> i1
  %w = comb.concat %f, %top, %t, %d : i1, i1, i2, i3
  %n = comb.mux %en, %w, %word : i7
  %word = seq.firreg %n clock %clk reset sync %reset, %c0 {name = "word"} : i7
  %copy = seq.firreg %word clock %clk reset sync %reset, %c0 {name = "copy"} : i7
  %q = comb.extract %copy from 0 : (i7) -> i3
  %qt = comb.extract %copy from 3 : (i7) -> i2
  %qf = comb.extract %copy from 6 : (i7) -> i1
  hw.output %q, %qt, %qf : i3, i2, i1
}
