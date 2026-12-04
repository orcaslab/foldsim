module {
  hw.module @Unit(in %clk : !seq.clock, in %rst : i1, in %d : i8, out q : i8) {
    %true = hw.constant true
    %c-1_i6 = hw.constant -1 : i6
    %c0_i2 = hw.constant 0 : i2
    %c0_i8 = hw.constant 0 : i8
    %c60_i8 = hw.constant 60 : i8
    %c0_i17 = hw.constant 0 : i17
    %false = hw.constant false
    %0 = comb.extract %d from 3 : (i8) -> i1
    %1 = comb.xor %rst, %true : i1
    %2 = comb.extract %d from 0 : (i8) -> i1
    %3 = comb.extract %d from 1 : (i8) -> i6
    %4 = comb.xor %d, %c60_i8 : i8
    %5 = comb.extract %d from 5 : (i8) -> i2
    %6 = hw.struct_create (%2, %3, %4, %5) : !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %7 = hw.bitcast %6 : (!hw.struct<rw: i1, addr: i6, data: i8, tag: i2>) -> i17
    %8 = comb.mux %rst, %c0_i17, %7 : i17
    %9 = hw.bitcast %8 : (i17) -> !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %a = seq.firreg %9 clock %clk : !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %10 = comb.extract %d from 0 : (i8) -> i6
    %11 = comb.xor %10, %c-1_i6 : i6
    %12 = comb.extract %d from 0 : (i8) -> i2
    %13 = hw.struct_create (%false, %11, %c0_i8, %12) {sv.namehint = "b"} : !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %14 = hw.bitcast %a : (!hw.struct<rw: i1, addr: i6, data: i8, tag: i2>) -> i17
    %15 = hw.bitcast %13 : (!hw.struct<rw: i1, addr: i6, data: i8, tag: i2>) -> i17
    %16 = comb.extract %d from 1 : (i8) -> i1
    %17 = comb.extract %d from 4 : (i8) -> i1
    %18 = comb.or %16, %17 : i1
    %19 = comb.xor %18, %true : i1
    %20 = comb.or %rst, %19 : i1
    %21 = comb.or %rst, %18 : i1
    %22 = hw.array_create %14, %15 : i17
    %23 = comb.xor %sel, %0 : i1
    %24 = comb.and %1, %23 : i1
    %sel = seq.firreg %24 clock %clk : i1
    %25 = comb.sub %true, %sel : i1
    %26 = hw.array_get %22[%25] : !hw.array<2xi17>, i1
    %27 = comb.mux %20, %c0_i17, %26 : i17
    %28 = comb.mux bin %21, %27, %s : i17
    %s = seq.firreg %28 clock %clk : i17
    %29 = hw.bitcast %s {sv.namehint = "r"} : (i17) -> !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %rw = hw.struct_extract %29["rw"] : !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %addr = hw.struct_extract %29["addr"] : !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %30 = comb.extract %addr from 1 : (i6) -> i5
    %tag = hw.struct_extract %29["tag"] : !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %31 = comb.concat %rw, %30, %tag : i1, i5, i2
    %data = hw.struct_extract %29["data"] : !hw.struct<rw: i1, addr: i6, data: i8, tag: i2>
    %32 = comb.concat %c0_i2, %addr : i2, i6
    %33 = comb.xor %31, %data, %32 : i8
    hw.output %33 : i8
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

