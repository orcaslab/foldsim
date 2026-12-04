module {
  hw.module @Src(in %clk : !seq.clock, in %rst : i1, in %d : i8, out r : !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>) {
    %c0_i2 = hw.constant 0 : i2
    %c0_i0 = hw.constant 0 : i0
    %true = hw.constant true
    %false = hw.constant false
    %0 = comb.xor %rst, %true : i1
    %1 = comb.and %0, %mask : i1
    %2 = hw.array_get %lanes[%c0_i0] : !hw.array<1xi2>, i0
    %3 = comb.extract %d from 0 : (i8) -> i1
    %4 = comb.concat %false, %3 : i1, i1
    %5 = comb.add %2, %4 : i2
    %6 = comb.mux %rst, %c0_i2, %5 : i2
    %7 = hw.array_create %6 : i2
    %mask = seq.firreg %1 clock %clk : i1
    %lanes = seq.firreg %7 clock %clk : !hw.array<1xi2>
    %8 = comb.extract %d from 4 : (i8) -> i4
    %9 = hw.struct_create (%8, %mask, %lanes, %d) : !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>
    hw.output %9 : !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>
  }
  hw.module @Dst(in %clk : !seq.clock, in %rst : i1, in %r : !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>, out q : i8) {
    %c0_i0 = hw.constant 0 : i0
    %c0_i2 = hw.constant 0 : i2
    %c0_i8 = hw.constant 0 : i8
    %mask = hw.struct_extract %r["mask"] : !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>
    %lanes = hw.struct_extract %r["lanes"] : !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>
    %0 = hw.array_get %lanes[%c0_i0] : !hw.array<1xi2>, i0
    %1 = comb.mux %mask, %0, %c0_i2 : i2
    %id = hw.struct_extract %r["id"] : !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>
    %2 = comb.concat %id, %c0_i2, %1 : i4, i2, i2
    %3 = comb.add %acc, %2 : i8
    %4 = comb.mux %rst, %c0_i8, %3 : i8
    %acc = seq.firreg %4 clock %clk : i8
    %pay = hw.struct_extract %r["pay"] : !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>
    %5 = comb.xor %acc, %pay : i8
    hw.output %5 : i8
  }
  hw.module @Top(in %clk : !seq.clock, in %x : i16, out y : i16) {
    %false = hw.constant false
    %c2_i8 = hw.constant 2 : i8
    %c1_i8 = hw.constant 1 : i8
    %0 = comb.extract %x from 15 : (i16) -> i1
    %g_0.s.r = hw.instance "g_0.s" @Src(clk: %clk: !seq.clock, rst: %0: i1, d: %3: i8) -> (r: !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>) {sv.namehint = "g_0.r"}
    %g_0.t.q = hw.instance "g_0.t" @Dst(clk: %clk: !seq.clock, rst: %0: i1, r: %g_0.s.r: !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>) -> (q: i8)
    %1 = comb.xor %g_0.t.q, %c1_i8 : i8
    %g_1.s.r = hw.instance "g_1.s" @Src(clk: %clk: !seq.clock, rst: %0: i1, d: %1: i8) -> (r: !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>) {sv.namehint = "g_1.r"}
    %g_1.t.q = hw.instance "g_1.t" @Dst(clk: %clk: !seq.clock, rst: %0: i1, r: %g_1.s.r: !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>) -> (q: i8)
    %2 = comb.xor %g_1.t.q, %c2_i8 : i8
    %g_2.s.r = hw.instance "g_2.s" @Src(clk: %clk: !seq.clock, rst: %0: i1, d: %2: i8) -> (r: !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>) {sv.namehint = "g_2.r"}
    %g_2.t.q = hw.instance "g_2.t" @Dst(clk: %clk: !seq.clock, rst: %0: i1, r: %g_2.s.r: !hw.struct<id: i4, mask: i1, lanes: !hw.array<1xi2>, pay: i8>) -> (q: i8)
    %3 = comb.extract %x from 0 : (i16) -> i8
    %4 = comb.extract %x from 8 : (i16) -> i7
    %5 = comb.concat %false, %4 : i1, i7
    %6 = comb.xor %g_1.t.q, %5 : i8
    %7 = comb.concat %6, %g_2.t.q : i8, i8
    hw.output %7 : i16
  }
}

