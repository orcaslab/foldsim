// sim-checks-initial.test: initial procedures' parameter checks, decided at
// the import. Each `bad_*` check fails, each `ok_*` holds.
module Leaf #(parameter int N = 4, parameter string NAME = "leaf",
              parameter int W = 64) ();
  initial if (!(N != 0 && (N & (N - 1)) == 0)) $error("ok_pow2 %0d", N);
  initial if (!((W % N) == 0 && W / N == 16)) $error("ok_div %0d", W / N);
  initial if (!($clog2(W) == $clog2(N) + 4 && 2 ** 3 == 8)) $error("ok_clog2");
  initial if (!(NAME == "leaf")) $error("ok_name");
  initial if (!((N > 2 ? W / N : 0) == 16)) $error("ok_cond");
  initial if (!(NAME != "leaf")) $error("bad_name %0d", N);
  initial if (!(W / N == 17)) $error("bad_div %0d", W / N);
  initial assert (N == 5);
  initial $display("leaf %0d", N);
  // a branch on the design's value: not decided at the import
  logic [3:0] x;
  initial if (x == 0) $display("not decided");
endmodule

module Top ();
  Leaf a ();
  Leaf #(.N(8), .W(128)) b ();
  Leaf c ();
endmodule
