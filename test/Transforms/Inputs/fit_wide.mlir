module {
  hw.module @M(in %clk : !seq.clock, in %a : i3, in %last_s : i3, in %first_s : i3, out o : i3, out p : i3, out s : i4) {
    %c3_i3 = hw.constant 3 : i3
    %false = hw.constant false
    %r = seq.firreg %0 clock %clk : i3
    %0 = comb.and %a, %c3_i3 : i3
    %1 = comb.xor %a, %r : i3
    %2 = comb.extract %last_s from 0 : (i3) -> i1
    %4 = comb.concat %2, %first_s : i1, i3
    hw.output %r, %1, %4 : i3, i3, i4
  }
  hw.module @Flip(in %a : i3, out o : i3) {
    %c-4_i3 = hw.constant -4 : i3
    %0 = comb.xor %a, %c-4_i3 : i3
    hw.output %0 : i3
  }
  hw.module @Top(in %clk : !seq.clock, in %x : i3, out y : i4) attributes {foldsim.netlist} {
    %u.o, %u.p, %u.s = hw.instance "u" @M(clk: %clk: !seq.clock, a: %x: i3, last_s: %x: i3, first_s: %x: i3) -> (o: i3, p: i3, s: i4)
    %f.o = hw.instance "f" @Flip(a: %u.o: i3) -> (o: i3)
    hw.output %u.s : i4
  }
}
