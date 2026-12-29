# Cross toolchain for LibreELEC / Linux ARM 32-bit hard-float.
# Target: armv7ve (NEON + VFPv4), EABI5, glibc, hard-float.
# The same binary also runs on armv8a-libreelec-linux-gnueabihf (AArch32 on ARMv8).
#
# Needs the Arm GNU Toolchain "arm-none-linux-gnueabihf" (mingw-w64 or Linux host),
# e.g. arm-gnu-toolchain-13.2.rel1-mingw-w64-i686-arm-none-linux-gnueabihf.
# Usage (from the source root):
#   cmake -S . -B build-arm-linux -G Ninja -DCMAKE_BUILD_TYPE=Release \
#     -DCMAKE_MAKE_PROGRAM=toolchain/mingw64/bin/ninja.exe \
#     -DCMAKE_TOOLCHAIN_FILE=cmake/toolchain-armv7ve-linux-gnueabihf.cmake \
#     -DARM_TOOLCHAIN_ROOT=toolchain/arm-linux-gnueabihf
#   cmake --build build-arm-linux --config Release

set(CMAKE_SYSTEM_NAME Linux)
set(CMAKE_SYSTEM_PROCESSOR arm)

if(NOT DEFINED ARM_TOOLCHAIN_ROOT)
  set(ARM_TOOLCHAIN_ROOT "$ENV{ARM_TOOLCHAIN_ROOT}")
endif()

if(CMAKE_HOST_WIN32)
  set(_arm_exe ".exe")
else()
  set(_arm_exe "")
endif()

if(ARM_TOOLCHAIN_ROOT)
  set(CMAKE_C_COMPILER "${ARM_TOOLCHAIN_ROOT}/bin/arm-none-linux-gnueabihf-gcc${_arm_exe}")
  set(CMAKE_CXX_COMPILER "${ARM_TOOLCHAIN_ROOT}/bin/arm-none-linux-gnueabihf-g++${_arm_exe}")
else()
  set(CMAKE_C_COMPILER "arm-none-linux-gnueabihf-gcc${_arm_exe}")
  set(CMAKE_CXX_COMPILER "arm-none-linux-gnueabihf-g++${_arm_exe}")
endif()

# LibreELEC 32-bit ARM userspace: armv7ve (NEON + VFPv4), hard-float, EABI5.
set(ARM_LINUX_FLAGS "-march=armv7ve -mtune=cortex-a7 -mfpu=neon-vfpv4 -mfloat-abi=hard -fPIC")
set(CMAKE_C_FLAGS_INIT "${ARM_LINUX_FLAGS}")
set(CMAKE_CXX_FLAGS_INIT "${ARM_LINUX_FLAGS}")

set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_PACKAGE ONLY)
