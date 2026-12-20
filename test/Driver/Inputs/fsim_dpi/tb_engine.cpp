// Drives the CPU simulator of top.sv (foldsim_cpu.py's engine) as tb.cpp drives
// Verilator's model: two cycles of reset, then x set before each rising edge
// and the outputs read after it.
#include <cstdint>
#include <cstdio>
#include <cstring>
#include "fscpu_engine.h"

static const fscpu_port_t& port(const char* name) {
  for (uint32_t i = 0; i < fscpu_num_top_ports; ++i)
    if (!strcmp(fscpu_top_ports[i].name, name)) return fscpu_top_ports[i];
  fprintf(stderr, "no port %s\n", name);
  throw 1;
}

static uint32_t get(const uint8_t* st, const fscpu_port_t& p) {
  uint32_t v;
  memcpy(&v, st + p.offset, 4);
  return v;
}

int main() {
  fscpu_engine e;
  uint8_t* st = e.top();
  const auto &reset = port("reset"), &x = port("x"), &y0 = port("y0"), &y1 = port("y1"), &z = port("z");
  st[reset.offset] = 1;
  for (int c = 0; c < 2; ++c) {
    e.settle();
    e.edge();
  }
  st[reset.offset] = 0;
  uint32_t xv = 1;
  for (int c = 0; c < 50; ++c) {
    memcpy(st + x.offset, &xv, 4);
    e.settle();
    e.edge();
    e.settle();
    printf("%d y0 %08x y1 %08x z %08x\n", c, get(st, y0), get(st, y1), get(st, z));
    xv = xv * 1103515245u + 12345u;
  }
  return 0;
}
