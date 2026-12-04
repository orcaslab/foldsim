// REQUIRES: foldscout
// FoldScout's check of a rewrite that runs after its per-value checks
// (PortsLike.cpp). foldsim-read-keys: a model's input listed on a port with
// a table (the model's own entries and the option's) is read from the table
// by the port's value, and the port is an input of the model and of every
// module that holds it, up to the top: two designs so written that compute
// the same are the same design at every key. An input with no table, and
// the constant the netlist ties a listed input to, stay as they are.
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-read-keys{inputs=Leaf:b=param_P@4=2/1=0/2=1})' | FileCheck %s
// CHECK-LABEL: hw.module private @Leaf(in %a : i4, in %k : i4, in %b : i2, in %free : i1, in %param_P : i3, out o : i4)
// CHECK-DAG: [[IS1:%.+]] = comb.icmp eq %param_P, %c1_i3
// CHECK-DAG: [[IS2:%.+]] = comb.icmp eq %param_P, %c2_i3
// CHECK-DAG: comb.mux [[IS2]], %c3_i4, {{.*}} : i4
// CHECK-DAG: comb.mux {{%.+}}, %c1_i2, {{.*}} : i2
// CHECK-NOT: comb.add %a, %k
// CHECK-LABEL: hw.module private @Mid(in %x : i4, in %param_P : i3, out y : i4)
// CHECK: hw.instance "u" @Leaf(a: %x: i4, k: %c7_i4: i4, b: %c-2_i2: i2, free: %true: i1, param_P: %param_P: i3)
// CHECK-LABEL: hw.module @Top(in %x : i4, in %param_P : i3, out y : i4)
// CHECK: hw.instance "m0" @Mid(x: %x: i4, param_P: %param_P: i3)
// CHECK: hw.instance "m1" @Mid(x: %m0.y: i4, param_P: %param_P: i3)
// Two tables of one port that list other keys: not written.
// RUN: not foldsim-opt %s --pass-pipeline='builtin.module(foldsim-read-keys{inputs=Leaf:b=param_P@4=2/1=0})' 2>&1 | FileCheck %s --check-prefix=KEYS
// KEYS: foldsim-read-keys: 'Leaf': a table of param_P lists other keys than another
// foldsim-keyed-starts: the fold's first step alone; nothing here starts at a value that follows a key.
// RUN: foldsim-opt %s --pass-pipeline='builtin.module(foldsim-keyed-starts)' -o /dev/null 2>&1 | FileCheck %s --check-prefix=NONE
// NONE: foldsim-keyed-starts: 0 outputs rewritten
hw.module private @Leaf(in %a : i4, in %k : i4, in %b : i2, in %free : i1, out o : i4) attributes {foldsim.runtime_inputs = ["k=param_P@4=7/1=1/2=3", "free"]} {
  %0 = comb.add %a, %k : i4
  %c0_i2 = hw.constant 0 : i2
  %1 = comb.concat %c0_i2, %b : i2, i2
  %2 = comb.xor %0, %1 : i4
  %c0_i4 = hw.constant 0 : i4
  %3 = comb.mux %free, %2, %c0_i4 : i4
  hw.output %3 : i4
}
hw.module private @Mid(in %x : i4, out y : i4) {
  %c7_i4 = hw.constant 7 : i4
  %c-2_i2 = hw.constant -2 : i2
  %true = hw.constant true
  %u.o = hw.instance "u" @Leaf(a: %x: i4, k: %c7_i4: i4, b: %c-2_i2: i2, free: %true: i1) -> (o: i4)
  hw.output %u.o : i4
}
hw.module @Top(in %x : i4, out y : i4) {
  %m0.y = hw.instance "m0" @Mid(x: %x: i4) -> (y: i4)
  %m1.y = hw.instance "m1" @Mid(x: %m0.y: i4) -> (y: i4)
  hw.output %m1.y : i4
}
