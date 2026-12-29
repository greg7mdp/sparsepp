#[===================================================================[
    sparsepp library by Gregory Popovitch

    Header only, works with C++98 and later. CMake projects that wish
    to use this library may do something like :

    include(FetchContent)
    FetchContent_Declare(
        sparsepp
        GIT_REPOSITORY https://github.com/greg7mdp/sparsepp.git
        GIT_TAG        master # adjust tag/branch/commit as needed
    )
    FetchContent_MakeAvailable(sparsepp)

    ...
    target_link_libraries (my_target PRIVATE sparsepp::sparsepp)

#]===================================================================]

cmake_minimum_required(VERSION 3.13)

# Deliberately no CMAKE_CXX_STANDARD default: sparsepp does not require C++11,
# so use the compiler's default, or whatever the user/preset asks for.

if(NOT DEFINED SPP_MASTER_PROJECT)
    set(SPP_MASTER_PROJECT OFF)
    if(CMAKE_CURRENT_SOURCE_DIR STREQUAL CMAKE_SOURCE_DIR)
        set(SPP_MASTER_PROJECT ON)
    endif()
endif()

project(sparsepp VERSION 1.22 LANGUAGES CXX)

## ----------------------------- options -----------------------------
option(SPP_INSTALL          "Enable installation"                    ${SPP_MASTER_PROJECT})
option(SPP_BUILD_TESTS      "Whether or not to build the tests"      ${SPP_MASTER_PROJECT})
option(SPP_BUILD_EXAMPLES   "Whether or not to build the examples"   ${SPP_MASTER_PROJECT})
option(SPP_BUILD_BENCHMARKS "Whether or not to build the benchmarks" ${SPP_MASTER_PROJECT})

## ----------------------------- library -----------------------------
add_library(${PROJECT_NAME} INTERFACE)
add_library(${PROJECT_NAME}::${PROJECT_NAME} ALIAS ${PROJECT_NAME})

target_include_directories(
     ${PROJECT_NAME} INTERFACE
     $<BUILD_INTERFACE:${PROJECT_SOURCE_DIR}>
     $<INSTALL_INTERFACE:include>)

if(SPP_INSTALL)
    include(GNUInstallDirs)
    include(CMakePackageConfigHelpers)

    install(
        DIRECTORY ${PROJECT_SOURCE_DIR}/sparsepp/
        DESTINATION ${CMAKE_INSTALL_INCLUDEDIR}/sparsepp)

    install(TARGETS ${PROJECT_NAME}
            EXPORT ${PROJECT_NAME}-targets)

    install(EXPORT ${PROJECT_NAME}-targets
            FILE ${PROJECT_NAME}Config.cmake
            NAMESPACE ${PROJECT_NAME}::
            DESTINATION ${CMAKE_INSTALL_DATADIR}/cmake/${PROJECT_NAME})

    # header only: the version does not depend on the architecture
    if(CMAKE_VERSION VERSION_GREATER_EQUAL 3.14)
        set(_spp_arch_independent ARCH_INDEPENDENT)
    endif()
    write_basic_package_version_file(
        ${CMAKE_CURRENT_BINARY_DIR}/${PROJECT_NAME}ConfigVersion.cmake
        COMPATIBILITY SameMajorVersion
        ${_spp_arch_independent})

    install(FILES
            ${CMAKE_CURRENT_BINARY_DIR}/${PROJECT_NAME}ConfigVersion.cmake
            DESTINATION ${CMAKE_INSTALL_DATADIR}/cmake/${PROJECT_NAME})

    export(TARGETS ${PROJECT_NAME}
           NAMESPACE ${PROJECT_NAME}::
           FILE "${CMAKE_CURRENT_BINARY_DIR}/${PROJECT_NAME}-targets.cmake")
endif()

## ------------------------- building tests and examples -------------
if(NOT (SPP_BUILD_TESTS OR SPP_BUILD_EXAMPLES OR SPP_BUILD_BENCHMARKS))
    return()
endif()

# Some tests, the examples and the benchmarks use C++11 features (auto,
# <chrono>, variadic templates, ...). Only build those when compiling for
# C++11 or later.
set(_spp_std "${CMAKE_CXX_STANDARD}")
if(NOT _spp_std)
    set(_spp_std "${CMAKE_CXX_STANDARD_DEFAULT}")
endif()
if(_spp_std STREQUAL "98")
    set(SPP_HAS_CXX11 OFF)
else()
    set(SPP_HAS_CXX11 ON)
endif()
message(STATUS "sparsepp: C++ standard '${_spp_std}', C++11 targets: ${SPP_HAS_CXX11}")

if(MSVC)
    add_compile_definitions(_CRT_SECURE_NO_WARNINGS)
else()
    add_compile_options("$<$<COMPILE_LANGUAGE:CXX>:-Wall;-Wextra>")
endif()

# spp_memory.h needs these to query the process memory usage
set(SPP_MEMORY_LIBS)
if(WIN32)
    set(SPP_MEMORY_LIBS psapi)
elseif(CMAKE_SYSTEM_NAME STREQUAL "FreeBSD")
    set(SPP_MEMORY_LIBS kvm)
endif()

function(spp_executable name src)
    add_executable(${name} ${src})
    target_link_libraries(${name} PRIVATE ${PROJECT_NAME}::${PROJECT_NAME} ${ARGN})
endfunction()

if(SPP_BUILD_TESTS)
    enable_testing()

    spp_executable(spp_test tests/spp_test.cc)
    add_test(NAME spp_test COMMAND spp_test)

    # spp must be usable with relative includes only, without an include path
    add_executable(spp_relative_include_test tests/spp_relative_include_test.cc)
    add_test(NAME spp_relative_include_test COMMAND spp_relative_include_test)

    spp_executable(spp_exception_test tests/spp_exception_test.cc)
    add_test(NAME spp_exception_test COMMAND spp_exception_test)

    # every insert reallocates its group: also checks failures while relocating
    spp_executable(spp_exception_test_alloc1 tests/spp_exception_test.cc)
    target_compile_definitions(spp_exception_test_alloc1 PRIVATE SPP_ALLOC_SZ=1)
    add_test(NAME spp_exception_test_alloc1 COMMAND spp_exception_test_alloc1)

    if(SPP_HAS_CXX11)
        spp_executable(spp_alloc_test tests/spp_alloc_test.cc ${SPP_MEMORY_LIBS})
        add_test(NAME spp_alloc_test COMMAND spp_alloc_test)
    endif()
endif()

if(SPP_BUILD_EXAMPLES)
    spp_executable(ex_serialize_stream examples/serialize_stream.cc)

    if(SPP_HAS_CXX11)
        foreach(ex emplace hash_std insert_rvalue movable piecewise
                   serialize_file serialize_large)
            spp_executable(ex_${ex} examples/${ex}.cc)
        endforeach()
    endif()
endif()

if(SPP_BUILD_BENCHMARKS AND SPP_HAS_CXX11)
    spp_executable(perftest1 tests/perftest1.cc ${SPP_MEMORY_LIBS})
endif()
