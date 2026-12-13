// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-clock-gates,canonicalize)' --split-input-file --verify-diagnostics | FileCheck %s

// A latch-based clock gate (an ICG cell's model: the clock ANDed with a latch
// of the enable, transparent while the clock is low) in a module, clocking
// its registers, a memory and an instance: each moves to the source clock,
// enabled by the latch's input as it is while the clock is low (%en). A
// synchronous reset is gated, an asynchronous one is not. The child gets an
// enable input beside its clock, which an ungated instance feeds true.
// CHECK-LABEL: hw.module @Child(in %clk : !seq.clock, in %d : i8, in %clk_foldsim_enable : i1, out q : i8)
// CHECK-NEXT:    [[N:%.+]] = comb.mux %clk_foldsim_enable, %d, %q : i8
// CHECK-NEXT:    %q = seq.firreg [[N]] clock %clk : i8
// CHECK-NEXT:    hw.output %q : i8
hw.module @Child(in %clk : !seq.clock, in %d : i8, out q : i8) {
  %q = seq.firreg %d clock %clk : i8
  hw.output %q : i8
}
// CHECK-LABEL: hw.module @Top(
// CHECK-NOT:     llhd.
// CHECK-DAG:     [[SN:%.+]] = comb.mux %en, %d, %s : i8
// CHECK-DAG:     [[SR:%.+]] = comb.and bin %rst, %en : i1
// CHECK-DAG:     %s = seq.firreg [[SN]] clock %clk reset sync [[SR]], %c0_i8 : i8
// CHECK-DAG:     [[AN:%.+]] = comb.mux %en, %d, %a : i8
// CHECK-DAG:     %a = seq.firreg [[AN]] clock %clk reset async %rst, %c0_i8 : i8
// CHECK-DAG:     [[WE:%.+]] = comb.and bin %we, %en : i1
// CHECK-DAG:     seq.firmem.write_port %mem[%addr] = %d, clock %clk enable [[WE]] :
// CHECK-DAG:     hw.instance "g" @Child(clk: %clk: !seq.clock, d: %d: i8, clk_foldsim_enable: %en: i1) -> (q: i8)
// CHECK-DAG:     hw.instance "u" @Child(clk: %clk: !seq.clock, d: %d: i8, clk_foldsim_enable: %true: i1) -> (q: i8)
// CHECK-NOT:     seq.to_clock
// CHECK-NOT:     seq.clock_gate
// CHECK:       }
hw.module @Top(in %clk : !seq.clock, in %rst : i1, in %en : i1, in %we : i1,
               in %addr : i4, in %ra : i4, in %d : i8,
               out s : i8, out a : i8, out g : i8, out u : i8, out r : i8) {
  %true = hw.constant true
  %c0_i8 = hw.constant 0 : i8
  %bit = seq.from_clock %clk
  %low = comb.xor %bit, %true : i1
  %latch = llhd.sig name "icg/en_latched" : <i1>
  %data = comb.and %low, %en : i1
  llhd.assign %latch, %data if %low : i1
  %held = llhd.prb %latch : i1
  %gated = comb.and %bit, %held : i1
  %gclk = seq.to_clock %gated
  %s = seq.firreg %d clock %gclk reset sync %rst, %c0_i8 : i8
  %a = seq.firreg %d clock %gclk reset async %rst, %c0_i8 : i8
  %mem = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  seq.firmem.write_port %mem[%addr] = %d, clock %gclk enable %we : <16 x 8>
  %r = seq.firmem.read_port %mem[%ra], clock %clk : <16 x 8>
  %g.q = hw.instance "g" @Child(clk: %gclk: !seq.clock, d: %d: i8) -> (q: i8)
  %u.q = hw.instance "u" @Child(clk: %clk: !seq.clock, d: %d: i8) -> (q: i8)
  hw.output %s, %a, %g.q, %u.q, %r : i8, i8, i8, i8, i8
}

// -----

