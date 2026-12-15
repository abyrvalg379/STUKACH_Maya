cmake_minimum_required(VERSION 3.20)
project(stukachDrawOverride LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# Maya version — change for different Maya releases
set(MAYA_VERSION 2025 CACHE STRING "Maya version number")

# Single source of truth: MAYA_STUKACH/__init__.py __version__.
set(STUKACH_VERSION "0.0.0")
set(_stukach_init "${CMAKE_CURRENT_SOURCE_DIR}/../MAYA_STUKACH/__init__.py")
if(EXISTS "${_stukach_init}")
  file(STRINGS "${_stukach_init}" _stukach_ver_line REGEX "^__version__[ \t]*=")
  if(_stukach_ver_line)
    string(REGEX MATCH "\"([^\"]+)\"" _stukach_ver_match "${_stukach_ver_line}")
    if(_stukach_ver_match)
      string(REGEX REPLACE "\"" "" STUKACH_VERSION "${_stukach_ver_match}")
    endif()
  endif()
endif()
message(STATUS "STUKACH plugin version: ${STUKACH_VERSION}")

# Find Maya SDK
list(APPEND CMAKE_MODULE_PATH "${CMAKE_CURRENT_SOURCE_DIR}/cmake")
find_package(Maya REQUIRED)

# Sources
file(GLOB SOURCE_FILES "src/*.cpp" "src/*.h")

# Build as Maya plugin (.mll on Windows)
add_library(${PROJECT_NAME} SHARED ${SOURCE_FILES})
target_include_directories(${PROJECT_NAME} PRIVATE ${MAYA_INCLUDE_DIR})
target_link_libraries(${PROJECT_NAME} PRIVATE ${MAYA_LIBRARIES})
target_compile_definitions(${PROJECT_NAME} PRIVATE STUKACH_VERSION="${STUKACH_VERSION}")

# Maya plugin setup (extension, exports, defines)
MAYA_PLUGIN(${PROJECT_NAME})
