# Runs on impl_1 after the post-route phys_opt_design that foldsim_flow.py xrt-cfg turns on (AggressiveExplore, as
# the V80 flow's): phys_opt can rewire a few LUTs after routing and leave their nets unrouted (the V80's runbook D,
# 2026-11-19: write_device_image refused after 283 minutes). An incremental route_design then routes only those nets.
set fs_rs [report_route_status -return_string]
set fs_open 0
foreach re {{# of unrouted nets\.*\s*:\s*(\d+)} {# of nets with routing errors\.*\s*:\s*(\d+)}} {
  if {[regexp $re $fs_rs -> n]} { incr fs_open $n }
}
if {$fs_open > 0} {
  puts "INFO: foldsim xrt: $fs_open nets open after post-route phys_opt; incremental route_design"
  route_design
}
