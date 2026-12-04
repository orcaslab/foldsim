// The design's form of same-model-forms.mlir's M: an output between the
// inputs, an element read as an element.
hw.module @M(in %clk : !seq.clock, in %a : !hw.array<2xi8>, out y : i8, in %s : i1, out z : i8) {
  %false = hw.constant false
  %true = hw.constant true
  %0 = hw.array_get %a[%false] : !hw.array<2xi8>, i1
  %1 = hw.array_get %a[%true] : !hw.array<2xi8>, i1
  %2 = comb.mux %s, %0, %1 : i8
  %r = seq.firreg %2 clock %clk : i8
  %3 = comb.xor %r, %0 : i8
  hw.output %r, %3 : i8, i8
}
