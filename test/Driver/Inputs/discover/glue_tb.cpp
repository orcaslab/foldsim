// discover-glue.test's harness: the same code drives Verilator's model and
// fsim's (classes found by discovery); every output is printed after every
// falling and rising evaluation, and in_valid follows in_ready in the same
// cycle (the path through the banks' ready that the top's unit settles).
#include <cstdint>
#include <cstdio>
#ifdef FSIM
#include "GlueTop_model.h"
typedef GlueTopModel Device;
#else
#include "VGlueTop.h"
typedef VGlueTop Device;
#endif

static void show(Device* d, int c, const char* when) {
  printf("%d %s ready %u out %u %08x stat %08x unit %u %08x gen %08x top %08x\n", c, when, unsigned(d->in_ready),
         unsigned(d->out_valid), unsigned(d->out_data), unsigned(d->stat), unsigned(d->unit_done),
         unsigned(d->unit_y), unsigned(d->gen_q), unsigned(d->top_q));
}

int main() {
  Device* d = new Device;
  d->reset = 1;
  for (int c = 0; c < 3; ++c) {
    d->clk = 0; d->eval();
    d->clk = 1; d->eval();
  }
  d->reset = 0;
  uint32_t x = 7;
  for (int c = 0; c < 300; ++c) {
    d->clk = 0;
    d->in_addr = x;
    d->eval();
    show(d, c, "fall");
    d->in_valid = d->in_ready && ((x >> 27) & 1);
    d->eval();
    show(d, c, "valid");
    d->clk = 1;
    d->eval();
    show(d, c, "rise");
    x = x * 1103515245u + 12345u;
  }
  d->final();
  delete d;
  return 0;
}
