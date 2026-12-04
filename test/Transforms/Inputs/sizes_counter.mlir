// A counter that wraps at 2^k, as foldsim-generalize-sizes would leave it for
// k = 4 and k = 2 (its mask a run-time input), and the same without the mask:
// what a generalization that forgot the wrap would leave. With the value 2
// bound, the first is the 2-bit counter of sizes_counter_2.mlir and the
// second is not.
module {
  hw.module @Wraps(in %clk : !seq.clock, in %K_k0 : i4, out q : i4) attributes {foldsim.runtime_inputs = ["K_k0=param_K@4=15/2=3"]} {
    %c1_i4 = hw.constant 1 : i4
    %0 = comb.add %c, %c1_i4 : i4
    %1 = comb.and %0, %K_k0 : i4
    %c = seq.firreg %1 clock %clk : i4
    hw.output %c : i4
  }
  hw.module @Forgets(in %clk : !seq.clock, in %K_k0 : i4, out q : i4) attributes {foldsim.runtime_inputs = ["K_k0=param_K@4=15/2=3"]} {
    %c1_i4 = hw.constant 1 : i4
    %0 = comb.add %c, %c1_i4 : i4
    %c = seq.firreg %0 clock %clk : i4
    hw.output %c : i4
  }
}
