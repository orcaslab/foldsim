module {
  hw.module @Unit(in %clk : !seq.clock, in %rst : i1, in %d : i8, out q : i8) {
    %c0_i6 = hw.constant 0 : i6
    %c0_i8 = hw.constant 0 : i8
    %c0_i4 = hw.constant 0 : i4
    %c0_i2 = hw.constant 0 : i2
    %0 = comb.extract %d from 0 : (i8) -> i2
    %1 = comb.extract %d from 0 : (i8) -> i4
    %2 = comb.mux %rst, %c0_i4, %1 : i4
    %3 = comb.extract %d from 4 : (i8) -> i4
    %4 = comb.mux %rst, %c0_i4, %3 : i4
    %a = seq.firreg %2 clock %clk : i4
    %b = seq.firreg %4 clock %clk : i4
    %5 = comb.concat %c0_i4, %a : i4, i4
    %6 = comb.concat %c0_i4, %b : i4, i4
    %7 = comb.add %5, %6 : i8
    %8 = comb.mux %rst, %c0_i8, %7 : i8
    %s = seq.firreg %8 clock %clk : i8
    %9 = comb.add %p, %0 : i2
    %10 = comb.mux %rst, %c0_i2, %9 : i2
    %p = seq.firreg %10 clock %clk : i2
    %11 = comb.concat %c0_i6, %p : i6, i2
    %12 = comb.xor %s, %11 : i8
    hw.output %12 : i8
  }
  hw.module private @Top_model(in %clk : !seq.clock, in %x : i16, in %g_0_u_q : i8, in %g_1_u_q : i8, in %g_2_u_q : i8, out y : i16, out g_1_u_d : i8, out g_2_u_d : i8) {
    %false = hw.constant false
    %c2_i8 = hw.constant 2 : i8
    %c1_i8 = hw.constant 1 : i8
    %0 = comb.xor %g_0_u_q, %c1_i8 : i8
    %1 = comb.xor %g_1_u_q, %c2_i8 : i8
    %2 = comb.extract %x from 8 : (i16) -> i7
    %3 = comb.concat %false, %2 : i1, i7
    %4 = comb.xor %g_1_u_q, %3 : i8
    %5 = comb.concat %4, %g_2_u_q : i8, i8
    hw.output %5, %0, %1 : i16, i8, i8
  }
  hw.module @Top(in %clk : !seq.clock, in %x : i16, out y : i16) attributes {foldsim.netlist} {
    %0 = comb.extract %x from 15 : (i16) -> i1
    %1 = comb.extract %x from 0 : (i16) -> i8
    %g_0.u.q = hw.instance "g_0.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %1: i8) -> (q: i8)
    %logic.y, %logic.g_1_u_d, %logic.g_2_u_d = hw.instance "logic" @Top_model(clk: %clk: !seq.clock, x: %x: i16, g_0_u_q: %g_0.u.q: i8, g_1_u_q: %g_1.u.q: i8, g_2_u_q: %g_2.u.q: i8) -> (y: i16, g_1_u_d: i8, g_2_u_d: i8)
    %g_1.u.q = hw.instance "g_1.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %logic.g_1_u_d: i8) -> (q: i8)
    %g_2.u.q = hw.instance "g_2.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %logic.g_2_u_d: i8) -> (q: i8)
    hw.output %logic.y : i16
  }
}

