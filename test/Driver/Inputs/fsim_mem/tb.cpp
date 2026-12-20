// fsim-memory.test's harness: the same code drives Verilator's model and the
// model fsim builds; after the run it reads the memory back (fsim: by its
// path, Model::memory; Verilator: public by mem_public.vlt).
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#ifdef FSIM
#include "Top_model.h"
typedef TopModel Device;
#else
#include "VTop.h"
#include "VTop___024root.h"
typedef VTop Device;
#endif

static uint8_t* element(Device* d, int i) {
#ifdef FSIM
  // (The memory's path: its name and "_ext", as firtool names its module.)
  fsim::Memory m = d->memory("mem_ext");
  if (!m || m.depth != 16 || m.bits != 8) {
    fprintf(stderr, "no memory mem_ext\n");
    exit(1);
  }
  return m.at(i);
#else
  return &d->rootp->Top__DOT__mem[i];
#endif
}

int main() {
  Device* d = new Device;
  d->reset = 1;
  for (int c = 0; c < 2; ++c) {
    d->clk = 0; d->eval();
    d->clk = 1; d->eval();
  }
  d->reset = 0;
  for (int c = 0; c < 12; ++c) {
    d->clk = 0; d->eval();
    d->clk = 1; d->eval();
  }
  printf("success %d\nmemory:", int(d->success));
  for (int i = 0; i < 12; ++i) printf(" %02x", unsigned(*element(d, i)));
  printf("\n");
  d->final();
  delete d;
  return 0;
}
