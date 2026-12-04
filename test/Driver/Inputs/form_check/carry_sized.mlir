module {
  hw.module @Unit(in %clk : !seq.clock, in %rst : i1, in %d : i8, in %N_k0 : i1, in %N_k1 : i1, out q : i8) attributes {foldsim.runtime_inputs = ["N_k0=param_N@8=1/1=1/2=1/3=0/4=0/5=1/6=1/7=1", "N_k1=param_N@8=1/1=0/2=0/3=1/4=1/5=1/6=1/7=1"]} {
    %c0_i8 = hw.constant 0 : i8
    %c0_i4 = hw.constant 0 : i4
    %c0_i2 = hw.constant 0 : i2
    %c0_i3 = hw.constant 0 : i3
    %c-1_i2 = hw.constant -1 : i2
    %false = hw.constant false
    %true = hw.constant true
    %c0_i5 = hw.constant 0 : i5
    %0 = comb.extract %d from 0 : (i8) -> i1
    %1 = comb.xor %rst, %true : i1
    %2 = comb.extract %d from 0 : (i8) -> i2
    %3 = comb.concat %false, %2 : i1, i2
    %4 = comb.concat %N_k0, %c-1_i2 : i1, i2
    %5 = comb.extract %d from 4 : (i8) -> i4
    %6 = comb.mux %rst, %c0_i4, %5 : i4
    %7 = comb.extract %d from 0 : (i8) -> i4
    %8 = comb.mux %rst, %c0_i4, %7 : i4
    %b = seq.firreg %6 clock %clk : i4
    %a = seq.firreg %8 clock %clk : i4
    %9 = comb.concat %c0_i4, %a : i4, i4
    %10 = comb.concat %c0_i4, %b : i4, i4
    %11 = comb.add %9, %10 : i8
    %12 = comb.mux %rst, %c0_i8, %11 : i8
    %s = seq.firreg %12 clock %clk : i8
    %p = seq.firreg %22 clock %clk : i3
    %13 = comb.concat %c0_i5, %p : i5, i3
    %14 = comb.xor %s, %13 : i8
    %15 = comb.extract %p from 0 : (i3) -> i1
    %16 = comb.add %15, %0 : i1
    %17 = comb.and %1, %16 : i1
    %18 = comb.add %p, %3 : i3
    %19 = comb.and %18, %4 : i3
    %20 = comb.mux %rst, %c0_i3, %19 : i3
    %21 = comb.concat %c0_i2, %17 : i2, i1
    %22 = comb.mux %N_k1, %20, %21 : i3
    hw.output %14 : i8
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
    %true = hw.constant true
    %0 = comb.extract %x from 15 : (i16) -> i1
    %1 = comb.extract %x from 0 : (i16) -> i8
    %g_0.u.q = hw.instance "g_0.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %1: i8, N_k0: %true: i1, N_k1: %true: i1) -> (q: i8)
    %logic.y, %logic.g_1_u_d, %logic.g_2_u_d = hw.instance "logic" @Top_model(clk: %clk: !seq.clock, x: %x: i16, g_0_u_q: %g_0.u.q: i8, g_1_u_q: %g_1.u.q: i8, g_2_u_q: %g_2.u.q: i8) -> (y: i16, g_1_u_d: i8, g_2_u_d: i8)
    %g_1.u.q = hw.instance "g_1.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %logic.g_1_u_d: i8, N_k0: %true: i1, N_k1: %true: i1) -> (q: i8)
    %g_2.u.q = hw.instance "g_2.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %logic.g_2_u_d: i8, N_k0: %true: i1, N_k1: %true: i1) -> (q: i8)
    hw.output %logic.y : i16
  }
}

