// Drives the CPU simulator of top.sv as tb.sv drives the RTL: inputs set with
// the clock low, outputs read settled, then the clock edge.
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
  const auto &reset = port("reset"), &en = port("en"), &x = port("x"), &y = port("y"), &z = port("z");
  for (int c = 0; c < 10; ++c) {
    st[reset.offset] = (c < 2);
    st[en.offset] = (c % 3) != 0;
    st[x.offset] = uint8_t(3 * c + 1);
    e.settle();
    if (c >= 2) printf("c %d y %u z %u\n", c, st[y.offset], st[z.offset]);
    e.edge();
  }
  return 0;
}
