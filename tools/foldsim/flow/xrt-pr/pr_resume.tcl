# pr_resume.tcl DCP HOOK...: FOLDSCOUT_PR's XRT flow (pr_build.sh --from route): v++ registers its Vivado step hooks
# (--vivado.prop run.impl_1.STEPS.<S>.TCL.PRE/POST) only when it creates the project, on a fresh link; a resumed link
# (--from_step) keeps the project's registrations, which may lack a step's hook (a project made before it existed).
# This applies such hooks to the resumed step's input checkpoint in place: open DCP, source each HOOK, write DCP back.
# Hooks must be idempotent.
set dcp [lindex $argv 0]
open_checkpoint $dcp
foreach h [lrange $argv 1 end] { puts "FOLDSCOUT_PR resume: source $h"; source $h }
write_checkpoint -force $dcp
