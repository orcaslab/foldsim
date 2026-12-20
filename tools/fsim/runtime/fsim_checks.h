// fsim: the host side of the check records (foldsim-sim-checks): what the
// design's clocked procedures print and check, as Verilator does it.
//
// The records of a clocked procedure (a group) are a clocked DPI call of the
// model, fsim_chk_<group>(words), made at the clock edge where the procedure
// would print or fail, with the values of the cycle before it; fsim generates
// each function (<work>/fsim_checks.cpp) from the import's report, and it
// calls fire() for each record that fires, in source order.
//
//  - $display / $write: the message, as Verilator formats it (_vl_vsformat:
//    %d %h %b %o %c %t %m, widths, the `0` and `-` flags; a `-` holds for the
//    fields after it in the print).
//  - $info / $warning: `[<time>] -Info: <file>:<line>: <scope>: <message>`
//    (%Warning); the run goes on.
//  - $error, $fatal, a failed immediate assert or assume: `[<time>] %Error:
//    <file>:<line>: Assertion failed in <scope>: <message>` (%Fatal; an assert
//    without an action: `'assert' failed.`), then the
//    run ends as Verilator's $stop ends it (error limit 1): `%Error:
//    <path>:<line>: Verilog $stop`, `Aborting...`, exit status 1.
//
// <time> is the harness's sc_time_stamp() (Verilator's convention), if it has
// one, else 0. <scope> (%m) is the module that holds the check: a record
// carries no instance path (a class's instances share its code).
#pragma once

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>
#include <unistd.h>

double sc_time_stamp() __attribute__((weak));

