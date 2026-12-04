module {
  hw.module @M(in %clk : !seq.clock, in %r : !hw.struct<id: i4, pay: i8>, in %w : i12, out o : !hw.array<2xi4>, out q : i8) {
    %z4 = hw.constant 0 : i4
    %z8 = hw.constant 0 : i8
    %o = hw.array_create %z4, %z4 : i4
    hw.output %o, %z8 : !hw.array<2xi4>, i8
  }
  hw.module @S(in %clk : !seq.clock, in %d : i8, in %en : i1, out q : i8) {
    %z2 = hw.constant 0 : i2
    %z6 = hw.constant 0 : i6
    %z4 = hw.constant 0 : i4
    %z3 = hw.constant 0 : i3
    %s__w0 = seq.firreg %z2 clock %clk : i2
    %s__w1 = seq.firreg %z6 clock %clk : i6
    %a.x = seq.firreg %z4 clock %clk {name = "a.x"} : i4
    %a.y = seq.firreg %z4 clock %clk {name = "a.y"} : i4
    %v0 = seq.firreg %z4 clock %clk {name = "v[0]"} : i4
    %v1 = seq.firreg %z4 clock %clk {name = "v[1]"} : i4
    %n = seq.firreg %z3 clock %clk : i3
    hw.output %d : i8
  }
}
