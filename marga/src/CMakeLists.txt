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

set (CMAKE_C_FLAGS "-O3 -g -Wall -Werror -std=c11")
set (CMAKE_CXX_FLAGS "-O3 -g -Wall -Werror -std=c++17")

# # For debugging only
# set (CMAKE_C_FLAGS "-O0 -g -Wall -std=c11")
# set (CMAKE_CXX_FLAGS "-O0 -g -Wall -std=c++17")

set(SERVER_PATH "../../server/src")
set(SERVER_SRC	${SERVER_PATH}/hardware.cpp
		${SERVER_PATH}/iface.cpp
		${SERVER_PATH}/mpack/mpack.c)

# Force single-threaded Verilator to avoid a runtime abort when the
# Verilator model's build-time thread count doesn't match the
# VerilatedContext runtime default (which varies between Verilator
# versions / environments). The sim is small so threading is not
# useful here anyway.
set(VERILATOR_THREADS "1" CACHE STRING "Number of Verilator simulation threads")

add_compile_definitions(VERILATOR_BUILD)

add_executable(marga_sim marga_sim_main.cpp marga_model.cpp ${SERVER_SRC})
target_include_directories(marga_sim PRIVATE ${SERVER_PATH} "./")

# TODO Verilator CFLAGS

verilate(marga_sim
	INCLUDE_DIRS "../hdl"
	VERILATOR_ARGS -Wall -Wno-UNUSED -Wno-PINCONNECTEMPTY -Wno-PINMISSING -Wno-PROCASSINIT --cc -O3 --threads ${VERILATOR_THREADS} --trace-fst --trace-depth 4
	OPT_SLOW -Wno-bitwise-instead-of-logical -Wno-unused-variable -Wno-unused-but-set-variable
	OPT_FAST -Wno-bitwise-instead-of-logical -Wno-unused-variable -Wno-unused-but-set-variable
	SOURCES ../hdl/marga_model.sv)
