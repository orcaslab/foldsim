// fsim-dpi-lanes.test: Lanes' unit IR as it was printed before unique value names (its two
// processes number their values alike: %6 and %10 are slices of c in the first, a call and a
// concatenation in the second). comb_deps must refuse it, not read one definition for the other.
module {
  sim.func.dpi private @fsim_dpi_fma(in %a : i64, in %b : i64, in %c : i64, out r : i64) attributes {verilogName = "fsim_dpi_fma"}
  hw.module @fscpu_u1(in %clk : !seq.clock, in %a : i128, in %b : i128, in %c : i128, out p : i128, out q : i128) {
    %true = hw.constant true
    %0:2 = llhd.combinational -> !hw.array<2xi64>, i1 {
      %4 = comb.extract %a from 0 : (i128) -> i64
      %5 = comb.extract %b from 0 : (i128) -> i64
      %6 = comb.extract %c from 0 : (i128) -> i64
      %7 = sim.func.dpi.call @fsim_dpi_fma(%4, %5, %6) : (i64, i64, i64) -> i64
      %8 = comb.extract %a from 64 : (i128) -> i64
      %9 = comb.extract %b from 64 : (i128) -> i64
      %10 = comb.extract %c from 64 : (i128) -> i64
      %11 = sim.func.dpi.call @fsim_dpi_fma(%8, %9, %10) : (i64, i64, i64) -> i64
      %12 = comb.concat %11, %7 : i64, i64
      %13 = hw.bitcast %12 : (i128) -> !hw.array<2xi64>
      llhd.yield %13, %true : !hw.array<2xi64>, i1
    }
    %1 = hw.bitcast %0#0 : (!hw.array<2xi64>) -> i128
    %2:2 = llhd.combinational -> !hw.array<2xi64>, i1 {
      %4 = comb.extract %b from 0 : (i128) -> i64
      %5 = comb.extract %a from 0 : (i128) -> i64
      %6 = sim.func.dpi.call @fsim_dpi_fma(%4, %5, %4) : (i64, i64, i64) -> i64
      %7 = comb.extract %b from 64 : (i128) -> i64
      %8 = comb.extract %a from 64 : (i128) -> i64
      %9 = sim.func.dpi.call @fsim_dpi_fma(%7, %8, %7) : (i64, i64, i64) -> i64
      %10 = comb.concat %9, %6 : i64, i64
      %11 = hw.bitcast %10 : (i128) -> !hw.array<2xi64>
      llhd.yield %11, %true : !hw.array<2xi64>, i1
    }
    %3 = hw.bitcast %2#0 : (!hw.array<2xi64>) -> i128
    %p = seq.firreg %1 clock %clk : i128
    %q = seq.firreg %3 clock %clk : i128
    hw.output %p, %q : i128, i128
  }
}

