/* Inlined into both units: its frames name this header. */
static inline __attribute__((always_inline)) int mix(int a, int b) {
  int r = a ^ (b << 3);
  if (r & 4)
    r += b * 7;
  return r;
}
