# Attached by pre_synth_hook.tcl as impl_1's last routing step's TCL.POST.
# Routing and the physical optimisation after it (route_design's own phys_opt
# pass, then post-route phys_opt_design) may leave LUT-RAM address pins with an
# implicit hold-fix annotation whose bel programming is not yet set. Bitgen's
# DRC refuses that (IMUX-1: "run route_design -finalize"). route_design
# -finalize sets it, and changes nothing when no such annotation is left.
puts "INFO: foldsim: route_design -finalize (implicit hold-fix programming)"
route_design -finalize
