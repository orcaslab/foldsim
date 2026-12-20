// The DPI function top.sv imports.
#include <cstdint>
extern "C" void fsim_test_mix(int a, int b, int* r) { *r = int(uint32_t(a) * 2654435761u + uint32_t(b)); }
