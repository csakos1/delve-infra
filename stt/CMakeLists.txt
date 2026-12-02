# delve-stt (D-66): built against a whisper.cpp checkout at the commit in WHISPER_COMMIT,
# CPU only, statically linked - one file to install, nothing else from whisper.cpp.
#
#   cmake -S stt -B ~/src/delve-stt-build -DWHISPER_DIR=$HOME/src/whisper.cpp
#   cmake --build ~/src/delve-stt-build -j --target delve-stt
cmake_minimum_required(VERSION 3.16)
project(delve-stt LANGUAGES C CXX)

set(WHISPER_DIR "" CACHE PATH "a whisper.cpp checkout (the commit in stt/WHISPER_COMMIT)")
if(NOT EXISTS "${WHISPER_DIR}/include/parakeet.h")
    message(FATAL_ERROR "WHISPER_DIR must be a whisper.cpp checkout with libparakeet, got '${WHISPER_DIR}'")
endif()

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "" FORCE)
endif()

# whisper.cpp as a part of this build: no GPU, static, only what delve-stt links
set(GGML_CUDA OFF CACHE BOOL "" FORCE)
set(BUILD_SHARED_LIBS OFF CACHE BOOL "" FORCE)
set(WHISPER_BUILD_EXAMPLES ON CACHE BOOL "" FORCE)   # the `common` library: audio decoding
set(WHISPER_BUILD_TESTS OFF CACHE BOOL "" FORCE)
set(WHISPER_BUILD_SERVER OFF CACHE BOOL "" FORCE)
set(WHISPER_SDL2 OFF CACHE BOOL "" FORCE)
set(WHISPER_CURL OFF CACHE BOOL "" FORCE)
add_subdirectory("${WHISPER_DIR}" whisper.cpp EXCLUDE_FROM_ALL)

find_package(Threads REQUIRED)
add_executable(delve-stt delve-stt.cpp)
target_compile_features(delve-stt PRIVATE cxx_std_17)
target_include_directories(delve-stt PRIVATE "${WHISPER_DIR}/examples")
target_link_libraries(delve-stt PRIVATE parakeet common json_cpp Threads::Threads)

# tests/test_delve_stt.py: the same program with a stand-in for the model (no download)
option(DELVE_STT_TEST "also build delve-stt-fake for tests/test_delve_stt.py" OFF)
if(DELVE_STT_TEST)
    add_executable(delve-stt-fake delve-stt.cpp fake_parakeet.cpp)
    target_compile_features(delve-stt-fake PRIVATE cxx_std_17)
    target_include_directories(delve-stt-fake PRIVATE "${WHISPER_DIR}/examples" "${WHISPER_DIR}/include")
    target_link_libraries(delve-stt-fake PRIVATE common json_cpp ggml Threads::Threads)
endif()
