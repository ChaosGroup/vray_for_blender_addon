// SPDX-FileCopyrightText: Chaos Software EOOD
//
// SPDX-License-Identifier: GPL-3.0-or-later

#include "scene_exporter_rt.h"

#include <atomic>

namespace VRayForBlender
{


InteractiveExporter::InteractiveExporter(const ExporterSettings& settings) :
	m_settings(settings)
{
}

InteractiveExporter::~InteractiveExporter() {
	m_exporter->set_callback_on_image_ready(nullptr);
	m_exporter->set_callback_on_rt_image_updated(nullptr);
}


void InteractiveExporter::init(ZmqExporter* zmqExporter) {
	vassert(zmqExporter != nullptr);
	m_exporter = zmqExporter;
}

void InteractiveExporter::setupCallbacks()
{
	if (m_settings.exporterType == int(proto::ExporterType::VANTAGE_LIVE_LINK))
		return;
	m_exporter->set_callback_on_image_ready([this]() {
		m_imageReadyReceived = true;
	});

	m_exporter->set_callback_on_rt_image_updated([&]() {
		m_imageUpdated = true;

		// What RenderEngine.tag_redraw() does, which Cycles calls from its render thread too. Blender's main loop checks
		// the flag on every pass, so the image is drawn without waiting for the Python draw timer. Calling tag_redraw()
		// through Python would need the GIL on this thread, which also sends our messages, and would stall it whenever
		// Blender runs Python.
		std::scoped_lock lock(m_redrawEngineMutex);
		if (m_redrawEngine) {
#ifdef __cpp_lib_atomic_ref
			std::atomic_ref<int>(m_redrawEngine->flag).fetch_or(RE_ENGINE_DO_DRAW);
#else
			// The libc++ of the macOS builders has no std::atomic_ref. The compiler builtin is the same atomic OR.
			__atomic_fetch_or(&m_redrawEngine->flag, RE_ENGINE_DO_DRAW, __ATOMIC_SEQ_CST);
#endif
		}
	});
}


void InteractiveExporter::renderEnd()
{
	m_exporter->stopRendering();
}


bool InteractiveExporter::isRenderReady()
{
	if (m_imageReadyReceived) {
		// Clearing the render ready flag,
		// so the checking for image and tagging for redrawing
		// in the python render engine implementation could start
		m_imageReadyReceived = false;
		return true;
	}

	return false;
}


bool VRayForBlender::InteractiveExporter::isRendering()
{
	return m_exporter->isRendering();
}


void InteractiveExporter::setRedrawEngine(uintptr_t engine)
{
	std::scoped_lock lock(m_redrawEngineMutex);
	m_redrawEngine = reinterpret_cast<RenderEngine*>(engine);
}


bool InteractiveExporter::imageWasUpdated()
{
	if (m_imageUpdated) {
		m_imageUpdated = false;
		return true;
	}
	return false;
}

} // end namespace VRayForBlender
