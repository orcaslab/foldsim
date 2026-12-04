hw.module @Ok(in %clk : !seq.clock, in %d : i8, out q : i8) {
  %c1 = hw.constant 1 : i8
  %e = comb.and %d, %c1 : i8
  %n = comb.add %foldsim_obs_acc__n, %e : i8
  %foldsim_obs_acc__n = seq.firreg %n clock %clk : i8
  %r = seq.firreg %d clock %clk : i8
  hw.output %r : i8
}