// A seq.clock_gate of a seq.clock_gate: one enable, both ANDed; a read of
// latency 1 is enabled by the gate, a read of latency 0 is left alone.
// CHECK-LABEL: hw.module @Chain(
// CHECK-DAG:     [[E:%.+]] = comb.and bin %b, %a : i1
// CHECK-DAG:     [[N:%.+]] = comb.mux [[E]], %d, %q : i8
// CHECK-DAG:     %q = seq.firreg [[N]] clock %clk : i8
// CHECK-DAG:     seq.firmem.read_port %m1[%addr], clock %clk enable [[E]] :
// CHECK-DAG:     seq.firmem.read_port %m0[%addr], clock %clk :
// CHECK-NOT:     seq.clock_gate
// CHECK:       }
hw.module @Chain(in %clk : !seq.clock, in %a : i1, in %b : i1, in %addr : i4,
                 in %d : i8, out q : i8, out r1 : i8, out r0 : i8) {
  %g1 = seq.clock_gate %clk, %a
  %g2 = seq.clock_gate %g1, %b
  %q = seq.firreg %d clock %g2 : i8
  %m1 = seq.firmem 1, 1, undefined, undefined : <16 x 8>
  %m0 = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  seq.firmem.write_port %m1[%addr] = %d, clock %clk : <16 x 8>
  seq.firmem.write_port %m0[%addr] = %d, clock %clk : <16 x 8>
  %r1 = seq.firmem.read_port %m1[%addr], clock %g2 : <16 x 8>
  %r0 = seq.firmem.read_port %m0[%addr], clock %g2 : <16 x 8>
  hw.output %q, %r1, %r0 : i8, i8, i8
}

// -----

// Gates nested across modules: the parent gates the child's clock, and the
// child gates it again with a latch of its own. The child's register is
// enabled by both; its clock is the parent's.
// CHECK-LABEL: hw.module @Inner(in %clk : !seq.clock, in %e2 : i1, in %d : i8, in %clk_foldsim_enable : i1, out q : i8)
// CHECK-NOT:     llhd.
// CHECK-NOT:     seq.from_clock
// CHECK-DAG:     [[E:%.+]] = comb.and bin %e2, %clk_foldsim_enable : i1
// CHECK-DAG:     [[N:%.+]] = comb.mux [[E]], %d, %q : i8
// CHECK-DAG:     %q = seq.firreg [[N]] clock %clk : i8
// CHECK-LABEL: hw.module @Outer(
// CHECK:         hw.instance "i" @Inner(clk: %clk: !seq.clock, e2: %e2: i1, d: %d: i8, clk_foldsim_enable: %e1: i1)
hw.module @Inner(in %clk : !seq.clock, in %e2 : i1, in %d : i8, out q : i8) {
  %true = hw.constant true
  %bit = seq.from_clock %clk
  %low = comb.xor %bit, %true : i1
  %latch = llhd.sig name "icg/en_latched" : <i1>
  llhd.assign %latch, %e2 if %low : i1
  %held = llhd.prb %latch : i1
  %gated = comb.and %bit, %held : i1
  %gclk = seq.to_clock %gated
  %q = seq.firreg %d clock %gclk : i8
  hw.output %q : i8
}
hw.module @Outer(in %clk : !seq.clock, in %e1 : i1, in %e2 : i1, in %d : i8, out q : i8) {
  %g = seq.clock_gate %clk, %e1
  %i.q = hw.instance "i" @Inner(clk: %g: !seq.clock, e2: %e2: i1, d: %d: i8) -> (q: i8)
  hw.output %i.q : i8
}

// -----

// A latch that is not transparent while the clock is low (its enable is the
// clock itself) is no clock gate: the gated clock is left as it is.
// CHECK-LABEL: hw.module @NotGate(
// CHECK:         llhd.sig
// CHECK:         seq.to_clock
hw.module @NotGate(in %clk : !seq.clock, in %en : i1, in %d : i8, out q : i8) {
  %bit = seq.from_clock %clk
  %latch = llhd.sig name "l" : <i1>
  llhd.assign %latch, %en if %bit : i1
  %held = llhd.prb %latch : i1
  %gated = comb.and %bit, %held : i1
  %gclk = seq.to_clock %gated
  %q = seq.firreg %d clock %gclk : i8
  hw.output %q : i8
}

// -----

// A gated clock used as a value is refused.
hw.module @AsValue(in %clk : !seq.clock, in %en : i1, out c : i1) {
  // expected-note @+1 {{the clock gate}}
  %g = seq.clock_gate %clk, %en
  // expected-error @+1 {{a gated clock used by 'seq.from_clock'}}
  %b = seq.from_clock %g
  hw.output %b : i1
}
