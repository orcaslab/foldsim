"""drain_mutants.py <mutant> <foldsim_axi_drain.sv | foldsim_drain_rx.sv> <out.sv>: a copy of the drain gate (or its
receiver) with one defect, for
afu-drain-reset.test to show tb_afu_drain.sv catches it (each must FAIL there)."""
import sys

MUTANTS = {
    # The drain counter counts read beats, not bursts: drained with reads in memory.
    'r_beats': ("wire r_end   = m_rvalid & m_rready & m_rlast;", "wire r_end   = m_rvalid & m_rready;"),
    # Drained without waiting for the writes' B.
    'no_b': ("if (rd_n[c] != '0 || wr_n[c] != '0)", "if (rd_n[c] != '0)"),
    # Drained in the middle of a W burst.
    'no_burst': ("blocked & cnt_zero & lead_zero & ~w_inb", "blocked & cnt_zero & lead_zero"),
    # Per id class: the answers counted against class 0 whatever their id.
    'one_id': ("- COUNT_W'(r_end && (32'(m_rid[IDC-1:0]) == c));", "- COUNT_W'(r_end && (c == 0));"),
    # The block applied at once: an offered AR withdrawn.
    'withdraw': ("wire ar_pass = ~blocked | ar_off;", "wire ar_pass = (mode == PASS);"),
    # (foldsim_drain_rx.sv) The receiver takes the gate's answer whatever command it answers.
    'rx_noguard': ("assign ack    = ack_q & (seen_q == cmd);", "assign ack    = ack_q;"),
}

name, src, dst = sys.argv[1:4]
old, new = MUTANTS[name]
s = open(src).read()
if s.count(old) != 1:
    sys.exit(f'drain_mutants: {name}: the original text is not in {src} exactly once')
open(dst, 'w').write(s.replace(old, new))
