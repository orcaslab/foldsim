// cpu-host-affinity.test's harness: a few cycles of the model on FSIM_THREADS
// threads, then every thread's allowed CPUs, the calling thread's first:
// "caller <list>", "thread <list>" (from /proc/self/task/<tid>/status).
#include <cstdio>
#include <cstring>
#include <dirent.h>
#include <string>
#include <unistd.h>
#include "Top_model.h"

static std::string allowed(const std::string& tid) {
  std::string path = "/proc/self/task/" + tid + "/status", line;
  FILE* f = fopen(path.c_str(), "r");
  if (!f) return "?";
  char buf[512];
  while (fgets(buf, sizeof buf, f))
    if (!strncmp(buf, "Cpus_allowed_list:", 18)) {
      line = buf + 18;
      break;
    }
  fclose(f);
  while (!line.empty() && (line[0] == ' ' || line[0] == '\t')) line.erase(0, 1);
  while (!line.empty() && (line.back() == '\n' || line.back() == ' ')) line.pop_back();
  return line;
}

int main() {
  TopModel* d = new TopModel;
  d->reset = 1;
  for (int c = 0; c < 20; ++c) {
    d->clk = 0; d->eval();
    d->clk = 1; d->eval();
  }
  const std::string self = std::to_string(getpid());
  printf("caller %s\n", allowed(self).c_str());
  if (DIR* dir = opendir("/proc/self/task")) {
    while (dirent* e = readdir(dir))
      if (e->d_name[0] != '.' && self != e->d_name) printf("thread %s\n", allowed(e->d_name).c_str());
    closedir(dir);
  }
  d->final();
  delete d;
  return 0;
}
