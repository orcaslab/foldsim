// The model of fold-box-always: two black boxes of four cycles whose clock
// enable is tied high, between registers written on every edge, so the
// pipeline has no enable. `en` and `v` are unused (tb_fold.sv drives them).
hw.module.extern @XBox(in %clk : !seq.clock, in %ce : i1, in %d : i8, in %d_valid : i1, out q : i8, out q_valid : i1) attributes {sv.attributes = [#sv.attribute<"black_box">, #sv.attribute<"fixed_latency" = "4">, #sv.attribute<"clock" = "\22clk\22">, #sv.attribute<"clock_enable" = "\22ce\22">, #sv.attribute<"data_in" = "\22d\22">, #sv.attribute<"data_out" = "\22q\22">, #sv.attribute<"tie" = "\22d_valid=1\22">, #sv.attribute<"pure_pipeline">]}
hw.module private @Model(in %clk : !seq.clock, in %reset : i1, in %a : i8, in %en : i1, in %v : i1, out y : i32) {
  %true = hw.constant true
  %c0 = hw.constant 0 : i8
  %c90 = hw.constant 90 : i8
  %r0 = seq.firreg %a clock %clk : i8
  %q1, %qv1 = hw.instance "box1" @XBox(clk: %clk: !seq.clock, ce: %true: i1, d: %r0: i8, d_valid: %true: i1) -> (q: i8, q_valid: i1)
  %d1 = seq.firreg %r0 clock %clk : i8
  %d2 = seq.firreg %d1 clock %clk : i8
  %d3 = seq.firreg %d2 clock %clk : i8
  %d4 = seq.firreg %d3 clock %clk : i8
  %x = comb.xor %q1, %d4 : i8
  %x2 = comb.xor %x, %c90 : i8
  %q2, %qv2 = hw.instance "box2" @XBox(clk: %clk: !seq.clock, ce: %true: i1, d: %x2: i8, d_valid: %true: i1) -> (q: i8, q_valid: i1)
  %r9 = seq.firreg %q2 clock %clk : i8
  %y = comb.concat %r9, %c0, %r9, %c0 : i8, i8, i8, i8
  hw.output %y : i32
}
