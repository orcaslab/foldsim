// The model of fold-box-read-early: a black box of four cycles whose clock
// enable is tied high, read outside before the last stage of the registers
// written on every edge beside it, so it folds in a pipeline of its own.
// `en` and `v` are unused (tb_fold.sv drives them).
hw.module.extern @XBox(in %clk : !seq.clock, in %ce : i1, in %d : i8, in %d_valid : i1, out q : i8, out q_valid : i1) attributes {sv.attributes = [#sv.attribute<"black_box">, #sv.attribute<"fixed_latency" = "4">, #sv.attribute<"clock" = "\22clk\22">, #sv.attribute<"clock_enable" = "\22ce\22">, #sv.attribute<"data_in" = "\22d\22">, #sv.attribute<"data_out" = "\22q\22">, #sv.attribute<"tie" = "\22d_valid=1\22">, #sv.attribute<"pure_pipeline">]}
hw.module private @Model(in %clk : !seq.clock, in %reset : i1, in %a : i8, in %en : i1, in %v : i1, out y : i32) {
  %true = hw.constant true
  %c0 = hw.constant 0 : i8
  %r0 = seq.firreg %a clock %clk : i8
  %q1, %qv1 = hw.instance "box1" @XBox(clk: %clk: !seq.clock, ce: %true: i1, d: %r0: i8, d_valid: %true: i1) -> (q: i8, q_valid: i1)
  %d1 = seq.firreg %r0 clock %clk : i8
  %d2 = seq.firreg %d1 clock %clk : i8
  %d3 = seq.firreg %d2 clock %clk : i8
  %d4 = seq.firreg %d3 clock %clk : i8
  %d5 = seq.firreg %d4 clock %clk : i8
  %d6 = seq.firreg %d5 clock %clk : i8
  %d7 = seq.firreg %d6 clock %clk : i8
  %d8 = seq.firreg %d7 clock %clk : i8
  %y = comb.concat %q1, %c0, %d8, %c0 : i8, i8, i8, i8
  hw.output %y : i32
}
