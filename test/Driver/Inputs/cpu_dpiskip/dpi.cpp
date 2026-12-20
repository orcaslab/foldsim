// The C functions top.sv imports.
#include <cstdint>
extern "C" void cpu_dpi_mix(int a, int b, int* r) { *r = int(uint32_t(a) * 2654435761u + (uint32_t(b) >> 3)); }
extern "C" void cpu_dpi_acc(int a, int b, int* r) { *r = int(uint32_t(a) * 40503u ^ (uint32_t(b) << 1)); }
