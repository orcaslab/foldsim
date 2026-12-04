module {
  hw.module @Unit(in %clk : !seq.clock, in %rst : i1, in %d : i8, out q : i8) {
    %c0_i7 = hw.constant 0 : i7
    %c60_i8 = hw.constant 60 : i8
    %true = hw.constant true
    %c-1_i6 = hw.constant -1 : i6
    %c0_i15 = hw.constant 0 : i15
    %c0_i2 = hw.constant 0 : i2
    %c0_i8 = hw.constant 0 : i8
    %c0_i6 = hw.constant 0 : i6
    %false = hw.constant false
    %0 = comb.extract %d from 3 : (i8) -> i1
    %1 = comb.xor %rst, %true : i1
    %2 = comb.extract %d from 0 : (i8) -> i1
    %3 = comb.extract %d from 1 : (i8) -> i6
    %4 = comb.xor %d, %c60_i8 : i8
    %5 = comb.extract %d from 5 : (i8) -> i2
    %6 = comb.extract %d from 0 : (i8) -> i6
    %7 = comb.xor %6, %c-1_i6 : i6
    %8 = comb.extract %d from 0 : (i8) -> i2
    %9 = comb.concat %7, %false : i6, i1
    %10 = comb.extract %d from 1 : (i8) -> i1
    %11 = comb.extract %d from 4 : (i8) -> i1
    %12 = comb.or %10, %11 : i1
    %13 = comb.xor %12, %true : i1
    %14 = comb.or %rst, %13 : i1
    %15 = comb.or %rst, %12 : i1
    %16 = comb.and %1, %2 : i1
    %17 = comb.mux %rst, %c0_i6, %3 : i6
    %18 = comb.mux %rst, %c0_i8, %4 : i8
    %19 = comb.mux %rst, %c0_i2, %5 : i2
    %a.rw = seq.firreg %16 clock %clk : i1
    %a.addr = seq.firreg %17 clock %clk : i6
    %a.data = seq.firreg %18 clock %clk : i8
    %a.tag = seq.firreg %19 clock %clk : i2
    %20 = comb.concat %a.data, %a.addr, %a.rw : i8, i6, i1
    %sel = seq.firreg %22 clock %clk : i1
    %21 = comb.xor %sel, %0 : i1
    %22 = comb.and %1, %21 : i1
    %23 = comb.xor %sel, %true : i1
    %24 = comb.mux %sel, %8, %c0_i2 : i2
    %25 = comb.mux %23, %a.tag, %c0_i2 : i2
    %26 = comb.or %24, %25 : i2
    %27 = comb.mux %sel, %9, %c0_i7 : i7
    %28 = comb.mux %23, %20, %c0_i15 : i15
    %29 = comb.concat %c0_i8, %27 : i8, i7
    %30 = comb.or %29, %28 : i15
    %31 = comb.mux %14, %c0_i2, %26 : i2
    %32 = comb.mux %14, %c0_i15, %30 : i15
    %s__w0 = seq.firreg %33 clock %clk : i2
    %33 = comb.mux %15, %31, %s__w0 : i2
    %s__w1 = seq.firreg %34 clock %clk : i15
    %34 = comb.mux %15, %32, %s__w1 : i15
    %35 = comb.extract %s__w1 from 8 : (i15) -> i6
    %36 = comb.extract %s__w1 from 0 : (i15) -> i8
    %37 = comb.extract %s__w1 from 9 : (i15) -> i6
    %38 = comb.concat %37, %s__w0 : i6, i2
    %39 = comb.concat %c0_i2, %35 : i2, i6
    %40 = comb.xor %38, %36, %39 : i8
    hw.output %40 : i8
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

