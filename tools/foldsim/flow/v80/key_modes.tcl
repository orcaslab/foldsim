# FOLDSCOUT_MULTISCHED (foldsim --key-schedules): the timing of a simulator of several schedules.
#
# The simulator holds every kept schedule's wiring side by side, and a run-time port's key selects one for a whole
# run (the key changes only while the target is held in reset). Vivado times the union: a path that takes one
# schedule's wiring into a shared copy and another schedule's wiring out of it is timed although no key takes it,
# and it can be the longest of the design (two schedules' zero-latency chains end to end).
#
# The key's groups are the modes (<gen>/foldsim_modes.txt, written by foldsim: a `mode <name>` line, then
# `select <register> <value>`: the simulator's register of the selected schedule and what it holds in that mode, and
# a `key <port> <value>...` line a port: the values the port takes in that mode). Per mode, a timing run of its own
# holds that register, and every bit of those ports that is one value over the mode's keys (set_case_analysis) and
# lists the arcs Vivado then disables (the timing arcs that are IS_DISABLED: an input that is a constant, or one that
# cannot reach the output while the others are held). An arc dead in mode m carries no transition while a key of m is selected.
# A path that passes, for EVERY mode, an arc dead in that mode is taken at no key:
#     set_false_path -through <dead in m1> -through <dead in m2> ...        (every order of the modes)
# Nothing else is relaxed: a path alive in some mode passes no dead arc of that mode and matches no such exception.
# A simulator generated before the register existed has the ports alone: only bits that are constant over a mode are
# held then, and a mode whose keys share no bit disables nothing (the union is timed as before).
#
#   parent (the implementation run, design in memory, before place_design; or any script with a design open):
#       source key_modes.tcl; fs_key_modes_apply <foldsim_modes.txt> <work dir> ?<checkpoint of this design>?
#   child (one a mode, started by the parent):
#       vivado -mode batch -source key_modes.tcl -tclargs --arcs <dcp> <foldsim_modes.txt> <mode index> <out file>

# (This file, for the children.)
set ::fs_key_modes_script [file normalize [info script]]

# The modes of a file: a list of {name {port {values} ...} {register value ...}}.
proc fs_key_modes_read {file} {
    set modes {}
    set fh [open $file r]
    while {[gets $fh line] >= 0} {
        set line [string trim $line]
        if {$line eq "" || [string index $line 0] eq "#"} { continue }
        if {[lindex $line 0] eq "mode"} {
            lappend modes [list [lrange $line 1 end] {} {}]
        } elseif {[lindex $line 0] eq "key" && [llength $modes]} {
            lassign [lindex $modes end] name ports selects
            lappend ports [lindex $line 1] [lrange $line 2 end]
            lset modes end [list $name $ports $selects]
        } elseif {[lindex $line 0] eq "select" && [llength $modes]} {
            lassign [lindex $modes end] name ports selects
            lappend selects [lindex $line 1] [lindex $line 2]
            lset modes end [list $name $ports $selects]
        }
    }
    close $fh
    return $modes
}

