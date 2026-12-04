module {
  hw.module @M(in %clk : !seq.clock, in %id : i4, in %d : i4, out q : i4) {
    %r = seq.firreg %0 clock %clk : i4
    %0 = comb.add %d, %id : i4
    %1 = comb.xor %r, %id : i4
    hw.output %1 : i4
  }
  hw.module @Top(in %clk : !seq.clock, in %x : i4, out y : i4) attributes {foldsim.netlist} {
    %c0_i4 = hw.constant 0 : i4
    %c4_i4 = hw.constant 4 : i4
    %a.q = hw.instance "a" @M(clk: %clk: !seq.clock, id: %c0_i4: i4, d: %x: i4) -> (q: i4)
    %b.q = hw.instance "b" @M(clk: %clk: !seq.clock, id: %c4_i4: i4, d: %a.q: i4) -> (q: i4)
    hw.output %b.q : i4
  }
}
