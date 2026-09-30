# Verilator CMake for building a unified binary for simulating the
# Marga server and Zynq PS/PL system.
#
# Mostly borrowed from the Verilator CMake example file.
#
# Use it as follows:
# cd /path/to/marga
# rm -rf build && mkdir build && cd build
# cmake ../src
# make -j4
#
# This will build the marga_sim binary.

cmake_minimum_required(VERSION 3.12)
cmake_policy(SET CMP0144 NEW)
project(marga_sim)

find_package(verilator HINTS $ENV{VERILATOR_ROOT} ${VERILATOR_ROOT})
if (NOT verilator_FOUND)
  message(FATAL_ERROR "Verilator was not found. Either install it, or set the VERILATOR_ROOT environment variable")
endif()

# Prepend our defaults so anything the caller supplied via CFLAGS /
# CXXFLAGS (or `cmake -DCMAKE_C_FLAGS=...`) is preserved. Needed on
# Verilator 5.050+ where the FST tracer includes `lz4.h` and links
# against `-llz4`: the justfile passes `-I$CONDA_PREFIX/include` and
# `-L$CONDA_PREFIX/lib` for the pixi env's lz4-c, and these must not
# be trampled here.
set (CMAKE_C_FLAGS "-O3 -g -Wall -std=c11 ${CMAKE_C_FLAGS}")
set (CMAKE_CXX_FLAGS "-O3 -g -Wall -std=c++17 ${CMAKE_CXX_FLAGS}")

# # For debugging only
# set (CMAKE_C_FLAGS "-O0 -g -Wall -std=c11")
# set (CMAKE_CXX_FLAGS "-O0 -g -Wall -std=c++17")

set(SERVER_PATH "../../server/src")
set(SERVER_SRC	${SERVER_PATH}/hardware.cpp
		${SERVER_PATH}/iface.cpp
		${SERVER_PATH}/mpack/mpack.c)

# Generate version.hpp from the server's template so marga_sim (and the
# shared server sources it compiles) can #include "version.hpp".
file(STRINGS "${CMAKE_CURRENT_SOURCE_DIR}/${SERVER_PATH}/../VERSION" _raw_version)
string(STRIP "${_raw_version}" _raw_version)
# Parse major.minor.patch into the same variables the server CMakeLists uses.
string(REPLACE "." ";" _ver_parts "${_raw_version}")
list(GET _ver_parts 0 PROJECT_VERSION_MAJOR)
list(GET _ver_parts 1 PROJECT_VERSION_MINOR)
list(GET _ver_parts 2 PROJECT_VERSION_PATCH)
configure_file(
    "${CMAKE_CURRENT_SOURCE_DIR}/${SERVER_PATH}/version.hpp.in"
    "${CMAKE_CURRENT_BINARY_DIR}/version.hpp"
)

# Re-run CMake configure when server/VERSION changes so version.hpp stays in sync.
set_property(DIRECTORY APPEND PROPERTY
    CMAKE_CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/${SERVER_PATH}/../VERSION")

# Force single-threaded Verilator to avoid a runtime abort when the
# Verilator model's build-time thread count doesn't match the
# VerilatedContext runtime default (which varies between Verilator
# versions / environments). The sim is small so threading is not
# useful here anyway.
set(VERILATOR_THREADS "1" CACHE STRING "Number of Verilator simulation threads")

add_compile_definitions(VERILATOR_BUILD)

add_executable(marga_sim marga_sim_main.cpp marga_model.cpp ${SERVER_SRC})
target_include_directories(marga_sim PRIVATE ${SERVER_PATH} "./" "${CMAKE_CURRENT_BINARY_DIR}")

# Enforce -Werror only on marga's own source files. Verilator itself
# adds a handful of its runtime .cpp files (verilated.cpp,
# verilated_threads.cpp, verilated_fst_c.cpp, Vmarga_model*.cpp, ...) to
# this target through `verilate()`, and those files aren't -Werror
# clean under every Verilator/toolchain combo (e.g. -Wunused-variable
# in 5.046's verilated_fst_c.cpp, -Wbool-operation in 5.048's generated
# root). Set the flag as a per-source property so the strictness
# applies to marga_sim_main.cpp, marga_model.cpp and the shared server
# sources, without breaking on code we don't own.
set_source_files_properties(
	marga_sim_main.cpp
	marga_model.cpp
	${SERVER_SRC}
	PROPERTIES COMPILE_OPTIONS "-Werror")

# Verilator's own headers (verilated.h, verilated_funcs.h, ...) trip a
# handful of warnings under recent gcc/clang that the per-source
# -Werror above would otherwise escalate whenever one of our sources
# pulls them in via `#include "verilated.h"`. Treat the Verilator
# include dir as SYSTEM so those diagnostics are demoted for us, while
# -Werror stays fully enforced on marga's own code.
target_include_directories(marga_sim SYSTEM PRIVATE ${VERILATOR_ROOT}/include ${VERILATOR_ROOT}/include/vltstd)

# TODO Verilator CFLAGS

verilate(marga_sim
	INCLUDE_DIRS "../hdl"
	VERILATOR_ARGS -Wall -Wno-UNUSED -Wno-PINCONNECTEMPTY -Wno-PINMISSING -Wno-PROCASSINIT --cc -O3 --threads ${VERILATOR_THREADS} --trace-fst --trace-depth 4
	# OPT_SLOW / OPT_FAST are compile flags for the Verilator-generated
	# C++ (Vmarga_model*.cpp). Add `-Wno-error` as a safety net so a
	# future Verilator release that grows a new warning class we
	# haven't seen yet doesn't break our build unnecessarily — we don't
	# own that code, so escalating warnings there just costs us.
	OPT_SLOW -Wno-error -Wno-bitwise-instead-of-logical -Wno-unused-variable -Wno-unused-but-set-variable
	OPT_FAST -Wno-error -Wno-bitwise-instead-of-logical -Wno-unused-variable -Wno-unused-but-set-variable
	SOURCES ../hdl/marga_model.sv)