# The run-time inputs' configuration registers (foldsim_sim.vh beside the modes file: FOLDSIM_CFG_<i>_NAME): port ->
# its index in the kernel's foldsim_cfg.
proc fs_key_modes_cfg {file} {
    set map [dict create]
    set vh [file join [file dirname $file] foldsim_sim.vh]
    if {![file exists $vh]} { return $map }
    set fh [open $vh r]
    while {[gets $fh line] >= 0} {
        if {[regexp {^`define FOLDSIM_CFG_(\d+)_NAME "(\w+)"} $line - i name]} { dict set map $name $i }
    }
    close $fh
    return $map
}

# What holds bit `b` of the simulator's port `port`: where the simulator's boundary is in the netlist, the net or
# top-level port of that name (its one driver); else the kernel's configuration register of that input
# (foldsim_cfg's g_value[i].c, every replica of the bit). An empty list where the netlist shows neither: the bit is
# then not held. (Names are compared here, not in a filter: brackets.)
proc fs_key_modes_drivers {port b cfg} {
    set want [format {%s[%d]} $port $b]
    set nets {}
    foreach n [get_nets -quiet -hier -filter [format {NAME =~ "*/%s*"} $port]] {
        set nm [get_property NAME $n]
        if {[string equal [file tail $nm] $want] || ($b == 0 && [string equal [file tail $nm] $port])} { lappend nets $n }
    }
    if {[llength $nets]} {
        set pins [lsort -unique [get_pins -quiet -leaf -of_objects $nets -filter {DIRECTION == OUT}]]
        if {[llength $pins] == 1} { return $pins }
    }
    foreach p [get_ports -quiet -filter [format {NAME =~ "%s*"} $port]] {
        set nm [get_property NAME $p]
        if {[string equal $nm $want] || ($b == 0 && [string equal $nm $port])} { return [list $p] }
    }
    if {![dict exists $cfg $port]} { return {} }
    set i [dict get $cfg $port]
    set pins {}
    foreach c [get_cells -quiet -hier -filter {NAME =~ "*g_value*c_reg*" && IS_SEQUENTIAL}] {
        set nm [file tail [get_property NAME $c]]
        # g_value[<i>].c_reg[<b>], a one-bit value's g_value[<i>].c_reg, and their replicas (_rep, _replica).
        if {[regexp [format {^g_value\[%d\]\.c_reg(\[(\d+)\])?(_rep.*)?$} $i] $nm - - bit]} {
            if {$bit eq ""} { set bit 0 }
            if {$bit == $b} { lappend pins {*}[get_pins -quiet -of_objects $c -filter {REF_PIN_NAME == Q}] }
        }
    }
    return $pins
}

# Child: the arcs dead in mode `index`, the input pin of each a line.
proc fs_key_modes_arcs {dcp file index out} {
    open_checkpoint $dcp
    set modes [fs_key_modes_read $file]
    lassign [lindex $modes $index] name ports selects
    set cfg [fs_key_modes_cfg $file]
    set held 0
    # The register of the selected schedule (foldsim-union-schedules), every bit and replica of it: the mode itself.
    foreach {register value} $selects {
        foreach c [get_cells -quiet -hier -filter [format {NAME =~ "*%s_reg*" && IS_SEQUENTIAL} $register]] {
            if {![regexp [format {^%s_reg(\[(\d+)\])?(_rep.*)?$} $register] [file tail [get_property NAME $c]] - - b]} { continue }
            if {$b eq ""} { set b 0 }
            set q [get_pins -quiet -of_objects $c -filter {REF_PIN_NAME == Q}]
            if {![llength $q]} { continue }
            set_case_analysis [expr {($value >> $b) & 1}] $q
            incr held
            puts "KEYMODES: mode $index ($name): $register\[$b\] = [expr {($value >> $b) & 1}] at $q"
        }
    }
    foreach {port values} $ports {
        # (The bits any mode's keys of the port reach: above them every key is 0.)
        set most 1
        foreach mode $modes { foreach {p vs} [lindex $mode 1] { if {$p eq $port} { foreach v $vs { if {$v > $most} { set most $v } } } } }
        for {set b 0} {($most >> $b) != 0} {incr b} {
            set bit [expr {([lindex $values 0] >> $b) & 1}]
            set same 1
            foreach v $values { if {(($v >> $b) & 1) != $bit} { set same 0; break } }
            if {!$same} { continue }
            set pins [fs_key_modes_drivers $port $b $cfg]
            if {![llength $pins]} { continue }
            set_case_analysis $bit $pins
            incr held
            puts "KEYMODES: mode $index ($name): $port\[$b\] = $bit at $pins"
        }
    }
    # The disabled arcs of the look-up tables: an input that is a constant, or one that cannot reach the output
    # while the others are held. (Cells of one output alone, where an input pin has one arc: a pin is dead where
    # its arc is. A carry cell's inputs are left alive: nothing is relaxed through them.)
    set_param tcl.collectionResultDisplayLimit 0
    update_timing
    set cells [get_cells -quiet -hier -filter {IS_PRIMITIVE && (REF_NAME =~ "LUT?" || REF_NAME =~ "MUXF?")}]
    set arcs [get_timing_arcs -quiet -of_objects $cells -filter {IS_DISABLED}]
    set names {}
    if {[llength $arcs]} { set names [get_property FROM_PIN $arcs] }
    set n [llength $names]
    set oh [open $out.tmp w]
    if {$n} { puts $oh [join $names "\n"] }
    close $oh
    set oh [open $out.tmp a]; puts $oh "#held $held"; close $oh
    file rename -force $out.tmp $out
    puts "KEYMODES: mode $index ($name): $held bits held, $n arcs dead"
}

proc fs_key_modes_permutations {l} {
    if {[llength $l] <= 1} { return [list $l] }
    set r {}
    for {set i 0} {$i < [llength $l]} {incr i} {
        foreach p [fs_key_modes_permutations [lreplace $l $i $i]] { lappend r [linsert $p 0 [lindex $l $i]] }
    }
    return $r
}

# Parent: the exceptions on the design in memory. `dcp`: a checkpoint of this very netlist (written here if none).
# Returns the number of exceptions set (0: nothing to relax, or more modes than are handled).
proc fs_key_modes_apply {file work {dcp ""}} {
    # (A long collection is not cut short where it passes through a Tcl list.)
    set limit [get_param tcl.collectionResultDisplayLimit]
    set_param tcl.collectionResultDisplayLimit 0
    set rc [catch {fs_key_modes_apply_all $file $work $dcp} n opts]
    set_param tcl.collectionResultDisplayLimit $limit
    return -options $opts $n
}

proc fs_key_modes_apply_all {file work dcp} {
    set modes [fs_key_modes_read $file]
    set m [llength $modes]
    if {$m < 2} { puts "KEYMODES: $file: one mode: nothing to do"; return 0 }
    if {$m > 3} { puts "KEYMODES: $file: $m modes: more than 3 are not handled, the union is timed as it is"; return 0 }
    set file [file normalize $file]; set work [file normalize $work]
    file mkdir $work
    if {$dcp ne ""} { set dcp [file normalize $dcp] }
    if {$dcp eq ""} {
        set dcp [file join $work key_modes.dcp]
        write_checkpoint -force $dcp
    }
    set vivado [file join $::env(XILINX_VIVADO) bin vivado]
    set self $::fs_key_modes_script
    set serial [expr {[info exists ::env(FOLDSIM_KEY_MODES_SERIAL)] && $::env(FOLDSIM_KEY_MODES_SERIAL) ne ""}]
    set pids {}
    # (FOLDSIM_KEY_MODES_REUSE: the lists a run of this very netlist left in `work` are taken as they are.)
    set reuse [expr {[info exists ::env(FOLDSIM_KEY_MODES_REUSE)] && $::env(FOLDSIM_KEY_MODES_REUSE) ne ""}]
    for {set i 0} {$i < $m} {incr i} {
        set out [file join $work dead_$i.txt]
        if {$reuse && [file exists $out]} { continue }
        file delete -force $out
        set cmd [list $vivado -mode batch -nojournal -log [file join $work arcs_$i.log] -source $self \
                     -tclargs --arcs $dcp $file $i $out]
        if {$serial} { catch {exec {*}$cmd >& [file join $work arcs_$i.out]} } else {
            lappend pids {*}[exec sh -c "cd [list $work] && exec \"\$@\" > arcs_$i.out 2>&1" sh {*}$cmd &]
        }
    }
    # (The children end by themselves; a child that dies leaves no list and nothing is relaxed.)
    set waited 0
    while {!$serial} {
        set done 1
        for {set i 0} {$i < $m} {incr i} { if {![file exists [file join $work dead_$i.txt]]} { set done 0 } }
        if {$done} { break }
        set alive 0
        catch {exec true}
        foreach pid $pids {
            # (A child that ended and is not yet reaped still has its /proc entry: state Z.)
            if {![catch {set fh [open /proc/$pid/stat r]; set st [read $fh]; close $fh}] &&
                ![regexp {\) Z } $st]} { set alive 1 }
        }
        if {!$alive} { after 5000; set done 1
            for {set i 0} {$i < $m} {incr i} { if {![file exists [file join $work dead_$i.txt]]} { set done 0 } }
            if {$done} { break }
            puts "KEYMODES: a mode's timing run ended without its list ([file join $work arcs_*.log]): nothing relaxed"
            return 0
        }
        after 20000; incr waited 20
    }
    set dead {}
    for {set i 0} {$i < $m} {incr i} {
        set out [file join $work dead_$i.txt]
        if {![file exists $out]} { puts "KEYMODES: no $out: nothing relaxed"; return 0 }
        set d [dict create]; set held 0
        set fh [open $out r]
        while {[gets $fh line] >= 0} {
            if {[string match "#held *" $line]} { set held [lindex $line 1]; continue }
            dict set d $line 1
        }
        close $fh
        puts "KEYMODES: mode $i ([lindex $modes $i 0]): $held bits held, [dict size $d] arcs dead"
        if {$held == 0} { puts "KEYMODES: mode $i holds no bit: nothing relaxed"; return 0 }
        lappend dead $d
    }
    # An arc dead in every mode is on no timed path that matters here (the held bits' own arcs); it marks nothing.
    set sets {}
    for {set i 0} {$i < $m} {incr i} {
        set names {}
        dict for {pin -} [lindex $dead $i] {
            set all 1
            for {set j 0} {$j < $m} {incr j} { if {$j != $i && ![dict exists [lindex $dead $j] $pin]} { set all 0; break } }
            if {!$all} { lappend names $pin }
        }
        set pins [get_pins -quiet $names]
        puts "KEYMODES: mode $i: [llength $names] arcs dead in it alone or with some modes, [llength $pins] pins found"
        if {![llength $pins]} { puts "KEYMODES: no arc of mode $i's own: nothing relaxed"; return 0 }
        lappend sets $pins
    }
    set n 0
    set idx {}; for {set i 0} {$i < $m} {incr i} { lappend idx $i }
    foreach order [fs_key_modes_permutations $idx] {
        set cmd [list set_false_path]
        foreach i $order { lappend cmd -through [lindex $sets $i] }
        {*}$cmd
        incr n
    }
    puts "KEYMODES: $n exceptions set over $m modes (a path dead in every mode)"
    return $n
}

if {[info exists ::argv] && [lindex $::argv 0] eq "--arcs"} {
    lassign $::argv - dcp file index out
    if {[info exists ::env(FOLDSIM_KEY_MODES_THREADS)]} { set_param general.maxThreads $::env(FOLDSIM_KEY_MODES_THREADS) }
    fs_key_modes_arcs $dcp $file $index $out
    exit 0
}
