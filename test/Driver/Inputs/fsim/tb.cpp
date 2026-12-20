// fsim.test's harness: the same code drives Verilator's model and fsim's.
// Inputs change after the rising edge, between the falling and the rising
// evaluation, and from the outputs (req from ack); every output is printed
// after every evaluation.
#include <cstdint>
#include <cstdio>
#ifdef FSIM
#include "Top_model.h"
typedef TopModel Device;
#else
#include "VTop.h"
typedef VTop Device;
#endif

static void show(Device* d, int c, const char* when) {
  printf("%d %s q", c, when);
  for (int i = 0; i < 4; ++i) printf(" %u", unsigned(d->q[i]));
  printf(" m");
  for (int i = 0; i < 4; ++i) printf(" %u", unsigned(d->m[i]));
  printf(" s");
  for (int i = 0; i < 3; ++i) printf(" %u", unsigned(d->sel_o[i]));
  printf(" w %08x%08x%08x cnt %u mix %08x ack %u chain %u\n", unsigned(d->wide_out[2]), unsigned(d->wide_out[1]),
         unsigned(d->wide_out[0]), unsigned(d->cnt), unsigned(d->mix), unsigned(d->ack), unsigned(d->chain));
}

int main() {
  Device* d = new Device;
  d->reset = 1;
  for (int c = 0; c < 3; ++c) {
    d->clk = 0; d->eval();
    d->clk = 1; d->eval();
  }
  d->reset = 0;
  uint32_t x = 1;
  for (int c = 0; c < 200; ++c) {
    d->clk = 0;
    d->eval();
    show(d, c, "fall");
    // from the outputs, in the same cycle: Verilator samples these at the edge
    d->req = !d->ack;
    for (int i = 0; i < 4; ++i) d->a[i] = uint8_t(x >> (i * 3)) ^ d->m[i];
    if (c % 7 == 3) d->eval();  // an evaluation without a clock change
    show(d, c, "mid");
    d->clk = 1;
    d->eval();
    show(d, c, "rise");
    // after the rising edge
    x = x * 1103515245u + 12345u;
    for (int i = 0; i < 4; ++i) d->vld[i] = (x >> (20 + i)) & 1;
    for (int i = 0; i < 3; ++i) d->sel[i] = (x >> (8 + 3 * i)) & 7;
    d->wide_in[0] = x; d->wide_in[1] = ~x; d->wide_in[2] = (x >> 7) & 0x3f;
  }
  d->final();
  delete d;
  return 0;
}
