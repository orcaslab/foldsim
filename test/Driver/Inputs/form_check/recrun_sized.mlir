module {
  hw.module @Unit(in %clk : !seq.clock, in %rst : i1, in %d : i8, in %N_k0 : i1, in %N_k1 : i2, out q : i8) attributes {foldsim.runtime_inputs = ["N_k0=param_N@8=1/1=0/2=0/3=0/4=0/5=1/6=1/7=1", "N_k1=param_N@8=3/1=0/2=0/3=1/4=1/5=3/6=3/7=3"], foldsim.split_words = ["s=4@100"]} {
    %c60_i8 = hw.constant 60 : i8
    %false = hw.constant false
    %c-1_i6 = hw.constant -1 : i6
    %c0_i8 = hw.constant 0 : i8
    %true = hw.constant true
    %c0_i15 = hw.constant 0 : i15
    %c0_i6 = hw.constant 0 : i6
    %c0_i2 = hw.constant 0 : i2
    %c0_i3 = hw.constant 0 : i3
    %c0_i7 = hw.constant 0 : i7
    %0 = comb.extract %d from 0 : (i8) -> i6
    %1 = comb.xor %0, %c-1_i6 : i6
    %2 = comb.concat %false, %1, %c0_i8 : i1, i6, i8
    %3 = comb.extract %d from 4 : (i8) -> i1
    %4 = comb.extract %d from 1 : (i8) -> i1
    %5 = comb.or %4, %3 : i1
    %6 = comb.xor %5, %true : i1
    %7 = comb.or %rst, %6 : i1
    %8 = comb.or %rst, %5 : i1
    %9 = comb.extract %d from 0 : (i8) -> i3
    %10 = comb.concat %N_k1, %true : i2, i1
    %11 = comb.and %9, %10 : i3
    %12 = comb.xor %d, %c60_i8 : i8
    %13 = comb.mux %rst, %c0_i8, %12 : i8
    %14 = comb.extract %d from 1 : (i8) -> i6
    %15 = comb.mux %rst, %c0_i6, %14 : i6
    %16 = comb.extract %d from 0 : (i8) -> i1
    %17 = comb.xor %rst, %true : i1
    %18 = comb.and %17, %16 : i1
    %19 = comb.extract %d from 3 : (i8) -> i1
    %20 = comb.extract %d from 5 : (i8) -> i3
    %21 = comb.and %20, %10 : i3
    %22 = comb.mux %rst, %c0_i3, %21 : i3
    %a.data = seq.firreg %13 clock %clk : i8
    %a.addr = seq.firreg %15 clock %clk : i6
    %a.rw = seq.firreg %18 clock %clk : i1
    %23 = comb.concat %a.rw, %a.addr, %a.data : i1, i6, i8
    %a.tag = seq.firreg %22 clock %clk : i3
    %s__w1 = seq.firreg %41 clock %clk : i15
    %24 = comb.extract %s__w1 from 8 : (i15) -> i6
    %25 = comb.extract %s__w1 from 0 : (i15) -> i8
    %26 = comb.extract %s__w1 from 9 : (i15) -> i5
    %27 = comb.extract %s__w1 from 14 : (i15) -> i1
    %28 = comb.concat %27, %c0_i7 : i1, i7
    %29 = comb.concat %false, %26, %c0_i2 : i1, i5, i2
    %30 = comb.concat %c0_i2, %24 : i2, i6
    %s__w0 = seq.firreg %46 clock %clk : i3
    %31 = comb.extract %s__w0 from 0 : (i3) -> i2
    %32 = comb.mux %N_k0, %31, %31 : i2
    %33 = comb.concat %c0_i6, %32 : i6, i2
    %34 = comb.or bin %28, %29, %33 : i8
    %35 = comb.xor %34, %25, %30 : i8
    %sel = seq.firreg %48 clock %clk : i1
    %36 = comb.xor %sel, %true : i1
    %37 = comb.mux %36, %23, %c0_i15 : i15
    %38 = comb.mux %sel, %2, %c0_i15 : i15
    %39 = comb.or %38, %37 : i15
    %40 = comb.mux %7, %c0_i15, %39 : i15
    %41 = comb.mux %8, %40, %s__w1 : i15
    %42 = comb.mux %36, %a.tag, %c0_i3 : i3
    %43 = comb.mux %sel, %11, %c0_i3 : i3
    %44 = comb.or %43, %42 : i3
    %45 = comb.mux %7, %c0_i3, %44 : i3
    %46 = comb.mux %8, %45, %s__w0 : i3
    %47 = comb.xor %sel, %19 : i1
    %48 = comb.and %17, %47 : i1
    hw.output %35 : i8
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
    %c-1_i2 = hw.constant -1 : i2
    %true = hw.constant true
    %0 = comb.extract %x from 15 : (i16) -> i1
    %1 = comb.extract %x from 0 : (i16) -> i8
    %g_0.u.q = hw.instance "g_0.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %1: i8, N_k0: %true: i1, N_k1: %c-1_i2: i2) -> (q: i8)
    %logic.y, %logic.g_1_u_d, %logic.g_2_u_d = hw.instance "logic" @Top_model(clk: %clk: !seq.clock, x: %x: i16, g_0_u_q: %g_0.u.q: i8, g_1_u_q: %g_1.u.q: i8, g_2_u_q: %g_2.u.q: i8) -> (y: i16, g_1_u_d: i8, g_2_u_d: i8)
    %g_1.u.q = hw.instance "g_1.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %logic.g_1_u_d: i8, N_k0: %true: i1, N_k1: %c-1_i2: i2) -> (q: i8)
    %g_2.u.q = hw.instance "g_2.u" @Unit(clk: %clk: !seq.clock, rst: %0: i1, d: %logic.g_2_u_d: i8, N_k0: %true: i1, N_k1: %c-1_i2: i2) -> (q: i8)
    hw.output %logic.y : i16
  }
}

