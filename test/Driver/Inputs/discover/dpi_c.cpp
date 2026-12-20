// The C function discover-dpi.test's design imports.
#include <cstdint>
extern "C" void fsim_dpi_mix(int a, int b, int* r) { *r = int(uint32_t(a) * 2654435761u + uint32_t(b)); }
