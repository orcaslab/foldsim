# Applies foldsim's --slr-groups floorplan, $::env(FOLDSIM_FLOORPLAN), to the
# open synthesized design: each threaded copy kept whole in one SLR. A copy
# split over an SLR boundary pays a crossing on paths wholly inside it.
# Sourced before opt_design by ooc.tcl and by the image's implementation
# (pre_opt_hook.tcl; an XRT image's: flow/xrt/pre_opt_hook.tcl); the Makefile
# sets the variable when FOLDSIM_FLAGS has --slr-groups. The assignments land
# in floorplan.txt.
#
# The floorplan names either a group (fs_slr<g>: the placer picks the SLR) or,
# with foldsim --slr-region, the physical SLR each group was sized for (SLR<n>).
# USER_SLR_ASSIGNMENT is a placer hint that the placer may break when a group
# is near its SLR's capacity (b4e, 11-07: its largest group spread over all
# three SLRs). With FOLDSIM_SLR_PBLOCKS=1 a group assigned to a physical SLR is
# also held there by a hard pblock: the enclosing pblock's sites in that SLR (a
# reconfigurable module's region), or the whole SLR when the design has none.
# One pblock per (SLR, enclosing pblock), shared by every cell assigned to that
# SLR (the groups, and with --slr-level each simulator-level cell), the cells
# added in bulk: a pblock per cell made thousands of pblocks at ~1 a minute
# (v16kjG, 11-18) and would over-constrain placement.

proc fs_site_bounds {slr prefix} {
    # The lowest and highest Y of the SLR's sites (or clock regions) of one kind.
    # An SLR is a band of rows across the device, so the bounds hold for every
    # column.
    if {$prefix eq "CLOCKREGION"} {
        set objs [get_clock_regions -quiet -of_objects $slr]
    } else {
        set objs [get_sites -quiet -of_objects $slr -filter "NAME =~ ${prefix}_X*"]
    }
    set lo ""; set hi ""
    foreach o $objs {
        if {[regexp {Y(\d+)$} [get_property NAME $o] -> y]} {
            if {$lo eq "" || $y < $lo} { set lo $y }
            if {$hi eq "" || $y > $hi} { set hi $y }
        }
    }
    return [list $lo $hi]
}

proc fs_clip_ranges {ranges slr} {
    # Each rectangle of a pblock's GRID_RANGES cut to the rows of one SLR.
    set out {}
    array set bounds {}
    foreach r $ranges {
        if {![regexp {^(\w+)_X(\d+)Y(\d+):\w+_X(\d+)Y(\d+)$} $r -> p x0 y0 x1 y1]} {
            error "foldsim floorplan: pblock range not understood: $r"
        }
        if {![info exists bounds($p)]} { set bounds($p) [fs_site_bounds $slr $p] }
        lassign $bounds($p) lo hi
        if {$lo eq ""} { continue }
        set a [expr {max($y0, $lo)}]; set b [expr {min($y1, $hi)}]
        if {$a <= $b} { lappend out "${p}_X${x0}Y${a}:${p}_X${x1}Y${b}" }
    }
    return $out
}

proc fs_pblock_index {} {
    # Every cell assigned to a pblock directly -> that pblock's name: one query
    # per pblock, read before any cell is looked up.
    global fs_pb_of fs_pb_memo
    array unset fs_pb_of; array unset fs_pb_memo
    foreach pb [get_pblocks -quiet] {
        set n [get_property NAME $pb]
        set cs [get_cells -quiet -of_objects $pb]
        if {[llength $cs]} { foreach c [get_property NAME $cs] { set fs_pb_of($c) $n } }
    }
}

proc fs_enclosing_pblock {name parent} {
    # The pblock the cell (its NAME and PARENT) or its nearest ancestor is
    # assigned to, if any; each ancestor looked up once (cells share parents).
    global fs_pb_of fs_pb_memo
    if {[info exists fs_pb_of($name)]} { return $fs_pb_of($name) }
    set chain {}; set pb ""; set c $parent
    while {$c ne ""} {
        if {[info exists fs_pb_memo($c)]} { set pb $fs_pb_memo($c); break }
        lappend chain $c
        if {[info exists fs_pb_of($c)]} { set pb $fs_pb_of($c); break }
        set p [get_property PARENT [get_cells -quiet $c]]
        if {$p eq "" || $p eq $c} { break }
        set c $p
    }
    foreach x $chain { set fs_pb_memo($x) $pb }
    if {$pb eq ""} { set pb [fs_leaf_pblock $name] }
    return $pb
}

