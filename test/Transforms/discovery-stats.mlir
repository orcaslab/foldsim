// RUN: foldsim-opt %s --foldsim-discovery-stats="report=%t.json" | FileCheck %s --check-prefix=IR
// RUN: FileCheck %s --input-file %t.json

// What foldsim-discovery-stats reports per module, the IR left as it is.
//  - Leaf: a register between its input and one output (not Mealy), and a
//    combinational output (Mealy); its debug input (hw-dedup's dedup_const*)
//    is not counted as an input and no output follows it.
//  - Mem: a memory read at latency 0 follows its address (Mealy); the
//    memory is state.
//  - Mid: Leaf's Mealy output passes through it (Mealy through an instance
//    summary); Leaf's registered output does not; no state of its own.
//  - Bus: an inout port. Ext: external, every output may follow every input.

// IR: hw.module private @Leaf
// IR: hw.module @Top

// CHECK:      "Bus": {
// CHECK:        "inout": true,
// CHECK:      "Ext": {
// CHECK:        "extern": true,
// CHECK:        "mealy": 1,
// CHECK:      "Leaf": {
// CHECK-NEXT:   "consts": 1,
// CHECK-NEXT:   "dpi": 0,
// CHECK-NEXT:   "inout": false,
// CHECK-NEXT:   "ins": 3,
// CHECK-NEXT:   "insts": [],
// CHECK-NEXT:   "loc": "{{.*}}discovery-stats.mlir:{{[0-9]+}}:{{[0-9]+}}",
// CHECK-NEXT:   "mealy": 1,
// CHECK-NEXT:   "ops": 3,
// CHECK-NEXT:   "outs": 2,
// CHECK-NEXT:   "public": false,
// CHECK-NEXT:   "state": true
// CHECK:      "Mem": {
// CHECK:        "mealy": 1,
// CHECK:        "state": true
// CHECK:      "Mid": {
// CHECK:        "insts": [
// CHECK-NEXT:     [
// CHECK-NEXT:       "leaf",
// CHECK-NEXT:       "Leaf"
// CHECK:        "mealy": 1,
// CHECK:        "ops": 2,
// CHECK:        "outs": 2,
// CHECK:        "state": false
hw.module private @Leaf(in %clk : !seq.clock, in %a : i8, in %b : i8, in %dedup_const : i32, out q : i8, out c : i8) {
  %r = seq.firreg %a clock %clk : i8
  %one = hw.constant 1 : i8
  %s = comb.add %b, %one : i8
  hw.output %r, %s : i8, i8
}

hw.module private @Mem(in %clk : !seq.clock, in %addr : i4, in %wdata : i8, in %we : i1, out rdata : i8) {
  %m = seq.firmem 0, 1, undefined, undefined : <16 x 8>
  seq.firmem.write_port %m[%addr] = %wdata, clock %clk enable %we : <16 x 8>
  %d = seq.firmem.read_port %m[%addr], clock %clk : <16 x 8>
  hw.output %d : i8
}

hw.module private @Mid(in %clk : !seq.clock, in %a : i8, in %b : i8, out q : i8, out c : i8) {
  %k = hw.constant 7 : i32
  %q, %c = hw.instance "leaf" @Leaf(clk: %clk: !seq.clock, a: %a: i8, b: %b: i8, dedup_const: %k: i32) -> (q: i8, c: i8)
  hw.output %q, %c : i8, i8
}

hw.module private @Bus(in %bus : !hw.inout<i8>, out v : i8) {
  %v = sv.read_inout %bus : !hw.inout<i8>
  hw.output %v : i8
}

hw.module.extern private @Ext(in %x : i8, out y : i8)

hw.module @Top(in %clk : !seq.clock, in %a : i8, in %b : i8, in %addr : i4, in %we : i1, in %bus : !hw.inout<i8>,
               out q : i8, out c : i8, out d : i8, out v : i8, out y : i8) {
  %q, %c = hw.instance "mid" @Mid(clk: %clk: !seq.clock, a: %a: i8, b: %b: i8) -> (q: i8, c: i8)
  %d = hw.instance "mem" @Mem(clk: %clk: !seq.clock, addr: %addr: i4, wdata: %a: i8, we: %we: i1) -> (rdata: i8)
  %v = hw.instance "bus" @Bus(bus: %bus: !hw.inout<i8>) -> (v: i8)
  %y = hw.instance "ext" @Ext(x: %b: i8) -> (y: i8)
  hw.output %q, %c, %d, %v, %y : i8, i8, i8, i8, i8
}
