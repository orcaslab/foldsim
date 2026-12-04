// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=hot b=tree},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=SOLVED
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=hot b=other},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=DIFF

// Two forms of one select that the canonicalizer leaves apart -- a word read
// one-hot (each element gated by its compare of the index, ORed) against a
// tree of selects on the index's bits -- over words of 40 bits: more input
// bits than are enumerated. The pair is decided by the solver, a bit at a
// time, on the two as and-inverter graphs. `other` reads two of the elements
// the other way round: refused with an assignment of the inputs at which the
// two differ, both computed there.

// SOLVED: foldsim-equiv: the same: 1 values{{.*}}1 shown by the solver
// DIFF: foldsim-equiv: the two modules differ: out:q: {{.*}} against {{.*}} at {{.*}}i=

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=gated b=plain},canonicalize,cse,foldsim-equiv{step=check zeros})' 2>&1 | FileCheck %s --check-prefix=ZEROS
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=gated b=plain},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=FREE
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=set b=plain},canonicalize,cse,foldsim-equiv{step=check zeros})' 2>&1 | FileCheck %s --check-prefix=SET

// `zeros`: a register of one module alone that starts at zero and keeps
// zero. `gated` holds two flags the other has not, each ORing the other
// into the output; each one's next value is the other ANDed with an input,
// so the two keep one another zero from the start (neither alone does: both
// are taken zero first). Without `zeros` they are states of their own, and
// the output depends on them: refused. `set` can set its flag by an input:
// it is not kept zero, stays a state of its own, and is refused.

// ZEROS: foldsim-equiv: the same: 2 values
// FREE: foldsim-equiv: the two modules differ: out:q:
// SET: foldsim-equiv: the two modules differ: out:q:

// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=build a=under b=flat inside=logic ordered},canonicalize,cse,foldsim-equiv{step=check})' 2>&1 | FileCheck %s --check-prefix=NAMES

// `inside`: an instance left out of a register's name wherever it is on the
// way to it (a module's model inlined in the module). `ordered`: the states
// of one name paired in the order written, with no search for the pairing.

// NAMES: foldsim-equiv: the same: 4 values

hw.module @hot(in %i : i2, in %x0 : i40, in %x1 : i40, in %x2 : i40, in %x3 : i40, out q : i40) {
  %c0 = hw.constant 0 : i2
  %c1 = hw.constant 1 : i2
  %c2 = hw.constant 2 : i2
  %c3 = hw.constant 3 : i2
  %z = hw.constant 0 : i40
  %e0 = comb.icmp eq %i, %c0 : i2
  %e1 = comb.icmp eq %i, %c1 : i2
  %e2 = comb.icmp eq %i, %c2 : i2
  %e3 = comb.icmp eq %i, %c3 : i2
  %g0 = comb.mux %e0, %x0, %z : i40
  %g1 = comb.mux %e1, %x1, %z : i40
  %g2 = comb.mux %e2, %x2, %z : i40
  %g3 = comb.mux %e3, %x3, %z : i40
  %q = comb.or %g0, %g1, %g2, %g3 : i40
  hw.output %q : i40
}

hw.module @tree(in %i : i2, in %x0 : i40, in %x1 : i40, in %x2 : i40, in %x3 : i40, out q : i40) {
  %lo = comb.extract %i from 0 : (i2) -> i1
  %hi = comb.extract %i from 1 : (i2) -> i1
  %a = comb.mux %lo, %x1, %x0 : i40
  %b = comb.mux %lo, %x3, %x2 : i40
  %q = comb.mux %hi, %b, %a : i40
  hw.output %q : i40
}

hw.module @other(in %i : i2, in %x0 : i40, in %x1 : i40, in %x2 : i40, in %x3 : i40, out q : i40) {
  %lo = comb.extract %i from 0 : (i2) -> i1
  %hi = comb.extract %i from 1 : (i2) -> i1
  %a = comb.mux %lo, %x1, %x0 : i40
  %b = comb.mux %lo, %x2, %x3 : i40
  %q = comb.mux %hi, %b, %a : i40
  hw.output %q : i40
}

hw.module @gated(in %clk : !seq.clock, in %d : i8, in %go : i1, out q : i8) {
  %fn = comb.and %g, %go : i1
  %gn = comb.and %f, %go : i1
  %f = seq.firreg %fn clock %clk {name = "f"} : i1
  %g = seq.firreg %gn clock %clk {name = "g"} : i1
  %r = seq.firreg %d clock %clk {name = "r"} : i8
  %any = comb.or %f, %g : i1
  %ones = hw.constant -1 : i8
  %q = comb.mux %any, %ones, %r : i8
  hw.output %q : i8
}

hw.module @set(in %clk : !seq.clock, in %d : i8, in %go : i1, out q : i8) {
  %fn = comb.or %f, %go : i1
  %f = seq.firreg %fn clock %clk {name = "f"} : i1
  %r = seq.firreg %d clock %clk {name = "r"} : i8
  %ones = hw.constant -1 : i8
  %q = comb.mux %f, %ones, %r : i8
  hw.output %q : i8
}

hw.module @plain(in %clk : !seq.clock, in %d : i8, in %go : i1, out q : i8) {
  %r = seq.firreg %d clock %clk {name = "r"} : i8
  hw.output %r : i8
}

hw.module @under(in %clk : !seq.clock, in %d : i8, out q : i8) {
  %a = seq.firreg %d clock %clk {name = "u/logic/r"} : i8
  %b = seq.firreg %a clock %clk {name = "u/logic/r"} : i8
  %c = seq.firreg %b clock %clk {name = "logic/s"} : i8
  hw.output %c : i8
}

hw.module @flat(in %clk : !seq.clock, in %d : i8, out q : i8) {
  %a = seq.firreg %d clock %clk {name = "u/r"} : i8
  %b = seq.firreg %a clock %clk {name = "u/r"} : i8
  %c = seq.firreg %b clock %clk {name = "s"} : i8
  hw.output %c : i8
}
