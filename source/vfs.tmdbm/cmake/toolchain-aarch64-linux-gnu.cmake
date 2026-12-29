# Cross toolchain for LibreELEC / Linux ARM 64-bit (aarch64).
# Target: ARMv8-A, EABI, glibc, little-endian (aarch64-linux-gnu).
#
# Needs the Arm GNU Toolchain "aarch64-none-linux-gnu" (mingw-w64 or Linux host),
# e.g. arm-gnu-toolchain-13.2.rel1-mingw-w64-i686-aarch64-none-linux-gnu.
# Usage (from the source root):
#   cmake -S . -B build-arm64-linux -G Ninja -DCMAKE_BUILD_TYPE=Release \
#     -DCMAKE_MAKE_PROGRAM=toolchain/mingw64/bin/ninja.exe \
#     -DCMAKE_TOOLCHAIN_FILE=cmake/toolchain-aarch64-linux-gnu.cmake \
#     -DARM_TOOLCHAIN_ROOT=toolchain/aarch64-linux-gnu
#   cmake --build build-arm64-linux --config Release

set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_SYSTEM_PROCESSOR aarch64)

if(NOT DEFINED ARM_TOOLCHAIN_ROOT)
  set(ARM_TOOLCHAIN_ROOT "$ENV{ARM_TOOLCHAIN_ROOT}")
endif()

if(CMAKE_HOST_WIN32)
  set(_arm_exe ".exe")
else()
  set(_arm_exe "")
endif()

if(ARM_TOOLCHAIN_ROOT)
  set(CMAKE_C_COMPILER "${ARM_TOOLCHAIN_ROOT}/bin/aarch64-none-linux-gnu-gcc${_arm_exe}")
  set(CMAKE_CXX_COMPILER "${ARM_TOOLCHAIN_ROOT}/bin/aarch64-none-linux-gnu-g++${_arm_exe}")
else()
  set(CMAKE_C_COMPILER "aarch64-none-linux-gnu-gcc${_arm_exe}")
  set(CMAKE_CXX_COMPILER "aarch64-none-linux-gnu-g++${_arm_exe}")
endif()

# Generic ARMv8-A: runs on every 64-bit ARM SoC (Cortex-A53/A55/A72/...).
set(ARM_LINUX_FLAGS "-march=armv8-a -mtune=cortex-a53 -fPIC")
set(CMAKE_C_FLAGS_INIT "${ARM_LINUX_FLAGS}")
set(CMAKE_CXX_FLAGS_INIT "${ARM_LINUX_FLAGS}")

set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)
