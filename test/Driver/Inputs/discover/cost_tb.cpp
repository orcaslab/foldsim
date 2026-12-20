// discover-cost.test's harness: the same code drives Verilator's model and
// fsim's (classes found by cost); every output is printed after every rising
// and falling evaluation, and out_ready follows out_valid in the same cycle.
#include <cstdint>
#include <cstdio>
#ifdef FSIM
#include "CostTop_model.h"
typedef CostTopModel Device;
#else
#include "VCostTop.h"
typedef VCostTop Device;
#endif

static void show(Device* d, int c, const char* when) {
  printf("%d %s in_ready %u out %u %08x reg %08x pass %08x\n", c, when, unsigned(d->in_ready),
         unsigned(d->out_valid), unsigned(d->out_data), unsigned(d->reg_out), unsigned(d->pass_out));
}

int main() {
  Device* d = new Device;
  d->reset = 1;
  for (int c = 0; c < 3; ++c) {
    d->clk = 0; d->eval();
    d->clk = 1; d->eval();
  }
  d->reset = 0;
  uint32_t x = 11;
  for (int c = 0; c < 300; ++c) {
    d->clk = 0;
    d->eval();
    show(d, c, "fall");
    d->out_ready = !d->out_valid || (x & 1);
    d->eval();
    show(d, c, "ready");
    d->clk = 1;
    d->eval();
    show(d, c, "rise");
    x = x * 1103515245u + 12345u;
    d->in_valid = (x >> 28) & 1;
    d->in_data = x;
  }
  d->final();
  delete d;
  return 0;
}
