// prof_hooks.svh: FOLDSIM_PROFILE hooks for a bench of a target `target` and a
// static simulator `dut` (a simulator built with --profile), with PROF defined:
// the target's observer rows at the target cycles +mask / +phase name, as
// foldsim_profile.py refgen's ref_dump.svh prints them (<+dir>/ref.csv), and the
// simulator's profile stream (<+dir>/profile.hex, foldsim_profile.py decode
// --raw), never stalled. A bench includes it with PROF only (and defines the
// macros empty without).
`ifdef PROF
// In the module, after `target`: the settings, the stream's wires, the
// reference's tasks.
`define PROF_DECL \
  int prof_mask_ = 0, prof_phase_ = 0, prof_fd_, prof_pfd_; \
  string prof_dir_ = "."; \
  wire prof_v_, prof_lost_; \
  wire [63:0] prof_b_; \
  wire [31:0] prof_lostn_; \
  initial begin \
    void'($value$plusargs("mask=%d", prof_mask_)); void'($value$plusargs("phase=%d", prof_phase_)); \
    void'($value$plusargs("dir=%s", prof_dir_)); \
  end
// The reference: open before the target's first cycle, a step after each
// target edge (t: the cycle just taken), close after the last.
`define PROF_REF_OPEN begin #0 prof_fd_ = $fopen({prof_dir_, "/ref.csv"}, "w"); prof_ref_zero(); end
`define PROF_REF_STEP(t) \
  if (((((t) + 1) ^ prof_phase_) & prof_mask_ & 16'hffff) == 0) prof_ref_dump(prof_fd_, ((t) + 1) & 16'hffff)
`define PROF_REF_CLOSE $fclose(prof_fd_)
// In `dut`'s port list.
`define PROF_PORTS \
    .prof_enable(1'b1), .prof_mask(16'(prof_mask_)), .prof_phase(16'(prof_phase_)), \
    .prof_ready(1'b1), .prof_valid(prof_v_), .prof_bits(prof_b_), .prof_lost(prof_lost_), \
    .prof_lost_count(prof_lostn_),
// After `dut`: the stream to profile.hex on the host clock `clk_`.
`define PROF_STREAM(clk_, rst_) \
  initial #0 prof_pfd_ = $fopen({prof_dir_, "/profile.hex"}, "w"); \
  always @(posedge clk_) if (!(rst_) && prof_v_) $fdisplay(prof_pfd_, "%016x", prof_b_);
// At the end, before the verdict: the stream's last rows, and LOST if any.
`define PROF_FLUSH(clk_) begin \
    repeat (2000) @(posedge clk_); $fclose(prof_pfd_); \
    if (prof_lost_) $display("LOST %0d rows", prof_lostn_); \
  end
`endif
