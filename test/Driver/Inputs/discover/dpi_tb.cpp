// discover-dpi.test's harness: the same code drives Verilator's model and
// fsim's (Dot a class of its own); every output is printed after every
// rising and falling evaluation.
#include <cstdint>
#include <cstdio>
#ifdef FSIM
#include "DpiTop_model.h"
typedef DpiTopModel Device;
#else
#include "VDpiTop.h"
typedef VDpiTop Device;
#endif

static void show(Device* d, int c, const char* when) {
  printf("%d %s dot %08x mix %08x m %02x\n", c, when, unsigned(d->dot), unsigned(d->mix), unsigned(d->m));
}

int main() {
  Device* d = new Device;
  d->reset = 1;
  for (int c = 0; c < 2; ++c) {
    d->clk = 0; d->eval();
    d->clk = 1; d->eval();
  }
  d->reset = 0;
  uint32_t x = 7;
  for (int c = 0; c < 100; ++c) {
    d->clk = 0;
    d->x = x;
    d->eval();
    show(d, c, "fall");
    d->clk = 1;
    d->eval();
    show(d, c, "rise");
    x = x * 1103515245u + 12345u;
  }
  d->final();
  delete d;
  return 0;
}