proc fs_leaf_pblock {name} {
    # A hierarchical cell none of whose ancestors is in a pblock may still have
    # its leaves in one: a reconfigurable module's region assigned leaf by leaf
    # (its pblock split where nested domain pblocks take subtrees, v16kjG
    # 11-18). The pblock of a direct leaf child that is not a foldsim SLR or
    # domain pblock, or "" when it has none.
    foreach leaf [get_cells -quiet -filter {IS_PRIMITIVE} $name/*] {
        foreach q [get_pblocks -quiet -of_objects $leaf] {
            set qn [get_property NAME $q]
            if {![string match fs_* $qn]} { return $qn }
        }
    }
    return ""
}

proc fs_slr_pblock {pb_name slr_name parent cells names} {
    # One hard pblock for every cell assigned to one SLR under one enclosing
    # pblock (parent, or "" for none): the parent's sites in that SLR, or the
    # whole SLR. The cells are added with one add_cells_to_pblock. A pblock
    # made before under the same parent whose cells all lie inside these cells
    # (the floorplan's domain pblocks, sourced first) is nested under it, so
    # what it spills stays in the SLR.
    set slr [get_slrs -quiet $slr_name]
    if {[llength $slr] != 1} { error "foldsim floorplan: no $slr_name on this device" }
    if {$parent ne ""} {
        set ranges [fs_clip_ranges [get_property GRID_RANGES [get_pblocks $parent]] $slr]
    } else {
        lassign [fs_site_bounds $slr CLOCKREGION] lo hi
        set xs {}
        foreach r [get_clock_regions -quiet -of_objects $slr] {
            regexp {X(\d+)Y} [get_property NAME $r] -> x; lappend xs $x
        }
        set xs [lsort -integer $xs]
        set ranges [list "CLOCKREGION_X[lindex $xs 0]Y${lo}:CLOCKREGION_X[lindex $xs end]Y${hi}"]
    }
    if {[llength $ranges] == 0} { error "foldsim floorplan: no sites of [expr {$parent ne "" ? $parent : "the device"}] in $slr_name" }
    # The domain pblocks under the same parent, with their cells, read before
    # the add: adding a group moves its whole subtree into this pblock, so a
    # domain pblock inside the group would be left empty (v16kjG test, 11-19).
    set want [expr {$parent ne "" ? $parent : "ROOT"}]
    set before {}
    foreach q [get_pblocks -quiet] {
        set qn [get_property NAME $q]
        if {[string match fs_pblock_* $qn] || [get_property PARENT $q] ne $want} { continue }
        set qc [get_cells -quiet -of_objects $q]
        if {[llength $qc]} { lappend before $qn $qc }
    }
    set pb [create_pblock $pb_name]
    resize_pblock $pb -add $ranges
    if {$parent ne ""} { set_property PARENT $parent $pb }
    # Hard: the copy may not spill out of its SLR (the point of the pblock).
    set_property IS_SOFT FALSE $pb
    add_cells_to_pblock $pb $cells
    set added [llength [get_cells -quiet -of_objects $pb]]
    if {$added != [llength $cells]} {
        puts "CRITICAL WARNING: foldsim floorplan: pblock $pb_name holds $added of [llength $cells] cells"
    }
    set nested {}
    foreach {qn qc} $before {
        set inside 1
        foreach c [get_property NAME $qc] {
            set hit 0
            foreach n $names { if {$c eq $n || [string first "$n/" $c] == 0} { set hit 1; break } }
            if {!$hit} { set inside 0; break }
        }
        if {!$inside} { continue }
        # Nested under this pblock, its cells (moved here by the add) back in it.
        if {[catch { set_property PARENT $pb_name [get_pblocks $qn]
                     add_cells_to_pblock [get_pblocks $qn] $qc } err]} {
            puts "CRITICAL WARNING: foldsim floorplan: pblock $qn not nested under $pb_name: $err"
        } else { lappend nested "$qn ([llength [get_cells -quiet -of_objects [get_pblocks $qn]]] cells)" }
    }
    puts "INFO: foldsim floorplan: pblock $pb_name ($slr_name of [expr {$parent ne "" ? $parent : "the device"}]: [llength $ranges] ranges): $added cells[expr {[llength $nested] ? ", nested [join $nested { }]" : ""}]"
    return $pb
}

if {[info exists ::env(FOLDSIM_FLOORPLAN)] && $::env(FOLDSIM_FLOORPLAN) ne ""} {
    set fs_floorplan $::env(FOLDSIM_FLOORPLAN)
    if {![file exists $fs_floorplan]} {
        error "foldsim floorplan not found: $fs_floorplan"
    }
    set fp [open $fs_floorplan r]
    # The copies' groups (foldsim_slr<n>); the virtual-memory controllers
    # placed with them (--vmem-engines) are cells of the kernel, absent from
    # an out-of-context run of the simulator alone.
    set fs_groups [regexp -all {hierarchical foldsim_slr} [read $fp]]
    close $fp
    source $fs_floorplan
    # (A floorplan names either placer-chosen groups, fs_slr<g>, or the region's SLRs by name, SLR<n>, with --slr-region.)
    set fs_cells [get_cells -quiet -hierarchical -filter {USER_SLR_ASSIGNMENT =~ "fs_*" || USER_SLR_ASSIGNMENT =~ "SLR*"}]
    set fs_pblocks [expr {[info exists ::env(FOLDSIM_SLR_PBLOCKS)] && $::env(FOLDSIM_SLR_PBLOCKS) eq "1"}]
    set fs_where {}; set fs_names {}
    if {[llength $fs_cells]} {
        set fs_where [get_property USER_SLR_ASSIGNMENT $fs_cells]
        set fs_names [get_property NAME $fs_cells]
    }
    # With pblocks: the cells by (SLR, enclosing pblock), one pblock each.
    set fs_pb_name [dict create]
    if {$fs_pblocks} {
        set t0 [clock seconds]
        fs_pblock_index
        set fs_parents [get_property PARENT $fs_cells]
        set groups [dict create]
        foreach c $fs_cells n $fs_names w $fs_where p $fs_parents {
            if {![string match "SLR*" $w]} { continue }
            set key [list $w [fs_enclosing_pblock $n $p]]
            dict lappend groups $key $c
            dict lappend groups [linsert $key end names] $n
        }
        set k 0
        dict for {key cells} $groups {
            if {[lindex $key 2] eq "names"} { continue }
            lassign $key w parent
            set name fs_pblock_$w
            if {[llength [get_pblocks -quiet $name]]} { set name fs_pblock_${w}_[incr k] }
            set names [dict get $groups [linsert $key end names]]
            fs_slr_pblock $name $w $parent $cells $names
            foreach n $names { dict set fs_pb_name $n $name }
        }
        puts "INFO: foldsim floorplan: [llength [get_pblocks -quiet fs_pblock_*]] SLR pblocks in [expr {[clock seconds] - $t0}] s"
    }
    set fp [open floorplan.txt w]
    foreach n $fs_names w $fs_where {
        puts $fp "$n $w[expr {[dict exists $fs_pb_name $n] ? " [dict get $fs_pb_name $n]" : ""}]"
    }
    close $fp
    # A floorplan that matches nothing would leave the copies to area-only
    # placement without a trace in the reports.
    if {[llength $fs_cells] == 0} {
        error "foldsim floorplan $fs_floorplan matched no cell"
    }
    if {[llength $fs_cells] < $fs_groups} {
        puts "CRITICAL WARNING: foldsim floorplan: [llength $fs_cells] of $fs_groups copies found"
    }
    puts "INFO: foldsim floorplan: [llength $fs_cells] threaded copies in SLR groups ($fs_floorplan[expr {$fs_pblocks ? ", pblocks" : ""}])"
}
