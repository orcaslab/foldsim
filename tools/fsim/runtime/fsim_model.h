// Copyright © 2019-2023
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// fsim: the C++ types of a model's ports (docs/fsim.md).
//
// A port of up to 64 bits is an unsigned integer of the smallest of 8, 16, 32
// and 64 bits that holds it; a wider port is a Wide<W>, 32-bit words least
// significant first, whose data() is its words; an unpacked array port is an
// Unpacked<T, N> of its elements, index i being the element of the declared
// range's i-th lowest index. A harness writes the inputs' fields and reads the
// outputs' between evaluations, as with any cycle-based simulator's model.
// Bits above a port's width are ignored on input and read as 0 on output.

#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <type_traits>

namespace fsim {

template <unsigned W>
struct Wide {
  static constexpr unsigned kWords = (W + 31) / 32;
  uint32_t w[kWords] = {};
  uint32_t* data() { return w; }
  const uint32_t* data() const { return w; }
  uint32_t& operator[](size_t i) { return w[i]; }
  const uint32_t& operator[](size_t i) const { return w[i]; }
  static constexpr unsigned width() { return W; }
};

template <typename T, size_t N>
struct Unpacked {
  T e[N] = {};
  T& operator[](size_t i) { return e[i]; }
  const T& operator[](size_t i) const { return e[i]; }
  T* data() { return e; }
  const T* data() const { return e; }
  static constexpr size_t size() { return N; }
};

// A memory of the design, found by its path (Model::memory): element i is
// the `bytes()` bytes at `at(i)`, its bits little endian (those above `bits`
// zero). A harness loads or reads it between evaluations, as with Verilator's
// public memories; a load belongs before the first evaluation, or the engine
// may take the instance holding it for quiet (it skips the edges that change
// none of its state) on the strength of state it no longer has.
struct Memory {
  uint8_t* data = nullptr;
  uint32_t stride = 0;  // bytes from one element to the next
  uint32_t bits = 0;    // an element's bits
  uint64_t depth = 0;   // elements
  explicit operator bool() const { return data != nullptr; }
  uint32_t bytes() const { return (bits + 7) / 8; }
  uint8_t* at(uint64_t i) const { return data + i * stride; }
};

// The field type of a port of W bits.
template <unsigned W>
using Bits = typename std::conditional<(W <= 8), uint8_t,
             typename std::conditional<(W <= 16), uint16_t,
             typename std::conditional<(W <= 32), uint32_t,
             typename std::conditional<(W <= 64), uint64_t, Wide<W>>::type>::type>::type>::type;

namespace detail {

// Writes the w low bits of v (little-endian bytes) at bit lsb of st, the
// other bits of st unchanged; true if st changed.
inline bool put_bits(uint8_t* st, uint32_t lsb, uint32_t w, const uint8_t* v) {
  uint8_t* d = st + (lsb >> 3);
  const uint32_t sh = lsb & 7;
  bool changed = false;
  if (sh == 0) {
    const uint32_t full = w >> 3, rest = w & 7;
    if (full && memcmp(d, v, full) != 0) {
      memcpy(d, v, full);
      changed = true;
    }
    if (rest) {
      const uint8_t m = uint8_t((1u << rest) - 1);
      const uint8_t x = uint8_t((d[full] & ~m) | (v[full] & m));
      changed |= x != d[full];
      d[full] = x;
    }
    return changed;
  }
  // (an element of a packed array of narrow elements: a few bits)
  for (uint32_t i = 0; i < w; ++i) {
    uint8_t& b = d[(sh + i) >> 3];
    const uint8_t m = uint8_t(1u << ((sh + i) & 7));
    const uint8_t x = ((v[i >> 3] >> (i & 7)) & 1) ? uint8_t(b | m) : uint8_t(b & ~m);
    changed |= x != b;
    b = x;
  }
  return changed;
}

// Reads w bits at bit lsb of st into v (little-endian bytes, `bytes` of
// them: those past the w bits zero).
inline void get_bits(const uint8_t* st, uint32_t lsb, uint32_t w, uint8_t* v, uint32_t bytes) {
  const uint8_t* s = st + (lsb >> 3);
  const uint32_t sh = lsb & 7;
  if (sh == 0) {
    const uint32_t full = w >> 3, rest = w & 7;
    memcpy(v, s, full);
    uint32_t n = full;
    if (rest) v[n++] = uint8_t(s[full] & ((1u << rest) - 1));
    if (n < bytes) memset(v + n, 0, bytes - n);
    return;
  }
  memset(v, 0, bytes);
  for (uint32_t i = 0; i < w; ++i)
    if ((s[(sh + i) >> 3] >> ((sh + i) & 7)) & 1) v[i >> 3] |= uint8_t(1u << (i & 7));
}

}  // namespace detail
}  // namespace fsim
