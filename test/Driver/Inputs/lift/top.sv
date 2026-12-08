// An interface-port unit (U) at one instantiation site (Stage) whose two
// instances differ in a real parameter (W): foldsim-lift's `sets` gives one
// plain-port wrapper per parameter set, each a class.
interface bus_if #(parameter int W = 8) ();
  logic [W-1:0] data;
  logic valid;
  modport master (output data, valid);
  modport slave (input data, valid);
endinterface

module U #(parameter int W = 8, parameter int ID = 0) (
  input logic clk,
  bus_if.slave in,
  bus_if.master out
);
  always_ff @(posedge clk) begin
    out.data <= in.data + W'(ID + 1);
    out.valid <= in.valid;
  end
endmodule

module Stage #(parameter int W = 8, parameter int ID = 0) (
  input logic clk,
  bus_if.slave in,
  bus_if.master out
);
  U #(.W(W), .ID(ID)) u (.clk(clk), .in(in), .out(out));
endmodule

module Top (
  input logic clk,
  input logic v,
  input logic [7:0] a,
  input logic [15:0] b,
  output logic [7:0] y,
  output logic [15:0] z
);
  bus_if #(8) ia (); bus_if #(8) oa ();
  bus_if #(16) ib (); bus_if #(16) ob ();
  assign ia.data = a; assign ia.valid = v; assign y = oa.data;
  assign ib.data = b; assign ib.valid = v; assign z = ob.data;
  Stage #(.W(8), .ID(1)) narrow (.clk(clk), .in(ia), .out(oa));
  Stage #(.W(16), .ID(2)) wide (.clk(clk), .in(ib), .out(ob));
endmodule
