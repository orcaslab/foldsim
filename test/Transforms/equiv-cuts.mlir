// REQUIRES: foldscout
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-equiv{step=check bits=4})' -o /dev/null 2>&1 | FileCheck %s --allow-empty --check-prefix=SAME
// SAME-NOT: differ

// Two modules that write one write enable two ways, over more input bits
// than are enumerated: "the gate, and any byte of the mask" against "any
// byte of the mask with the gate", the mask an OR with a replicated bit
// against a mux with all ones, the gate an AND nested against one flat,
// behind two wires of one name (a design's max_fanout hint, one in each
// module). (The shapes of the pairs that foldsim-equiv did not show the same
// in a large model -- there each value was held only against the one value
// standing for its kind, and a standing value between the two was a free
// variable: the pairs are now also held against each other down the two
// outputs, and the cut is moved below a value that only one reads or that
// reads another cut value. This small module is shown the same either way;
// it keeps the shapes.)
module {
  hw.module @foldsim_equiv(in %a : i24, in %b : i24, in %c : i1, in %d : i1, in %m : i16, in %s : i1,
                           out "a:we" : i1, out "b:we" : i1) {
    %true = hw.constant true
    %c0_i16 = hw.constant 0 : i16
    %c-1_i16 = hw.constant -1 : i16
    %hit = comb.icmp eq %a, %b : i24
    %cd = comb.and %c, %d : i1
    %p = hw.wire %cd  name "stall" {sv.attributes = [#sv.attribute<"max_fanout" = "64">]} : i1
    %p_1 = hw.wire %cd  name "stall" {sv.attributes = [#sv.attribute<"max_fanout" = "64">]} : i1
    %n1 = comb.xor %p, %true : i1
    %n2 = comb.xor %p_1, %true : i1
    // a: mask = replicate(s) | m; we = (hit & !stall) & (mask != 0)
    %rs = comb.replicate %s : (i1) -> i16
    %ma = comb.or %rs, %m : i16
    %t = comb.and %hit, %n1 : i1
    %nz = comb.icmp ne %ma, %c0_i16 : i16
    %wa = comb.and %t, %nz : i1
    // b: mask = s ? -1 : m; we = OR over the mask's bytes of (byte & hit & !stall)
    %mb = comb.mux %s, %c-1_i16, %m : i16
    %b0 = comb.extract %mb from 0 : (i16) -> i4
    %b1 = comb.extract %mb from 4 : (i16) -> i4
    %b2 = comb.extract %mb from 8 : (i16) -> i4
    %b3 = comb.extract %mb from 12 : (i16) -> i4
    %c0_i4 = hw.constant 0 : i4
    %z0 = comb.icmp ne %b0, %c0_i4 : i4
    %z1 = comb.icmp ne %b1, %c0_i4 : i4
    %z2 = comb.icmp ne %b2, %c0_i4 : i4
    %z3 = comb.icmp ne %b3, %c0_i4 : i4
    %g0 = comb.and %z0, %hit, %n2 : i1
    %g1 = comb.and %z1, %hit, %n2 : i1
    %g2 = comb.and %z2, %hit, %n2 : i1
    %g3 = comb.and %z3, %hit, %n2 : i1
    %wb = comb.or %g0, %g1, %g2, %g3 : i1
    hw.output %wa, %wb : i1, i1
  }
}
