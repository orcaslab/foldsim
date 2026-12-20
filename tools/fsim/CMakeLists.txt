# fsim: a cycle-based RTL simulation engine on the CPU backend (docs/fsim.md),
# installed beside foldsim: bin/fsim and its port-header generator, and the
# runtime a harness compiles against (share/fsim/include, share/fsim/src).
configure_file(fsim.py ${CMAKE_BINARY_DIR}/bin/fsim COPYONLY)
configure_file(fsim_ports.py ${CMAKE_BINARY_DIR}/bin/fsim_ports.py COPYONLY)
configure_file(runtime/fsim_model.h ${CMAKE_BINARY_DIR}/share/fsim/include/fsim_model.h COPYONLY)
configure_file(runtime/fsim_runtime.cpp ${CMAKE_BINARY_DIR}/share/fsim/src/fsim_runtime.cpp COPYONLY)
configure_file(runtime/fsim_checks.h ${CMAKE_BINARY_DIR}/share/fsim/include/fsim_checks.h COPYONLY)
install(PROGRAMS fsim.py DESTINATION bin RENAME fsim)
install(PROGRAMS fsim_ports.py DESTINATION bin)
install(FILES runtime/fsim_model.h runtime/fsim_checks.h DESTINATION share/fsim/include)
install(FILES runtime/fsim_runtime.cpp DESTINATION share/fsim/src)
