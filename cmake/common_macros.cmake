# SPDX-FileCopyrightText: Chaos Software EOOD
#
# SPDX-License-Identifier: GPL-3.0-or-later


if(WIN32)
	SET(CMAKE_FIND_LIBRARY_SUFFIXES ".lib" ".dll")
endif()

option(WITH_ASAN "Enable AddressSanitizer for the ZMQ server, wrapper and Blender library (MSVC x64)" OFF)

if (WITH_ASAN)
	if (NOT CMAKE_CXX_COMPILER_ID STREQUAL "MSVC" OR NOT CMAKE_CXX_COMPILER_ARCHITECTURE_ID STREQUAL "x64")
		message(FATAL_ERROR "WITH_ASAN currently requires MSVC targeting Windows x64")
	endif()
	get_filename_component(_asan_compiler_dir "${CMAKE_CXX_COMPILER}" DIRECTORY)
	set(ASAN_RUNTIME_DLL "${_asan_compiler_dir}/clang_rt.asan_dynamic-x86_64.dll")
	if (NOT EXISTS "${ASAN_RUNTIME_DLL}")
		message(FATAL_ERROR "ASan runtime not found: ${ASAN_RUNTIME_DLL}. Install the C++ AddressSanitizer component for this MSVC toolset.")
	endif()
endif()

function(enable_asan target)
	if (NOT WITH_ASAN)
		return()
	endif()
	target_compile_options(${target} PRIVATE /fsanitize=address)
	set_target_properties(${target} PROPERTIES MSVC_DEBUG_INFORMATION_FORMAT ProgramDatabase)
	# Must match the prebuilt SDK libs.
	target_compile_definitions(${target} PRIVATE _DISABLE_VECTOR_ANNOTATION _DISABLE_STRING_ANNOTATION)
	get_target_property(_target_type ${target} TYPE)
	if (NOT _target_type STREQUAL "STATIC_LIBRARY")
		target_link_options(${target} PRIVATE /INCREMENTAL:NO)
	endif()
endfunction()

function(install_asan_runtime destination)
	if (WITH_ASAN)
		install(FILES "${ASAN_RUNTIME_DLL}" DESTINATION "${destination}")
	endif()
endfunction()

macro(use_qt _qt_root)
	if (NOT EXISTS ${_qt_root})
		message(FATAL_ERROR "Could not find QT: \"${_qt_root}\"")
	endif()

	set(QT_INCLUDES
		${_qt_root}/include
		${_qt_root}/include/QtCore
		${_qt_root}/include/QtWidgets
		${_qt_root}/include/QtGui
		${_qt_root}/include/QtWebEngineWidgets
		${_qt_root}/include/QtWebEngineCore
	)

	set(QT_LIBPATH ${_qt_root}/lib)

	include_directories(${QT_INCLUDES})
	link_directories(${QT_LIBPATH})

	# A Qt configured with -qtnamespace puts its classes in that namespace, and one configured with
	# -qtlibinfix adds the infix to its library names. The headers do not record the namespace -
	# everything that includes them has to be compiled with QT_NAMESPACE, as Qt's own CMake
	# packages do - but qmake's qconfig.pri records both. Both are empty for a plain Qt.
	set(QT_NAMESPACE "")
	set(QT_LIBINFIX "")
	if (EXISTS "${_qt_root}/mkspecs/qconfig.pri")
		file(STRINGS "${_qt_root}/mkspecs/qconfig.pri" _qt_namespace REGEX "^QT_NAMESPACE =")
		file(STRINGS "${_qt_root}/mkspecs/qconfig.pri" _qt_libinfix REGEX "^QT_LIBINFIX =")
		string(REGEX REPLACE "^QT_NAMESPACE = *" "" QT_NAMESPACE "${_qt_namespace}")
		string(REGEX REPLACE "^QT_LIBINFIX = *" "" QT_LIBINFIX "${_qt_libinfix}")
	endif()

	if (QT_NAMESPACE)
		# vraysdk.hpp forward-declares QWidget itself, in APPSDK_QT_NAMESPACE when that is defined
		# and at global scope otherwise, where it would clash with the namespaced one.
		add_compile_definitions(QT_NAMESPACE=${QT_NAMESPACE} APPSDK_QT_NAMESPACE=${QT_NAMESPACE})
	endif()

	message(STATUS "   QT namespace: \"${QT_NAMESPACE}\", library infix: \"${QT_LIBINFIX}\"")
