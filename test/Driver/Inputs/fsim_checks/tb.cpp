// fsim-checks.test's harness: the same code drives Verilator's model and
// fsim's. argv: the cycle of the $error (stop_at), the cycle of the bare
// assert (bare_at), cycles to run. sc_time_stamp() is the time (Verilator's
// convention; fsim's runtime reads it too): two units per cycle.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#ifdef FSIM
#include "Top_model.h"
typedef TopModel Device;
#else
#include "VTop.h"
#include "verilated.h"
typedef VTop Device;
#endif

static uint64_t t = 0;
double sc_time_stamp() { return double(t); }

int main(int argc, char** argv) {
  int stop_at = argc > 1 ? atoi(argv[1]) : 255;
  int bare_at = argc > 2 ? atoi(argv[2]) : 255;
  int cycles = argc > 3 ? atoi(argv[3]) : 40;
#ifndef FSIM
  Verilated::commandArgs(argc, argv);
#endif
  Device* d = new Device;
  d->stop_at = stop_at;
  d->bare_at = bare_at;
  d->reset = 1;
  for (int c = 0; c < 2; ++c) {
    d->clk = 0; d->eval(); ++t;
    d->clk = 1; d->eval(); ++t;
  }
  d->reset = 0;
  for (int c = 0; c < cycles; ++c) {
    d->clk = 0; d->eval(); ++t;
    d->clk = 1; d->eval(); ++t;
    printf("cycle %d q0=%02x q1=%02x\n", c, unsigned(d->q0), unsigned(d->q1));
  }
  d->final();
  delete d;
  printf("done\n");
  return 0;
}
