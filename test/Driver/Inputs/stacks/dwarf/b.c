/* inline-frames test program, unit b: a noinline function with an inlined header function. */
#include "inl.h"

extern volatile int sink;

static inline __attribute__((always_inline)) int twice(int x) { return mix(x, x + 1) * 2; }

__attribute__((noinline)) int helper(int v) {
  int r = 0;
  for (int k = 0; k < (v & 7); k++)
    r += twice(k + v);
  sink = r;
  return r;
}
