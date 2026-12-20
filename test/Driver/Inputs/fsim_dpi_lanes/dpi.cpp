// The DPI function top.sv imports.
#include <cstdint>
extern "C" void fsim_dpi_fma(long long a, long long b, long long c, long long* r) {
  *r = (long long)(uint64_t(a) * uint64_t(b) + (uint64_t(c) ^ 0x5bd1e995u));
}
