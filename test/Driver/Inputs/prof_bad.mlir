hw.module @Bad(in %clk : !seq.clock, in %d : i8, out q : i8) {
  %c1 = hw.constant 1 : i8
  %n = comb.add %foldsim_obs_acc__n, %c1 : i8
  %foldsim_obs_acc__n = seq.firreg %n clock %clk : i8
  %x = comb.xor %d, %foldsim_obs_acc__n : i8
  %r = seq.firreg %x clock %clk : i8
  hw.output %r : i8
}