endmacro()


# Split the debug info out of a binary that has just been installed and strip it, so the packed
# installer ships no symbols and the .debug / .dSYM stays beside it to be archived. A no-op on
# Windows, where the linker writes a separate .pdb to begin with.
#
# Call it after the install(TARGETS) that puts the binary in `destination`: install rules run in the
# order they are declared. The build tree is left alone, so a local build still debugs.
#
# Only the full build does this - it packs the installer and archives the symbols. The open-source
# build installs the binaries as linked.
function(install_split_debug_info target destination)
	if (WIN32 OR NOT FULL_BUILD)
		return()
	endif()

	if (APPLE)
		set(_style dsym)
	else()
		set(_style elf)
	endif()

	install(CODE "
		execute_process(
			COMMAND \"${CMAKE_COMMAND}\"
				\"-DBINARY=${destination}/$<TARGET_FILE_NAME:${target}>\"
				\"-DSPLIT_STYLE=${_style}\"
				\"-DOBJCOPY=${CMAKE_OBJCOPY}\"
				\"-DSTRIP=${CMAKE_STRIP}\"
				-P \"${CMAKE_SOURCE_DIR}/cmake/split_debug_info.cmake\"
			RESULT_VARIABLE _split_result
		)
		if (NOT _split_result EQUAL 0)
			message(FATAL_ERROR \"Could not split the debug info of ${target}\")
		endif()
	")
endfunction()


# QT_LIBINFIX comes from use_qt().
macro(link_with_qt)
	target_link_libraries(${PROJECT_NAME} Qt6Core${QT_LIBINFIX})
	target_link_libraries(${PROJECT_NAME} Qt6Gui${QT_LIBINFIX})
	target_link_libraries(${PROJECT_NAME} Qt6Widgets${QT_LIBINFIX})
	target_link_libraries(${PROJECT_NAME} Qt6WebChannel${QT_LIBINFIX})
	target_link_libraries(${PROJECT_NAME} Qt6WebEngineCore${QT_LIBINFIX})
	target_link_libraries(${PROJECT_NAME} Qt6WebEngineWidgets${QT_LIBINFIX})
endmacro()


# Generate moc file. Add source dependencies, so that moc file will be automatically regenerated
#	when source file changes.
# param TARGET: logical target name
# param FILE_IN: input h/cpp filespec (must be present in target SOURCES)
# param FILE_OUT_NAME: name of the output moc
# param DEFINITIONS: Additional definitions (optional)
#
function(cgr_moc)
	cmake_parse_arguments(PAR "" "MOC_COMPILER;TARGET;FILE_IN;FILE_OUT_NAME;FILE_OUT_VAR" "DEFINITIONS" ${ARGN})

	set(_moc_compiler ${PAR_MOC_COMPILER})
	if(NOT _moc_compiler)
		if (NOT MOC_COMPILER)
			message(FATAL_ERROR "cgr_moc() MOC_COMPILER is not set!")
		endif()
	endif()

	if(PAR_UNPARSED_ARGUMENTS)
		message(FATAL_ERROR "cgr_moc() invalid arguments: ${PAR_UNPARSED_ARGUMENTS}")
	endif()

	# Unix Makefiles generator will not automagically create the output dir needed
	# by the custom command, so do it manually
	set(FILE_OUT_DIR ${CMAKE_CURRENT_BINARY_DIR}/moc_output)
	file(MAKE_DIRECTORY ${FILE_OUT_DIR})

	# Execute moc on file changes
	add_custom_command(
		OUTPUT ${FILE_OUT_DIR}/${PAR_FILE_OUT_NAME}
		COMMAND ${_moc_compiler} ${PAR_DEFINITIONS} -o${FILE_OUT_DIR}/${PAR_FILE_OUT_NAME} ${PAR_FILE_IN}
		DEPENDS	${PAR_FILE_IN}
		COMMENT	"Using ${_moc_compiler} to compile ${PAR_FILE_IN} to ${PAR_FILE_OUT_NAME}"
		VERBATIM
	)

	# Add dependency
	set_source_files_properties(${PAR_FILE_IN} PROPERTIES OBJECT_DEPENDS ${FILE_OUT_DIR}/${PAR_FILE_OUT_NAME})

	# For target to find output moc files
	target_include_directories(${PAR_TARGET} PRIVATE ${FILE_OUT_DIR})
endfunction()

# Generate moc file. Add source dependencies, so that moc file will be automatically regenerated
#	when source file changes.
# param TARGET: logical target name
# param FILE_IN: input qrc filespec (must be present in target SOURCES)
# param FILE_OUT_NAME: name of the output resource
# param FILE_OUT_VAR: declares the name of a variable that will receive the
#    full path to the generated file to be added to SOURCES
# param DEFINITIONS: Additional definitions (optional)
function(cgr_rcc)
	cmake_parse_arguments(PAR "" "RCC_COMPILER;TARGET;FILE_IN;FILE_OUT_NAME;FILE_OUT_VAR" "DEFINITIONS;DEPENDENT_FILES" ${ARGN})

	set(_rcc_compiler ${PAR_RCC_COMPILER})
	if(NOT _rcc_compiler)
		if (NOT RCC_COMPILER)
			message(FATAL_ERROR "cgr_rcc() RCC_COMPILER is not set!")
		endif()
	endif()

	if(PAR_UNPARSED_ARGUMENTS)
		message(FATAL_ERROR "cgr_rcc() invalid arguments: ${PAR_UNPARSED_ARGUMENTS}")
	endif()

	# Unix Makefiles generator will not automagically create the output dir needed
	# by the custom command, so do it manually
	set(FILE_OUT_DIR ${CMAKE_CURRENT_BINARY_DIR}/rcc_output)
	file(MAKE_DIRECTORY ${FILE_OUT_DIR})

	# Execute rcc on file changes
	add_custom_command(
		OUTPUT ${FILE_OUT_DIR}/${PAR_FILE_OUT_NAME}
		COMMAND ${_rcc_compiler} ${PAR_DEFINITIONS}  ${PAR_FILE_IN} -o ${FILE_OUT_DIR}/${PAR_FILE_OUT_NAME}
		DEPENDS	${PAR_FILE_IN} ${PAR_DEPENDENT_FILES}
		COMMENT	"Using ${_rcc_compiler} to compile ${PAR_FILE_IN} to ${PAR_FILE_OUT_NAME}"
		WORKING_DIRECTORY ${CMAKE_BINARY_DIR}
		VERBATIM
	)

	set_source_files_properties(${FILE_OUT_DIR}/${PAR_FILE_OUT_NAME} GENERATED)

	# Add dependency
	set_source_files_properties(${PAR_FILE_IN} PROPERTIES OBJECT_DEPENDS ${FILE_OUT_DIR}/${PAR_FILE_OUT_NAME})
	set(${PAR_FILE_OUT_VAR} "${FILE_OUT_DIR}/${PAR_FILE_OUT_NAME}" PARENT_SCOPE)

endfunction()


macro(use_vray_appsdk _appsdk_root)
	if(NOT EXISTS ${_appsdk_root})
		message(FATAL_ERROR "V-Ray AppSDK root (\"${_appsdk_root}\") doesn't exist!")
	endif()

	find_library(VRAY_APPSDK_LIB
		NAMES VRaySDKLibrary
		PATHS ${_appsdk_root}/bin ${_appsdk_root}/lib
	)

	if(NOT VRAY_APPSDK_LIB)
		message(FATAL_ERROR "V-Ray AppSDK libraries are not found! Check APPSDK_PATH variable (current search path ${_appsdk_root}/bin)")
	endif()

	add_definitions(-DVRAY_SDK_INTEROPERABILITY)

	include_directories(${_appsdk_root}/cpp/include)
	link_directories(${_appsdk_root}/bin)
	if (WIN32)
		link_directories(${_appsdk_root}/cpp/lib)
	endif()

endmacro()

macro(use_vraysdk _appsdk_root _sdk_root)
	include_directories(${_appsdk_root}/vraysdk/include/)

	target_link_directories(${PROJECT_NAME} PRIVATE ${ZLIB_ROOT})
	target_link_directories(${PROJECT_NAME} PRIVATE ${_appsdk_root}/vraysdk/lib)

	set(_vray_sdk_libs
		plugman_s # for PluginBase
		putils_s
		openexr_s
		vutils_s
		collaboration_common_s
		chaos_unified_login_s
		pll_s # for uuid
		vray # for valloc
	)

	if (WITH_VERAS)
		# Chaos Veras web view, shipped with the collaboration libs
		list(APPEND _vray_sdk_libs veras_submit_client_s)
	endif()

	# chaos_networking carries its version in the file name and in its C++ namespace
	# (Chaos_201, Chaos_220, ...) and that version moves with the AppSDK, so find it rather
	# than spell it out. chaos_unified_login_s is linked against it, so it is needed whether
	# or not Cosmos - which also uses it, through the galaxy client - is in the build.
	file(GLOB _chaos_networking_libs
		"${_appsdk_root}/vraysdk/lib/chaos_networking_*.lib"
		"${_appsdk_root}/vraysdk/lib/libchaos_networking_*.so*"
		"${_appsdk_root}/vraysdk/lib/libchaos_networking_*.dylib"
		"${_appsdk_root}/vraysdk/lib/libchaos_networking_*.a"
	)
	if (_chaos_networking_libs)
		list(APPEND _vray_sdk_libs ${_chaos_networking_libs})
	else()
		# Nothing matched, so this pack names it some other way - ask for the version the x64
		# packs carry by bare name and let the linker search vraysdk/lib for it, as before.
		list(APPEND _vray_sdk_libs chaos_networking_201)
	endif()

	# Cosmos: the content browser and the client that talks to the content service. The
	# service is reached over gRPC, and nothing outside Cosmos here uses gRPC, so the whole
	# gRPC link set goes with it.
	if (WITH_COSMOS)
		include_directories(${GALAXY_CONTENT_API_ROOT}/include)
		target_link_directories(${PROJECT_NAME} PRIVATE ${GALAXY_CONTENT_API_ROOT})

		list(APPEND _vray_sdk_libs
			cosmos_client_s
			galaxy_content_api_s
		)
	endif()

	target_link_libraries(${PROJECT_NAME} ${_vray_sdk_libs})

	# zlib_ng rides along with the gRPC set below when Cosmos is in; the SDK needs it either way.
	if (NOT WITH_COSMOS AND WIN32)
		target_link_libraries(${PROJECT_NAME} zlib_ng_s)
	endif()

	if (WITH_COSMOS)

		include_directories(${GRPC_ROOT}/include/)

		set(XPAK_GRPC_LIB_DIR ${GRPC_ROOT}/lib)

		# The newer GRPC packs ship CMake config packages, and by then the graph behind grpc++
		# - abseil, protobuf, upb, re2, c-ares, boringssl - is far too large to keep listing by
		# hand: 1.22 links 13 libraries, 1.76 needs 124. Take the packages where a pack ships
		# them, and keep the hand-written lists for the older ones that do not.
		if (EXISTS "${XPAK_GRPC_LIB_DIR}/cmake/grpc/gRPCConfig.cmake")
			# gRPCConfig resolves its dependencies with bare find_package() calls, so the
			# pack's cmake directory has to go on CMAKE_PREFIX_PATH rather than into these
			# calls alone. It looks up absl itself but not protobuf, whose targets its own
			# targets file references, so that one is pulled in here first.
			list(APPEND CMAKE_PREFIX_PATH "${XPAK_GRPC_LIB_DIR}/cmake")
			find_package(protobuf CONFIG REQUIRED)
			find_package(gRPC CONFIG REQUIRED)

			# grpc++ brings the rest transitively, the pack's own zlib and ws2_32 included.
			set(XPAK_GRPC_LIBS gRPC::grpc++)
		elseif (WIN32)
			set(XPAK_GRPC_LIBS
				${XPAK_GRPC_LIB_DIR}/cares.lib
				${XPAK_GRPC_LIB_DIR}/libprotobuf.lib
				${XPAK_GRPC_LIB_DIR}/libprotoc.lib
				${XPAK_GRPC_LIB_DIR}/address_sorting.lib
				${XPAK_GRPC_LIB_DIR}/gpr.lib
				${XPAK_GRPC_LIB_DIR}/grpc.lib
				${XPAK_GRPC_LIB_DIR}/grpcpp_channelz.lib
				${XPAK_GRPC_LIB_DIR}/grpc_plugin_support.lib
				${XPAK_GRPC_LIB_DIR}/grpc_unsecure.lib
				${XPAK_GRPC_LIB_DIR}/grpc++.lib
				${XPAK_GRPC_LIB_DIR}/grpc++_error_details.lib
				${XPAK_GRPC_LIB_DIR}/grpc++_reflection.lib
				${XPAK_GRPC_LIB_DIR}/grpc++_unsecure.lib
				zlib_ng_s
				ws2_32.lib
			)
		elseif(UNIX)
			if (NOT APPLE)
				set(XPAK_GRPC_LIB_DIR ${GRPC_ROOT}/lib/clang-gcc-11.2)
			endif()
			set(XPAK_GRPC_LIBS
				${XPAK_GRPC_LIB_DIR}/libcares.a
				${XPAK_GRPC_LIB_DIR}/libprotobuf.a
				${XPAK_GRPC_LIB_DIR}/libprotoc.a
				${XPAK_GRPC_LIB_DIR}/libaddress_sorting.a
				${XPAK_GRPC_LIB_DIR}/libgpr.a
				${XPAK_GRPC_LIB_DIR}/libgrpc.a
				${XPAK_GRPC_LIB_DIR}/libgrpcpp_channelz.a
				${XPAK_GRPC_LIB_DIR}/libgrpc_plugin_support.a
				${XPAK_GRPC_LIB_DIR}/libgrpc_unsecure.a
				${XPAK_GRPC_LIB_DIR}/libgrpc++.a
				${XPAK_GRPC_LIB_DIR}/libgrpc++_error_details.a
				${XPAK_GRPC_LIB_DIR}/libgrpc++_reflection.a
				${XPAK_GRPC_LIB_DIR}/libgrpc++_unsecure.a
			)
			if (APPLE)
				list(APPEND XPAK_GRPC_LIBS ${XPAK_GRPC_LIB_DIR}/libz.a)
				list(APPEND XPAK_GRPC_LIBS
					${XPAK_GRPC_LIB_DIR}/libabsl_bad_any_cast_impl.a
					${XPAK_GRPC_LIB_DIR}/libabsl_bad_optional_access.a
					${XPAK_GRPC_LIB_DIR}/libabsl_bad_variant_access.a
					${XPAK_GRPC_LIB_DIR}/libabsl_base.a
					${XPAK_GRPC_LIB_DIR}/libabsl_city.a
					${XPAK_GRPC_LIB_DIR}/libabsl_civil_time.a
					${XPAK_GRPC_LIB_DIR}/libabsl_cord.a
					${XPAK_GRPC_LIB_DIR}/libabsl_debugging_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_demangle_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_examine_stack.a
					${XPAK_GRPC_LIB_DIR}/libabsl_exponential_biased.a
					${XPAK_GRPC_LIB_DIR}/libabsl_failure_signal_handler.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_commandlineflag.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_commandlineflag_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_config.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_marshalling.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_parse.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_private_handle_accessor.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_program_name.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_reflection.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_usage.a
					${XPAK_GRPC_LIB_DIR}/libabsl_flags_usage_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_graphcycles_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_hash.a
					${XPAK_GRPC_LIB_DIR}/libabsl_hashtablez_sampler.a
					${XPAK_GRPC_LIB_DIR}/libabsl_int128.a
					${XPAK_GRPC_LIB_DIR}/libabsl_leak_check.a
					${XPAK_GRPC_LIB_DIR}/libabsl_leak_check_disable.a
					${XPAK_GRPC_LIB_DIR}/libabsl_log_severity.a
					${XPAK_GRPC_LIB_DIR}/libabsl_malloc_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_periodic_sampler.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_distributions.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_internal_distribution_test_util.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_internal_platform.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_internal_pool_urbg.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_internal_randen.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_internal_randen_hwaes.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_internal_randen_hwaes_impl.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_internal_randen_slow.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_internal_seed_material.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_seed_gen_exception.a
					${XPAK_GRPC_LIB_DIR}/libabsl_random_seed_sequences.a
					${XPAK_GRPC_LIB_DIR}/libabsl_raw_hash_set.a
					${XPAK_GRPC_LIB_DIR}/libabsl_raw_logging_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_scoped_set_env.a
					${XPAK_GRPC_LIB_DIR}/libabsl_spinlock_wait.a
					${XPAK_GRPC_LIB_DIR}/libabsl_stacktrace.a
					${XPAK_GRPC_LIB_DIR}/libabsl_status.a
					${XPAK_GRPC_LIB_DIR}/libabsl_statusor.a
					${XPAK_GRPC_LIB_DIR}/libabsl_str_format_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_strerror.a
					${XPAK_GRPC_LIB_DIR}/libabsl_strings.a
					${XPAK_GRPC_LIB_DIR}/libabsl_strings_internal.a
					${XPAK_GRPC_LIB_DIR}/libabsl_symbolize.a
					${XPAK_GRPC_LIB_DIR}/libabsl_synchronization.a
					${XPAK_GRPC_LIB_DIR}/libabsl_throw_delegate.a
					${XPAK_GRPC_LIB_DIR}/libabsl_time.a
					${XPAK_GRPC_LIB_DIR}/libabsl_time_zone.a
					${XPAK_GRPC_LIB_DIR}/libabsl_wyhash.a
					${XPAK_GRPC_LIB_DIR}/libcrypto.a
					${XPAK_GRPC_LIB_DIR}/libgrpc++_alts.a
					${XPAK_GRPC_LIB_DIR}/libre2.a
					${XPAK_GRPC_LIB_DIR}/libssl.a
					${XPAK_GRPC_LIB_DIR}/libupb.a
				)
			else() # linux
				list(APPEND XPAK_GRPC_LIBS zlib_ng_s)
			endif()
		endif()
		target_link_libraries(${PROJECT_NAME} ${XPAK_GRPC_LIBS})

	endif() # WITH_COSMOS

	if (APPLE)
		# Security is for putils, since AppSDK 7.50.
		set (SYSTEM_LIBS "-framework CoreServices" "-framework Foundation" "-framework IOKit" "-framework ApplicationServices" "-framework Cocoa" "-framework Carbon" "-framework Security")
		target_link_libraries(${PROJECT_NAME} ${SYSTEM_LIBS})
	endif()
endmacro()

macro(link_with_vray_appsdk _name)
	set(APPSDK_LIBS
		VRaySDKLibrary
	)
	target_link_libraries(${_name} ${APPSDK_LIBS})
endmacro()


# Replace slashes with forward slashes in the supplied string variable, if it is defined
macro(fix_separators _path)
	if (DEFINED ${_path})
		file(TO_CMAKE_PATH "${${_path}}" ${_path})
	endif()
endmacro()

# Limit build configurations to a selected set
macro(set_build_configurations)
	set(BUILD_TYPES Release NoOpt)
	get_property(multi_config GLOBAL PROPERTY GENERATOR_IS_MULTI_CONFIG)
	if(multi_config)
	  set(CMAKE_CONFIGURATION_TYPES "${BUILD_TYPES}" CACHE STRING "list of supported configuration types" FORCE)
	else()
	  set(CMAKE_BUILD_TYPE "Release" CACHE STRING "Build Type of the project.")
	  set_property(CACHE CMAKE_BUILD_TYPE PROPERTY STRINGS "${BUILD_TYPES}")
	  if(NOT CMAKE_BUILD_TYPE IN_LIST BUILD_TYPES)
		message(FATAL_ERROR "Invalid build type '${CMAKE_BUILD_TYPE}'. Possible values:\n ${BUILD_TYPES}")
	  endif()
	endif()

	if(WIN32)
		set(_noopt_compile_flags "/MD /Zi /Ob0 /Od")
		set(_noopt_link_flags "/DEBUG /INCREMENTAL:NO")
		if (NOT WITH_ASAN)
			string(APPEND _noopt_compile_flags " /RTC1")
			set(_noopt_link_flags "/DEBUG /INCREMENTAL")
		endif()
		set(CMAKE_C_FLAGS_NOOPT "${_noopt_compile_flags}" CACHE STRING "Flags used by the C compiler during NoOpt builds." FORCE)
		set(CMAKE_CXX_FLAGS_NOOPT "${_noopt_compile_flags}" CACHE STRING "Flags used by the C++ compiler during NoOpt builds." FORCE)
		set(CMAKE_EXE_LINKER_FLAGS_NOOPT "${_noopt_link_flags}" CACHE STRING "Flags used for linking binaries during NoOpt builds." FORCE)
		set(CMAKE_SHARED_LINKER_FLAGS_NOOPT "${_noopt_link_flags}" CACHE STRING "Flags used by the shared libraries linker during NoOpt builds." FORCE)
		set(CMAKE_MODULE_LINKER_FLAGS_NOOPT "${_noopt_link_flags}" CACHE STRING "Flags used by the module libraries linker during NoOpt builds." FORCE)
	else()
		set(CMAKE_C_FLAGS_NOOPT "-g -O0" CACHE STRING "Flags used by the C compiler during NoOpt builds." FORCE)
		set(CMAKE_CXX_FLAGS_NOOPT "-g -O0" CACHE STRING "Flags used by the C++ compiler during NoOpt builds." FORCE)
	endif()
endmacro()

function(extract_vray_version _version_major_var _version_minor_var _version_patch_var)
	set (_file_path "${CMAKE_SOURCE_DIR}/python_exporter/__init__.py")
	if(NOT EXISTS "${_file_path}")
		message(FATAL_ERROR "Exporter init file not found: ${_file_path}")
	endif()

	file(READ "${_file_path}" _file_contents)

	if(_file_contents MATCHES "\"version\"[ \t]*:[ \t]*\\(\"([0-9]+)\",[ \t]*\"([0-9]+)\",[ \t]*\"([0-9]+)\"\\)")
		set(${_version_major_var} "${CMAKE_MATCH_1}" PARENT_SCOPE)
		set(${_version_minor_var} "${CMAKE_MATCH_2}" PARENT_SCOPE)
		set(${_version_patch_var} "${CMAKE_MATCH_3}" PARENT_SCOPE)
	else()
		message(WARNING "Regex did not match any content in ${_file_path}")
	endif()
endfunction()

if (WIN32)
	# Generate folder structure for Visual Studio
	macro(GroupSources curdir ignore_prefix)
		file(GLOB children RELATIVE ${PROJECT_SOURCE_DIR}/${curdir} ${PROJECT_SOURCE_DIR}/${curdir}/*)
		foreach(child ${children})
			if(IS_DIRECTORY ${PROJECT_SOURCE_DIR}/${curdir}/${child})
				if (${child} STREQUAL ".git")
					# pass
				else()
					GroupSources(${curdir}/${child} ${ignore_prefix})
				endif()
			else()
				string(REPLACE "${ignore_prefix}/" "" rel_path ${curdir})
				string(REPLACE "/" "\\" groupname ${rel_path})
				source_group(${groupname} FILES ${PROJECT_SOURCE_DIR}/${curdir}/${child})
			endif()
		endforeach()
	endmacro()
else()
	macro(GroupSources curdir ignore_prefix)
	endmacro()
endif()
