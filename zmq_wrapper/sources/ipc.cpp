// SPDX-FileCopyrightText: Chaos Software EOOD
//
// SPDX-License-Identifier: GPL-3.0-or-later

#include "ipc.h"
#include "vassert.h"
#include <thread>
#include <chrono>
#include <mutex>
#include <set>
#include <utility>

#include "boost/date_time/posix_time/posix_time.hpp"
#include <boost/interprocess/sync/scoped_lock.hpp>

namespace ipc = boost::interprocess;

namespace VrayZmqWrapper {

// Kept short on purpose, macOS limits shared memory names to 31 chars.
const std::string MAPPING_BASE_NAME = "db";
const std::string LOCK_BASE_NAME = "l";

#ifndef _WIN32
namespace {
	// Registry of shared-memory objects created by SharedMemoryWriter::create() in this process and
	// not yet destroyed, keyed by (id, name). removeAllWriters() uses it to unlink everything on an
	// abnormal exit() where ~SharedMemoryWriter would not run. UNIX-only (Windows shm is
	// kernel-lifetime, so nothing to unlink).
	std::mutex& activeWritersMutex() {
		static std::mutex mutex;
		return mutex;
	}

	std::set<std::pair<std::string, std::string>>& activeWriters() {
		static std::set<std::pair<std::string, std::string>> writers;
		return writers;
	}
}
#endif


SharedMemoryBase::SharedMemoryBase(const std::string& id, const std::string& name) :
	m_id (id),
	m_name(name),
	m_lock(std::make_unique<NamedLock>(ipc::open_or_create, createUniqueName(LOCK_BASE_NAME).c_str()))
{
	// A new named_mutex starts unlocked, so there is nothing to unlock here. An existing one may
	// be held by a peer, and on POSIX an extra unlock() raises the semaphore count above 1.
}


bool SharedMemoryBase::isValid() const {
	ipc::scoped_lock lock(*m_lock);
	return m_shm && m_region;
}


std::string SharedMemoryBase::getLastError() const{
	return m_lastError;
}


size_t SharedMemoryBase::getPayloadSize() const {
	ipc::scoped_lock lock(*m_lock);
	return getPayload().size;
}


SharedMemoryBase::Payload& SharedMemoryBase::getPayload() const {
	return *static_cast<Payload*>(m_region->get_address());
}


std::string SharedMemoryBase::makeUniqueName(const std::string& id, const std::string& name, const std::string& objName) {
	return std::string("vray-zmq-") + id + "-" + name + "-" + objName;
}


std::string SharedMemoryBase::createUniqueName(const std::string& objName) const {
	return makeUniqueName(m_id, m_name, objName);
}


////////////////////////////////////////////
// SharedMemoryWriter
////////////////////////////////////////////

SharedMemoryWriter::SharedMemoryWriter(const std::string& id, const std::string& name, bool clearSharedObjects) :
	SharedMemoryBase(id, name), m_clearSharedObjects(clearSharedObjects)
{
}

SharedMemoryWriter::~SharedMemoryWriter() {
	if (!m_clearSharedObjects) {
		return;
	}

#ifndef _WIN32
	{
		// First delete the shared memory object.
		ipc::scoped_lock lock(*m_lock);
		SharedMem::remove(createUniqueName(MAPPING_BASE_NAME).c_str());
	}
#endif
	// Clean up m_lock as well. On Windows it is a file in %PROGRAMDATA%\boost_interprocess.
	NamedLock::remove(createUniqueName(LOCK_BASE_NAME).c_str());

#ifndef _WIN32
	{
		std::lock_guard<std::mutex> lock(activeWritersMutex());
		activeWriters().erase({m_id, m_name});
	}
#endif
}

void SharedMemoryWriter::remove(const std::string& id, const std::string& name) {
	// Creating a dummy SharedMemoryWriter which will go through the destructor
	// and clean up and left-over shared files.
	SharedMemoryWriter tempWriterDeleter(id, name);
}


void SharedMemoryWriter::removeAllWriters() {
#ifndef _WIN32
	std::set<std::pair<std::string, std::string>> snapshot;
	{
		std::lock_guard<std::mutex> g(activeWritersMutex());
		snapshot = activeWriters();
	}

	for (const auto& entry : snapshot) {
		SharedMem::remove(makeUniqueName(entry.first, entry.second, MAPPING_BASE_NAME).c_str());
		NamedLock::remove(makeUniqueName(entry.first, entry.second, LOCK_BASE_NAME).c_str());
	}
#endif
}

bool SharedMemoryWriter::create(SizeType size, const void* initialData /* =nullptr */) {

	SharedMemPtr    shm;
	MappedRegionPtr region;

	// Acquire the lock so that the creation of the mapping and the initialization of the
	// payload data could be seen as atomic by the reader.
	ipc::scoped_lock lock(*m_lock);
	const std::string mappingName = createUniqueName(MAPPING_BASE_NAME);

	try {
		const SizeType blockSize = size + sizeof(SizeType);
#ifdef USE_WIN_SHARED_MEM
		shm    = std::make_unique<SharedMem>(ipc::create_only, mappingName.c_str(), ipc::read_write, blockSize);
#else
		// On Unix system we have to manually clean up the writers, so if the server crashes it's possible
		// that the shared file is still there so we use open_or_create.
		shm    = std::make_unique<SharedMem>(ipc::open_or_create, mappingName.c_str(), ipc::read_write);
		shm->truncate(blockSize);
#endif
		region = std::make_unique<MappedRegion>(*shm, ipc::read_write);
	}
	catch (const ipc::interprocess_exception& e) {
		m_lastError = std::string(e.what()) + " " + mappingName;
		return false;
	}

	m_shm    = std::move(shm);
	m_region = std::move(region);

	// Initialize the payload
	getPayload().size = size;

	if (nullptr != initialData) {
		writeImpl(initialData);
	}

#ifndef _WIN32
	// Track this object so removeAllWriters() can unlink it if we exit abnormally before ~dtor runs.
	// Only writers that clear on destroy are tracked, so a writer that deliberately keeps its
	// shared object alive is not unlinked by removeAllWriters().
	if (m_clearSharedObjects) {
		std::lock_guard<std::mutex> g(activeWritersMutex());
		activeWriters().insert({m_id, m_name});
	}
#endif

	return true;
}


void SharedMemoryWriter::write(const void* data) {
	// Wait until the lock becomes available. A reader should not hold the lock for extended periods.
	ipc::scoped_lock lock(*m_lock);
	writeImpl(data);
}


void SharedMemoryWriter::write(const std::vector<Buffer> buffers) {
	// Wait until the lock becomes available. A reader should not hold the lock for extended periods.
	ipc::scoped_lock lock(*m_lock);

	auto& block = getPayload();
	auto writePtr = block.data;

#ifdef VASSERT_ENABLED
	size_t totalSize = 0;
	for (const auto& buf : buffers) { totalSize += buf.size; }
	vassert(totalSize <= block.size && "Scatter/gather write exceeds shared memory capacity");
#endif

	for( const auto& buf : buffers) {
		::memcpy(writePtr, buf.data, buf.size);
		writePtr += buf.size;
	}
}


void SharedMemoryWriter::writeImpl(const void* data) {
	auto& block = getPayload();
	::memcpy(block.data, data, block.size);
}


////////////////////////////////////////////
// SharedMemoryReader
////////////////////////////////////////////


SharedMemoryReader::SharedMemoryReader(const std::string& id, const std::string& name) :
	SharedMemoryBase(id, name)
{
}


bool SharedMemoryReader::open(std::chrono::milliseconds timeout) {

	using namespace std::chrono_literals;
	using Clock = std::chrono::steady_clock;

	const auto deadline = Clock::now() + timeout;

	while(Clock::now() < deadline) {
		SharedMemPtr    shm;
		MappedRegionPtr region;

		try {
			const std::string mappingName = createUniqueName(MAPPING_BASE_NAME);
			shm    = std::make_unique<SharedMem>(ipc::open_only, mappingName.c_str(), ipc::read_only);
			region = std::make_unique<MappedRegion>(*shm, ipc::read_only);
		}
		catch(const ipc::interprocess_exception& e) {
			// The shared memory still not created. Try again in a while.
			std::this_thread::sleep_for(1ms);
			m_lastError = e.what();
			continue;
		}

		m_shm    = std::move(shm);
		m_region = std::move(region);

		return true;
	}

	return false;
}


bool SharedMemoryReader::read(std::chrono::milliseconds timeout, void* data) {
	namespace pt = boost::posix_time;

	const auto deadline = pt::second_clock::universal_time() + pt::milliseconds(timeout.count());

	ipc::scoped_lock lock(*m_lock, deadline);

	if (lock) {
		auto& block  = getPayload();
		::memcpy(data, block.data, block.size);
		return true;
	}

	return false;
}


////////////////////////////////////////////
// ImageReader
////////////////////////////////////////////

size_t ImageReader::ImageFormat::imageSize() const {
	return width * height * sizeof(float) * 4;
}


bool ImageReader::ImageBuffer::hasData() const {
	return (width != 0) && (height != 0) && (data != nullptr);
}


ImageReader::ImageReader(const std::string& id, const std::string& name) :
	SharedMemoryReader(id, name)
{
}


ImageReader::ImageBuffer ImageReader::read(std::chrono::milliseconds timeout, const ImageBuffer& buffer) {
	namespace pt = boost::posix_time;

	const auto deadline = pt::second_clock::universal_time() + pt::milliseconds(timeout.count());

	ipc::scoped_lock lock(*m_lock, deadline);

	if (lock) {
		auto& block  = getPayload();
		const ImageLayout& img = *reinterpret_cast<ImageLayout*>(block.data);

		// NOTE: The shared buffer may be larger that the actual data
		const size_t size = img.imageSize();

		if ((img.width == buffer.width) && (img.height == buffer.height)) {
			// The image data has the same dimensions as the buffer, copy to the buffer.
			::memcpy(buffer.data, img.data, size);
			return buffer;
		}

		// The image data format differs from that of the buffer. Allocate a new buffer.
		auto data = std::make_unique<char[]>(size);
		::memcpy(data.get(), img.data, size);

		return ImageBuffer{img.width, img.height, data.release()};
	}

	return ImageBuffer();
}

};  // end VrayZmqWrapper namespace