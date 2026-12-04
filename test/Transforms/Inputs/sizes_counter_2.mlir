// The counter of sizes_counter.mlir as a design would elaborate it at k = 2.
module {
  hw.module @Wraps(in %clk : !seq.clock, out q : i4) {
    %c1_i2 = hw.constant 1 : i2
    %c0_i2 = hw.constant 0 : i2
    %0 = comb.add %c, %c1_i2 : i2
    %c = seq.firreg %0 clock %clk : i2
    %1 = comb.concat %c0_i2, %c : i2, i2
    hw.output %1 : i4
  }
  hw.module @Forgets(in %clk : !seq.clock, out q : i4) {
    %c1_i2 = hw.constant 1 : i2
    %c0_i2 = hw.constant 0 : i2
    %0 = comb.add %c, %c1_i2 : i2
    %c = seq.firreg %0 clock %clk : i2
    %1 = comb.concat %c0_i2, %c : i2, i2
    hw.output %1 : i4
  }
}
