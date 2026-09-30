cmake_minimum_required(VERSION 3.10)

# Read the version from the canonical server/VERSION file so there is a
# single place to bump it.  The file contains a bare major.minor.patch
# string (e.g. "1.0.7").
file(STRINGS "${CMAKE_CURRENT_SOURCE_DIR}/../VERSION" _raw_version)
string(STRIP "${_raw_version}" _raw_version)
project(marcos_server VERSION ${_raw_version})

# Re-run CMake configure when server/VERSION changes so version.hpp stays in sync.
set_property(DIRECTORY APPEND PROPERTY
    CMAKE_CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/../VERSION")

# Generate version.hpp from the template, substituting
# PROJECT_VERSION_MAJOR / _MINOR / _PATCH.
configure_file(
    "${CMAKE_CURRENT_SOURCE_DIR}/version.hpp.in"
    "${CMAKE_CURRENT_BINARY_DIR}/version.hpp"
)
# Make the generated header findable via #include "version.hpp".
include_directories("${CMAKE_CURRENT_BINARY_DIR}")

if (${CMAKE_SYSTEM_PROCESSOR} STREQUAL armv7l)
   # Zig/Clang uses underscores in CPU names; GCC uses hyphens.
   if (CMAKE_C_COMPILER_ID MATCHES "Clang")
      set (ARM_CPU_NAME "cortex_a9")
   else()
      set (ARM_CPU_NAME "cortex-a9")
   endif()

   # compile in release mode on the ARM
   set (CMAKE_C_FLAGS "-static -O3 -mcpu=${ARM_CPU_NAME} -mtune=${ARM_CPU_NAME} -mfpu=neon -mfloat-abi=hard -Wall -Werror -std=c11")
   set (CMAKE_CXX_FLAGS "-static -O3 -mcpu=${ARM_CPU_NAME} -mtune=${ARM_CPU_NAME} -mfpu=neon -mfloat-abi=hard -Wall -Werror -std=c++17")
else()
   # compile in debug mode on the host PC for testing
   set (CMAKE_C_FLAGS "-O0 -g -Wall -Werror -std=c11")
   set (CMAKE_CXX_FLAGS "-O0 -g -Wall -Werror -std=c++17")
   # set (CMAKE_C_FLAGS "-static -O3 -Wall -std=c11")
   # set (CMAKE_CXX_FLAGS "-static -O3 -std=c++14")
endif()

set(SERVER_SRC marcos_server.cpp hardware.cpp iface.cpp mpack/mpack.c)
add_executable(marcos_server ${SERVER_SRC})
