FIRRTL version 4.0.0
; fsim-firrtl.test's design, as Chisel writes a circuit: Stage and StageB are
; the same logic under two names (FIRRTL's dedup makes them one module, one
; class of four instances), chained through a Mealy output (pass) within one
; cycle; a register with a synchronous reset, a memory with a write mask, a
; read port of latency 1 and one of latency 0, a read-write port, a wide
; port, a printf, an assert and a stop (dropped by the import, as the Verilog
; import drops them).
circuit Top :
  module Stage :
    input clock : Clock
    input reset : UInt<1>
    input in : UInt<8>
    input in_valid : UInt<1>
    output acc : UInt<8>
    output acc_valid : UInt<1>
    output pass : UInt<8>
    regreset r : UInt<8>, clock, reset, UInt<8>(0)
    regreset v : UInt<1>, clock, reset, UInt<1>(0)
    reg big : UInt<20>, clock
    when in_valid :
      connect r, tail(add(r, in), 1)
    connect v, in_valid
    connect big, tail(add(big, pad(in, 20)), 1)
    connect acc, r
    connect acc_valid, v
    connect pass, xor(in, bits(big, 7, 0))
    printf(clock, in_valid, "stage %d\n", r)

  module StageB :
    input clock : Clock
    input reset : UInt<1>
    input in : UInt<8>
    input in_valid : UInt<1>
    output acc : UInt<8>
    output acc_valid : UInt<1>
    output pass : UInt<8>
    regreset r : UInt<8>, clock, reset, UInt<8>(0)
    regreset v : UInt<1>, clock, reset, UInt<1>(0)
    reg big : UInt<20>, clock
    when in_valid :
      connect r, tail(add(r, in), 1)
    connect v, in_valid
    connect big, tail(add(big, pad(in, 20)), 1)
    connect acc, r
    connect acc_valid, v
    connect pass, xor(in, bits(big, 7, 0))
    printf(clock, in_valid, "stage %d\n", r)

  public module Top :
    input clock : Clock
    input reset : UInt<1>
    input a : UInt<8>
    input vld : UInt<4>
    input waddr : UInt<4>
    input wdata : UInt<16>
    input wmask : UInt<2>
    input wen : UInt<1>
    input raddr : UInt<4>
    input wide_in : UInt<70>
    output q : UInt<32>
    output chain : UInt<8>
    output rdata : UInt<16>
    output cdata : UInt<16>
    output wide_out : UInt<70>
    output cnt : UInt<16>
    output rwdata : UInt<16>

    inst s0 of Stage
    inst s1 of StageB
    inst s2 of Stage
    inst s3 of StageB
    connect s0.clock, clock
    connect s1.clock, clock
    connect s2.clock, clock
    connect s3.clock, clock
    connect s0.reset, reset
    connect s1.reset, reset
    connect s2.reset, reset
    connect s3.reset, reset
    connect s0.in, a
    connect s1.in, s0.pass
    connect s2.in, s1.pass
    connect s3.in, s2.pass
    connect s0.in_valid, bits(vld, 0, 0)
    connect s1.in_valid, bits(vld, 1, 1)
    connect s2.in_valid, bits(vld, 2, 2)
    connect s3.in_valid, bits(vld, 3, 3)
    connect q, cat(cat(s3.acc, s2.acc), cat(s1.acc, s0.acc))
    connect chain, s3.pass

    mem m :
      data-type => UInt<8>[2]
      depth => 16
      read-latency => 1
      write-latency => 1
      reader => r
      reader => c
      writer => w
      read-under-write => undefined
    mem mc :
      data-type => UInt<16>
      depth => 16
      read-latency => 0
      write-latency => 1
      reader => r
      writer => w
      read-under-write => undefined
    connect m.r.clk, clock
    connect m.r.en, UInt<1>(1)
    connect m.r.addr, raddr
    connect m.c.clk, clock
    connect m.c.en, UInt<1>(0)
    connect m.c.addr, raddr
    connect m.w.clk, clock
    connect m.w.en, wen
    connect m.w.addr, waddr
    connect m.w.data[0], bits(wdata, 7, 0)
    connect m.w.data[1], bits(wdata, 15, 8)
    connect m.w.mask[0], bits(wmask, 0, 0)
    connect m.w.mask[1], bits(wmask, 1, 1)
    connect rdata, cat(m.r.data[1], m.r.data[0])
    connect mc.r.clk, clock
    connect mc.r.en, UInt<1>(1)
    connect mc.r.addr, xor(raddr, UInt<4>(5))
    connect mc.w.clk, clock
    connect mc.w.en, wen
    connect mc.w.addr, waddr
    connect mc.w.data, xor(wdata, cat(s0.acc, s1.acc))
    connect mc.w.mask, UInt<1>(1)
    connect cdata, mc.r.data

    ; a read-write port: its read data shown after a read only (undefined
    ; after a write)
    mem mrw :
      data-type => UInt<16>
      depth => 8
      read-latency => 1
      write-latency => 1
      readwriter => rw
      read-under-write => undefined
    connect mrw.rw.clk, clock
    connect mrw.rw.en, UInt<1>(1)
    connect mrw.rw.addr, bits(raddr, 2, 0)
    connect mrw.rw.wmode, wen
    connect mrw.rw.wdata, xor(wdata, UInt<16>(0h1234))
    connect mrw.rw.wmask, UInt<1>(1)
    reg rwrd : UInt<1>, clock
    connect rwrd, not(wen)
    connect rwdata, mux(rwrd, mrw.rw.rdata, UInt<16>(0))

    regreset count : UInt<16>, clock, reset, UInt<16>(7)
    connect count, tail(add(count, UInt<16>(3)), 1)
    connect cnt, count
    reg wreg : UInt<70>, clock
    connect wreg, xor(wide_in, cat(count, cat(count, cat(count, cat(count, UInt<6>(0))))))
    connect wide_out, wreg
    assert(clock, leq(count, UInt<16>(65535)), UInt<1>(1), "count in range")
    when and(not(reset), eq(count, UInt<16>(1))) :
      stop(clock, UInt<1>(1), 0)
