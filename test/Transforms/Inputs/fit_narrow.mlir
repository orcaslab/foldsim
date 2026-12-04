module {
  hw.module @M(in %clk : !seq.clock, in %a : i2, in %only_s : i2, out o : i2, out p : i2, out s : i4) {
    %c0_i2 = hw.constant 0 : i2
    %false = hw.constant false
    %r = seq.firreg %a clock %clk : i2
    %0 = comb.xor %a, %r : i2
    %2 = comb.extract %only_s from 0 : (i2) -> i1
    %1 = comb.concat %2, %false, %only_s : i1, i1, i2
    hw.output %r, %0, %1 : i2, i2, i4
  }
  hw.module @Flip(in %a : i2, out o : i2) {
    %c-2_i2 = hw.constant -2 : i2
    %0 = comb.xor %a, %c-2_i2 : i2
    hw.output %0 : i2
  }
}
