# package_xo.tcl: the foldsim kernel (foldsim_afu: the shell around a generated simulator) as a Vitis RTL kernel
# (.xo) for an XRT card such as the U55C. The kernel's ports are already a Vitis RTL kernel's: ap_clk, ap_rst_n,
# s_axi_control (AXI4-Lite, 16 address bits: the shell's registers 0x0000-0x0FFF, the drain-then-reset's
# 0x1000-0x101F and the masters' windows 0x1020, 0x1100-0x11FF, the profile stream's 0x2000-0x2FFF, FoldScout's
# configuration registers 0x3000-0x3BFF), m_axi_mem_<i> (AXI4, 512 bits). The kernel is user-managed (no ap_ctrl_hs
# block: the host drives the shell's own registers through xrt::ip), as Vortex's XRT flow packages its AFU
# (hw/syn/xilinx/xrt/package_kernel.tcl).
#
#   vivado -mode batch -source package_xo.tcl -tclargs <kernel_srcs.f> <out dir> <part>
#
# kernel_srcs.f: +incdir+<dir> lines and source files (foldsim_flow.py kernel-srcs); relative paths are taken from
# the list's own directory. Writes <out>/foldsim_afu.xo.

if { $::argc != 3 } {
    puts "usage: package_xo.tcl <kernel_srcs.f> <out dir> <part>"
    exit 1
}
set vcs_file [file normalize [lindex $::argv 0]]
set out      [file normalize [lindex $::argv 1]]
set part     [lindex $::argv 2]
set krnl     foldsim_afu
set base     [file dirname $vcs_file]
set packaged "$out/xo/packaged_kernel"

file delete -force $out/xo $out/$krnl.xo
create_project -force kernel_pack $out/xo/project -part $part

set fp [open $vcs_file r]
set data [read $fp]
close $fp
set incs {}
foreach line [split $data "\n"] {
    set line [string trim $line]
    if {$line eq "" || [string match "#*" $line]} { continue }
    if {[string match "+incdir+*" $line]} {
        set d [string range $line 8 end]
        if {[file pathtype $d] ne "absolute"} { set d [file normalize "$base/$d"] }
        lappend incs $d
    } else {
        if {[file pathtype $line] ne "absolute"} { set line [file normalize "$base/$line"] }
        add_files -norecurse $line
    }
}
# The headers the sources include (foldsim_sim.vh, foldsim_kernel.vh, foldsim_regs.vh, ...) go into the package
# too, so that v++ elaborates the kernel from the .xo alone.
foreach d $incs {
    foreach h [glob -nocomplain -directory $d *.vh *.svh] {
        add_files -norecurse $h
        set_property file_type {Verilog Header} [get_files $h]
    }
}
set_property include_dirs $incs [current_fileset]
set_property top $krnl [current_fileset]
update_compile_order -fileset sources_1

ipx::package_project -root_dir $packaged -vendor xilinx.com -library RTLKernel -taxonomy /KernelIP \
    -import_files -set_current false
ipx::unload_core $packaged/component.xml
ipx::edit_ip_in_project -upgrade true -name tmp_edit_project -directory $packaged $packaged/component.xml

set core [ipx::current_core]
set_property core_revision 1 $core
foreach up [ipx::get_user_parameters] {
    ipx::remove_user_parameter [get_property NAME $up] $core
}
ipx::infer_bus_interfaces xilinx.com:interface:aximm_rtl:1.0 $core
ipx::associate_bus_interfaces -busif s_axi_control -clock ap_clk $core

set masters {}
foreach bif [ipx::get_bus_interfaces -of_objects $core] {
    set n [get_property NAME $bif]
    if {[string match "m_axi_*" $n]} { lappend masters $n }
}
set masters [lsort -dictionary $masters]
if {[llength $masters] == 0} {
    puts "ERROR: package_xo: the kernel has no m_axi_* master"
    exit 1
}
foreach m $masters {
    # Direct HBM masters m_axi_hbm_<p> in the kernel's clock ([platform] hbm_clock "kernel": the virtual memories'
    # lanes, each bound to a pseudo-channel of its own) are packaged as any master; those in their own clock hbm_clk
    # (bound straight to the V80's HBM ports) are not.
    if {[string match "m_axi_hbm_*" $m] && [llength [ipx::get_ports hbm_clk -of_objects $core]] != 0} {
        puts "ERROR: package_xo: $m: direct HBM ports in their own clock hbm_clk are the V80's; not packaged here"
        exit 1
    }
    ipx::associate_bus_interfaces -busif $m -clock ap_clk $core
    set bif [ipx::get_bus_interfaces $m -of_objects $core]
    # Without NUM_*_OUTSTANDING the linker sizes the platform side of a port for 2 transactions in flight. 64: an
    # HBM read's round trip through the platform's interconnect is ~0.5-1 us, 56-112 kernel cycles at 112 MHz, and a
    # master that keeps a beat a cycle in flight needs that many (the virtual memories' controllers issue up to 128).
    foreach {p v} {NUM_READ_OUTSTANDING 64 NUM_WRITE_OUTSTANDING 64 HAS_BURST 0 SUPPORTS_NARROW_BURST 0} {
        if {[llength [ipx::get_bus_parameters $p -of_objects $bif]] == 0} { ipx::add_bus_parameter $p $bif }
        set_property value $v [ipx::get_bus_parameters $p -of_objects $bif]
    }
}

# The control port's 64 KiB (16 address bits). XRT's RTL-kernel flow wants a register for each master (its
# ASSOCIATED_BUSIF): placed where no block answers (0x1C00 on); nothing writes them (xrt::ip does not).
set mm [ipx::add_memory_map -quiet s_axi_control $core]
set ab [ipx::add_address_block -quiet reg0 $mm]
set_property range 65536 $ab
set off 0x1C00
foreach m $masters {
    set reg [ipx::add_register -quiet $m $ab]
    set_property address_offset $off $reg
    set_property size 64 $reg
    set_property value $m [ipx::add_register_parameter ASSOCIATED_BUSIF $reg]
    set off [expr {$off + 8}]
}
set_property slave_memory_map_ref s_axi_control [ipx::get_bus_interfaces -of $core s_axi_control]

set_property xpm_libraries {XPM_CDC XPM_MEMORY XPM_FIFO} $core
set_property sdx_kernel true $core
set_property sdx_kernel_type rtl $core
set_property supported_families { } $core
set_property auto_family_support_level level_2 $core
ipx::create_xgui_files $core
ipx::update_checksums $core
ipx::check_integrity -kernel $core
ipx::save_core $core
close_project -delete

package_xo -xo_path $out/$krnl.xo -kernel_name $krnl -ctrl_protocol user_managed -ip_directory $packaged
puts "package_xo: $out/$krnl.xo ([llength $masters] masters: $masters)"
