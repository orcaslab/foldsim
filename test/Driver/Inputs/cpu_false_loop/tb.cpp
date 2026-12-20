// Drives the CPU simulator of top.sv as tb.sv drives the RTL.
#include <cstdio>
#include <cstring>
#include "fscpu_engine.h"

static const fscpu_port_t& port(const char* name) {
  for (uint32_t i = 0; i < fscpu_num_top_ports; ++i)
    if (!strcmp(fscpu_top_ports[i].name, name)) return fscpu_top_ports[i];
  fprintf(stderr, "no port %s\n", name);
  throw 1;
}

int main() {
  fscpu_engine e;
  uint8_t* st = e.top();
  const auto &reset = port("reset"), &x = port("x"), &o = port("o");
  for (int c = 0; c < 16; ++c) {
    st[reset.offset] = (c < 2);
    st[x.offset] = uint8_t(37 * c + 5);
    e.settle();
    uint16_t ov;
    memcpy(&ov, st + o.offset, 2);
    if (c >= 2) printf("c %d o %u\n", c, ov);
    e.edge();
  }
  return 0;
}
