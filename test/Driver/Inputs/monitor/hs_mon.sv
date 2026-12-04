// FOLDSIM_PROFILE C9 (b): a handshake monitor, ordinary SV, bound by a tap file (monitors.toml). Private state:
// whether a transfer is pending and its datum; observers (named so): the transfers, the longest wait, a histogram
// of waits is left out; an assert: a pending datum does not change (it does, in this design: counted).
module HsMon #(parameter int W = 4) (input logic clk, input logic rst, input logic valid, input logic ready,
                                     input logic [W-1:0] data);
  logic pend;
  logic [W-1:0] held;
  logic [3:0] wait_n;
  logic [11:0] foldsim_obs_acc__xfers;
  logic [3:0] foldsim_obs_max__wait;
  always_ff @(posedge clk) begin
    if (rst) begin
      pend <= 0; held <= 0; wait_n <= 0;
    end else begin
      pend <= valid & ~ready;
      if (valid & ~ready & ~pend) held <= data;
      wait_n <= valid & ~ready ? (wait_n == 4'hf ? wait_n : wait_n + 4'd1) : 4'd0;
      foldsim_obs_acc__xfers <= foldsim_obs_acc__xfers + 12'(valid & ready);
      if (valid & ready && wait_n > foldsim_obs_max__wait) foldsim_obs_max__wait <= wait_n;
    end
  end
  a_stable: assert property (@(posedge clk) disable iff (rst) !(pend && valid && data != held));
endmodule
