// fsim-dpi-lanes.test's harness: the same code drives Verilator's model and fsim's.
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
  uint64_t s = 1;
  for (int c = 0; c < 40; ++c) {
    d->clk = 0; d->eval();
    d->s = s;
    d->clk = 1; d->eval();
    printf("%d p %016llx %016llx q %016llx %016llx\n", c, (unsigned long long)d->p0, (unsigned long long)d->p1,
           (unsigned long long)d->q0, (unsigned long long)d->q1);
    s = s * 6364136223846793005ull + 1442695040888963407ull;
  }
  d->final();
  delete d;
  return 0;
}