namespace fsim {
namespace checks {

struct Piece {
  const char* lit;  // a literal, or null
  int arg;          // the argument (-1: none)
  char fmt;         // d b o h H c
  int bits;
  int width;        // -1: none given
  bool left, zero, sgn, time, hier;
};

struct Record {
  const char* task;    // display info warning error fatal assert assume
  const char* file;    // the source's path, as the import read it
  const char* base;    // its name
  int line;
  const char* scope;   // %m
  const Piece* pieces;
  int npieces;
  const int* offs;     // each argument's first word, then the words' count
  int nargs;
};

inline uint64_t now() { return sc_time_stamp ? uint64_t(sc_time_stamp()) : 0; }

// Bits [0, bits) of words w as an unsigned decimal (long division).
inline std::string udec(const uint64_t* w, int bits) {
  int n = (bits + 63) / 64;
  if (n == 1) {
    uint64_t v = bits == 64 ? w[0] : (w[0] & ((uint64_t(1) << bits) - 1));
    return std::to_string(v);
  }
  uint64_t t[64];
  if (n > 64) n = 64;
  memcpy(t, w, sizeof(uint64_t) * n);
  if (bits % 64) t[n - 1] &= (uint64_t(1) << (bits % 64)) - 1;
  std::string s;
  for (;;) {
    bool zero = true;
    unsigned __int128 r = 0;
    for (int i = n - 1; i >= 0; --i) {
      unsigned __int128 cur = (r << 64) | t[i];
      t[i] = uint64_t(cur / 10);
      r = cur % 10;
      zero &= t[i] == 0;
    }
    s.insert(s.begin(), char('0' + int(r)));
    if (zero) break;
  }
  return s;
}

// The text of one argument.
inline std::string field(const Piece& p, const uint64_t* w) {
  int bits = p.bits;
  int n = (bits + 63) / 64;
  if (p.fmt == 'c') return std::string(1, char(w[0] & 0xff));
  auto bit = [&](int i) { return int((w[i / 64] >> (i % 64)) & 1); };
  if (p.fmt == 'd') {
    if (p.sgn && bit(bits - 1)) {
      // two's complement magnitude
      uint64_t m[64];
      int k = n > 64 ? 64 : n;
      uint64_t carry = 1;
      for (int i = 0; i < k; ++i) {
        uint64_t x = ~w[i];
        m[i] = x + carry;
        carry = carry && m[i] == 0;
      }
      return "-" + udec(m, bits);
    }
    return udec(w, bits);
  }
  int shift = p.fmt == 'b' ? 1 : p.fmt == 'o' ? 3 : 4;
  int digits = (bits + shift - 1) / shift;
  std::string s;
  for (int d = digits - 1; d >= 0; --d) {
    int v = 0;
    for (int b = shift - 1; b >= 0; --b) {
      int i = d * shift + b;
      v = (v << 1) | (i < bits ? bit(i) : 0);
    }
    s += "0123456789abcdef"[v];
  }
  size_t nz = s.find_first_not_of('0');
  return nz == std::string::npos ? "0" : s.substr(nz);
}

inline int autoWidth(const Piece& p) {
  if (p.fmt == 'd') {
    if (p.bits <= 0) return 1;
    if (p.sgn) {
      // len(str(-(1 << (bits - 1))))
      uint64_t m[64] = {0};
      int b = p.bits - 1;
      if (b / 64 < 64) m[b / 64] = uint64_t(1) << (b % 64);
      return int(udec(m, p.bits).size()) + 1;
    }
    uint64_t ones[64];
    memset(ones, 0xff, sizeof ones);
    return int(udec(ones, p.bits).size());
  }
  int shift = p.fmt == 'b' ? 1 : p.fmt == 'o' ? 3 : 4;
  return (p.bits + shift - 1) / shift;
}

inline std::string message(const Record& r, const uint64_t* w) {
  std::string out;
  bool left = false;
  for (int k = 0; k < r.npieces; ++k) {
    const Piece& p = r.pieces[k];
    if (p.lit) {
      out += p.lit;
      continue;
    }
    left = left || p.left;
    if (p.hier) {
      out += r.scope;
      continue;
    }
    std::string text;
    if (p.time) {
      uint64_t t = now();
      text = std::to_string(t);
    } else {
      if (p.fmt == 'c') {
        out += field(p, w + r.offs[p.arg]);
        continue;
      }
      text = field(p, w + r.offs[p.arg]);
    }
    int width = p.width >= 0 ? p.width : (p.fmt == 'd' || !left ? autoWidth(p) : 0);
    if (int(text.size()) < width) {
      size_t pad = size_t(width) - text.size();
      if (left)
        text.append(pad, ' ');
      else
        text.insert(0, pad, p.zero ? '0' : ' ');
    }
    out += text;
  }
  return out;
}

inline std::mutex& lock() {
  static std::mutex m;
  return m;
}

inline void fire(const Record& r, const uint64_t* w) {
  std::lock_guard<std::mutex> g(lock());
  std::string task = r.task;
  std::string msg = message(r, w);
  if ((task == "assert" || task == "assume") && msg.empty())
    msg = "'assert' failed.";  // (an assert or assume without an action)
  if (task == "display") {
    fputs(msg.c_str(), stdout);
    return;
  }
  bool stop = task != "info" && task != "warning";
  const char* tag = task == "info" ? "-Info" : task == "warning" ? "%Warning" : task == "fatal" ? "%Fatal" : "%Error";
  std::string head = "[" + std::to_string(now()) + "] " + tag + ": " + r.base + ":" + std::to_string(r.line) + ": ";
  head += stop ? std::string("Assertion failed in ") + r.scope : std::string(r.scope);
  if (!msg.empty()) head += ": " + msg;
  head += "\n";
  fputs(head.c_str(), stdout);
  if (!stop) return;
  // Verilator's $stop at the error limit (1): vl_stop -> vl_fatal.
  fprintf(stdout, "%%Error: %s:%d: Verilog $stop\n", r.file, r.line);
  fflush(stdout);
  fputs("Aborting...\n", stdout);
  fflush(nullptr);
  _exit(1);
}

}  // namespace checks
}  // namespace fsim
