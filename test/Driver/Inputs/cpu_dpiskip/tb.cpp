// Drives top.sv for 6000 cycles: each instance enabled one cycle in sixteen
// at random, a changed every 32nd cycle; prints a checksum of the output
// every 500 cycles.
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
  const auto &en = port("en"), &a = port("a"), &q = port("q");
  uint64_t r = 0x6a09e667f3bcc909ull, h = 0;
  auto rnd = [&] { r ^= r << 13; r ^= r >> 7; r ^= r << 17; return r; };
  for (int c = 0; c < 6000; ++c) {
    st[en.offset] = uint8_t(rnd() & rnd() & rnd() & rnd());
    if (c % 32 == 0) {
      const uint32_t v = uint32_t(rnd());
      memcpy(st + a.offset, &v, 4);
    }
    e.settle();
    for (uint32_t i = 0; i < 4; ++i) h = (h ^ st[q.offset + i]) * 0x100000001b3ull;
    if (c % 500 == 499) printf("c %d %016llx\n", c, (unsigned long long)h);
    e.edge();
  }
  return 0;
}
