// RUN: foldsim-opt %s --foldsim-firrtl-to-hw --verify-diagnostics -o /dev/null

// A verification op whose result the design's logic reads is refused, not
// dropped from under its reader.
hw.module @Top(in %clock : i1, in %reset : i1, out o : i1) {
  // expected-error @below {{foldsim-firrtl-to-hw: a verification op whose result the design's logic reads}}
  %b = verif.has_been_reset %clock, sync %reset
  hw.output %b : i1
}
