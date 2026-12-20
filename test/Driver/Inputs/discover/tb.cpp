// fsim-discover.test's harness: the same code drives Verilator's model and
// fsim's; every output is printed after every rising and falling evaluation,
// and the pipes' ready inputs follow their outputs in the same cycle.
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
  printf("%d %s banks %08x writes %08x units %012llx in_ready %u out %u %04x big %08x offs %04x\n", c, when,
         unsigned(d->banks), unsigned(d->writes), (unsigned long long)d->units, unsigned(d->in_ready),
         unsigned(d->out_valid), unsigned(d->out_data), unsigned(d->big), unsigned(d->offs));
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
    d->eval();
    show(d, c, "fall");
    d->out_ready = (d->out_valid != 3) || (x & 1);
    d->clk = 1;
    d->eval();
    show(d, c, "rise");
    x = x * 1103515245u + 12345u;
    d->we = (x >> 16) & 1;
    d->addr = (x >> 4) & 15;
    d->wdata = x >> 20;
    d->x = x >> 8;
    d->in_valid = (x >> 28) & 1;
  }
  d->final();
  delete d;
  return 0;
}
