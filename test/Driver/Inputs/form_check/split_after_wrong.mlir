module {
  hw.module @Src(in %clk : !seq.clock, in %rst : i1, in %d : i8, out r_id : i4, out r_mask : i1, out r_lanes : i2, out r_pay : i8) {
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
    %9 = hw.bitcast %lanes : (!hw.array<1xi2>) -> i2
    hw.output %8, %mask, %9, %d : i4, i1, i2, i8
  }
  hw.module @Dst(in %clk : !seq.clock, in %rst : i1, in %r_id : i4, in %r_mask : i1, in %r_lanes : i2, in %r_pay : i8, out q : i8) {
    %c0_i8 = hw.constant 0 : i8
    %c0_i2 = hw.constant 0 : i2
    %c0_i0 = hw.constant 0 : i0
    %0 = hw.bitcast %r_lanes : (i2) -> !hw.array<1xi2>
    %1 = hw.array_get %0[%c0_i0] : !hw.array<1xi2>, i0
    %2 = comb.mux %r_mask, %1, %c0_i2 : i2
    %3 = comb.concat %r_id, %c0_i2, %2 : i4, i2, i2
    %4 = comb.add %acc, %3 : i8
    %5 = comb.mux %rst, %c0_i8, %4 : i8
    %acc = seq.firreg %5 clock %clk : i8
    %6 = comb.xor %acc, %r_pay : i8
    hw.output %6 : i8
  }
  hw.module @Top(in %clk : !seq.clock, in %x : i16, out y : i16) {
    %c-1_i4 = hw.constant -1 : i4
    %false = hw.constant false
    %c2_i8 = hw.constant 2 : i8
    %c1_i8 = hw.constant 1 : i8
    %0 = comb.extract %x from 15 : (i16) -> i1
    %g_0.s.r_id, %g_0.s.r_mask, %g_0.s.r_lanes, %g_0.s.r_pay = hw.instance "g_0.s" @Src(clk: %clk: !seq.clock, rst: %0: i1, d: %6: i8) -> (r_id: i4, r_mask: i1, r_lanes: i2, r_pay: i8)
    %1 = comb.xor %g_0.s.r_id, %c-1_i4 : i4
    %g_0.t.q = hw.instance "g_0.t" @Dst(clk: %clk: !seq.clock, rst: %0: i1, r_id: %1: i4, r_mask: %g_0.s.r_mask: i1, r_lanes: %g_0.s.r_lanes: i2, r_pay: %g_0.s.r_pay: i8) -> (q: i8)
    %2 = comb.xor %g_0.t.q, %c1_i8 : i8
    %g_1.s.r_id, %g_1.s.r_mask, %g_1.s.r_lanes, %g_1.s.r_pay = hw.instance "g_1.s" @Src(clk: %clk: !seq.clock, rst: %0: i1, d: %2: i8) -> (r_id: i4, r_mask: i1, r_lanes: i2, r_pay: i8)
    %3 = comb.xor %g_1.s.r_id, %c-1_i4 : i4
    %g_1.t.q = hw.instance "g_1.t" @Dst(clk: %clk: !seq.clock, rst: %0: i1, r_id: %3: i4, r_mask: %g_1.s.r_mask: i1, r_lanes: %g_1.s.r_lanes: i2, r_pay: %g_1.s.r_pay: i8) -> (q: i8)
    %4 = comb.xor %g_1.t.q, %c2_i8 : i8
    %g_2.s.r_id, %g_2.s.r_mask, %g_2.s.r_lanes, %g_2.s.r_pay = hw.instance "g_2.s" @Src(clk: %clk: !seq.clock, rst: %0: i1, d: %4: i8) -> (r_id: i4, r_mask: i1, r_lanes: i2, r_pay: i8)
    %5 = comb.xor %g_2.s.r_id, %c-1_i4 : i4
    %g_2.t.q = hw.instance "g_2.t" @Dst(clk: %clk: !seq.clock, rst: %0: i1, r_id: %5: i4, r_mask: %g_2.s.r_mask: i1, r_lanes: %g_2.s.r_lanes: i2, r_pay: %g_2.s.r_pay: i8) -> (q: i8)
    %6 = comb.extract %x from 0 : (i16) -> i8
    %7 = comb.extract %x from 8 : (i16) -> i7
    %8 = comb.concat %false, %7 : i1, i7
    %9 = comb.xor %g_1.t.q, %8 : i8
    %10 = comb.concat %9, %g_2.t.q : i8, i8
    hw.output %10 : i16
  }
}

