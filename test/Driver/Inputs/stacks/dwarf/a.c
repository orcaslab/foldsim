/* inline-frames test program, unit a: inlining two and three deep, inside lexical blocks and loops. */
#include "inl.h"

volatile int sink;

static inline __attribute__((always_inline)) int sq(int x) { return x * x + 1; }

static inline __attribute__((always_inline)) int add3(int x) {
  int s = 0;
  for (int i = 0; i < x; i++)
    s += sq(i) + mix(i, s);
  return s;
}

__attribute__((noinline)) int helper(int);

__attribute__((noinline)) int work(int n) {
  int t = 0;
  for (int i = 0; i < n; i++) {
    if (i & 1) {
      int u = add3(i);
      t += u;
    } else {
      t -= sq(t);
    }
    sink = t;
  }
  return t + helper(t);
}

int main(int argc, char **argv) {
  (void)argv;
  return work(argc + 5);
}

void _start(void) { sink = main(1, 0); for (;;) ; }
