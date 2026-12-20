// fsim-dpi.test's harness: the same code drives Verilator's model and fsim's.
#include <cstdint>
#include <cstdio>
#ifdef FSIM
#include "Top_model.h"
typedef TopModel Device;
#else
#include "VTop.h"
typedef VTop Device;
#endif

int main() {
  Device* d = new Device;
  d->reset = 1;
  for (int c = 0; c < 2; ++c) {
    d->clk = 0; d->eval();
    d->clk = 1; d->eval();
  }
  d->reset = 0;
  uint32_t x = 1;
  for (int c = 0; c < 50; ++c) {
    d->clk = 0; d->eval();
    d->x = x;
    d->clk = 1; d->eval();
    printf("%d y0 %08x y1 %08x z %08x\n", c, unsigned(d->y0), unsigned(d->y1), unsigned(d->z));
    x = x * 1103515245u + 12345u;
  }
  d->final();
  delete d;
  return 0;
}
