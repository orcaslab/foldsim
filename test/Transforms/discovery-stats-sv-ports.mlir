// RUN: foldsim-opt %s --foldsim-discovery-stats="report=%t.json" | FileCheck %s --check-prefix=IR
// RUN: FileCheck %s --input-file %t.json

// The ports as written (foldsim.sv_ports, foldsim-moore-to-hw{sv-ports}):
// the ports the lowering made of one count as that one.
//  - s_x, s_y: a struct input split into its fields, one input `s`.
//  - p_0, p_1: an output driven by parts, one output `p`.
//  - o_in: the read-back of output `o` (an output the module reads), not an
//    input; `p` follows only it and `o` is registered, so `p` is not Mealy.
//  - m follows `s` in the same cycle: Mealy.
// The attribute is removed.

// IR-NOT: foldsim.sv_ports
// IR: hw.module private @Split

// CHECK:      "Split": {
// CHECK:        "ins": 2,
// CHECK:        "mealy": 1,
// CHECK:        "outs": 3,
module attributes {foldsim.sv_ports = {Split = ["clk", "s", "o", "p", "m"]}} {
  hw.module private @Split(in %clk : !seq.clock, in %s_x : i8, in %s_y : i8, in %o_in : i8,
                           out o : i8, out p_0 : i8, out p_1 : i8, out m : i8) {
    %sum = comb.add %s_x, %s_y : i8
    %r = seq.firreg %sum clock %clk : i8
    %one = hw.constant 1 : i8
    %p0 = comb.add %o_in, %one : i8
    hw.output %r, %p0, %o_in, %s_x : i8, i8, i8, i8
  }

  hw.module @Top(in %clk : !seq.clock, in %x : i8, in %y : i8, out p : i8, out m : i8) {
    %o, %p0, %p1, %m = hw.instance "split" @Split(clk: %clk: !seq.clock, s_x: %x: i8, s_y: %y: i8, o_in: %o: i8)
        -> (o: i8, p_0: i8, p_1: i8, m: i8)
    hw.output %p0, %m : i8, i8
  }
}
