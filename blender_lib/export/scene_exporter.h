// SPDX-FileCopyrightText: Chaos Software EOOD
//
// SPDX-License-Identifier: GPL-3.0-or-later

#pragma once

#include <nanobind/nanobind.h>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <memory>
#include <mutex>
#include <span>
#include <string>
#include <utility>
#include <vector>


#include "render_image.h"
#include "zmq_exporter.h"
#include "api/interop/types.h"
#include "utils/thread_manager.h"


namespace proto = VrayZmqWrapper;
namespace nb = nanobind;

namespace VRayForBlender {
	struct ExporterBase {
		virtual ~ExporterBase() = default;

		virtual void init(ZmqExporter* zmqExporter) = 0;
		virtual void renderStart(RenderPass * /*renderPass*/, nb::callable&& /*cbImageUpdated*/, bool /*imageToBlender*/) {}
		virtual void setElementPasses(const nb::list& /*passes*/) {}
		virtual void renderEnd() {}
		virtual void renderFrame() {}
		virtual void continueRenderSequence() {}
		virtual void renderSequence(const vray::AttrList<int>& /*sequences*/) {};
		virtual bool isRendering() { return false; }
		virtual bool vrsceneExportRunning() { return false; }
		virtual int  lastRenderedFrame() { return false; }
		virtual void setRenderFrame(float /*frame*/) {}
		virtual void setupCallbacks() {}
		virtual void abortRender() {}
		virtual bool imageWasUpdated() {return false;}
		virtual bool isRenderReady() {return false;}
		virtual void setRedrawEngine(uintptr_t /*engine*/) {}
	};


class SceneExporter {
public:
	static const bool EXPORT_FULL    = false;
	static const bool EXPORT_CHANGES = true;

	using TimePoint        = std::chrono::steady_clock::time_point;
	using ZmqExporterPtr   = std::unique_ptr<ZmqExporter>;
	using ExporterBasePtr  = std::unique_ptr<ExporterBase>;
	using CondWaitGroupPtr = std::unique_ptr<CondWaitGroup>;

	SceneExporter(const SceneExporter&) = delete;
	SceneExporter& operator=(const SceneExporter&) = delete;

public:
	SceneExporter();
	~SceneExporter();

public:
	void     init(ExporterBase* policy, const Interop::ExporterSettings& settings);
	void     free();

	void    renderStart(RenderPass * renderPass, nb::callable&& cbImageUpdated, bool imageToBlender) { m_policy->renderStart(renderPass, std::move(cbImageUpdated), imageToBlender); }
	void    renderEnd()                  { m_policy->renderEnd(); }
	void    restartBegin()               { m_exporter->restartBegin(); }
	void    restartEnd()                 { m_exporter->restartEnd(); }
	void    setViewportRenderElement(const std::string& name, bool rawData) { m_exporter->setViewportRenderElement(name, rawData); }
	void    renderFrame()                { m_policy->renderFrame();}
	void    continueRenderSequence()     { m_policy->continueRenderSequence(); }
	void    renderSequence				 (const vray::AttrList<int>& sequences)	{ m_policy->renderSequence(sequences);}
	bool    isRendering()                { return m_policy->isRendering(); }
	int     lastRenderedFrame()          { return m_policy->lastRenderedFrame(); }
	void    setRenderFrame(float frame)  { m_policy->setRenderFrame(frame); }

#ifdef WITH_PROFILING
	uint64_t getReceivedImagesCount()    { return m_exporter->getReceivedImagesCount(); }
#endif

	void    setupCallbacks()             { m_policy->setupCallbacks(); }
	void    abortRender()                { m_policy->abortRender(); }


	void          exportMesh(MeshDataPtr mesh, bool asyncExport);
	void          exportHair(HairDataPtr hair);
	void          exportPointCloud(PointCloudDataPtr pc, bool asyncExport);
	void          exportGaussianSplats(GaussianSplatDataPtr gs, bool asyncExport);
	void          exportSmoke(SmokeDataPtr smoke);
	void          exportInstancer(InstancerDataPtr pc);
	void          clearFrameData(float upToTime);

	void          startExport(int threadCount);
	void          finishExport(bool interactive);
	int           writeVrscene(const ExportSceneSettings& exportSettings);
	std::pair<bool, std::string> exportProxy(const ProxyExportSettings& proxySettings);
	void          startStatsCollection();
	void          endStatsCollection(bool printStats, const std::string& title);
	void          setRenderSizes(const proto::RenderSizes& sizeData);
	void          setCameraName(const std::string& cameraName);
	void          setResumableRendering(bool enabled, const std::string& outputFileName, int autosaveSeconds, bool deleteOnSuccess = false);
	void          syncView(const ViewSettings& viewSettings);
	void          openVFB();
	void          setVfbAlwaysOnTop(bool alwaysOnTop);
	void          clearScene();

	RenderImage   getImage();
	RenderImage   getRenderPassImage(const std::string& passName);
	float         getRenderProgress() const;
	void          requestRenderChannel(int channelType, const std::string& pluginInstanceName = "", int subIndex = 0);
	std::string   getMetadata(const std::string& key) const { return m_exporter->getMetadata(key); }
	std::vector<proto::PluginPropertyValueData> getPluginPropertyValues() const { return m_exporter->getPluginPropertyValues(); }
	void          setElementPasses(const nb::list& passes) { m_policy->setElementPasses(passes); }

	std::string   getEngineUpdateMessage(); // Returns status of the renderring in text
	bool          isRenderReady(); // Indicates that the final rendered image has come
	bool          imageWasUpdated(); // True when there is updated image for drawing
	void          setRedrawEngine(uintptr_t engine) { m_policy->setRedrawEngine(engine); } // Blender RenderEngine to tag for redraw on new images, 0 for none
	bool          vrsceneExportRunning();
	std::pair<bool, std::string> getVrsceneExportResult() const; // Valid once vrsceneExportRunning() is false

	ZmqExporter*  getPluginExporter() { return m_exporter.get(); };

	void          setRenderStoppedCallback(nb::callable&& cbRenderStopped);
	void          setImageReadyCallback(nb::callable&& cbImageReady);

	/// Sample a texture plugin over [0,1)^2 UV space on the server. cbSampled receives a
	/// float32 (height, width, 4) ndarray, or None on failure. Invoked on the ZMQ thread.
	void          sampleTexture(const std::string& pluginName, int width, int height, nb::callable&& cbSampled);

	/// Load a .vrscene into this renderer server-side. Asynchronous and unacknowledged.
	void          loadScene(const std::string& fileName) { m_exporter->loadScene(fileName); }

protected:
	ExporterBasePtr          m_policy;
	ZmqExporterPtr           m_exporter;  ///< Pointer to the actual plugin exporter
	ExporterSettings         m_settings; ///< Holder for all settings that affect way of export

	CondWaitGroupPtr         m_wg;
	std::optional<TimePoint> m_tmStartExport;  // Used for the time-to-first-image metric
	ThreadManager::Ptr       m_threadManager;
	bool                     m_rendererStarted = false;

	std::mutex               engineUpdateMsgMtx;
	std::string              engineUpdateMessage;

	/// Held here rather than captured in the callback installed on ZmqExporter, which renderEnd()
	/// resets with the GIL released. Cleared under an explicit GIL acquire in free().
	nb::callable             m_imageReadyCallback;

	/// Held for the same reason. The ZMQ poller also COPIES the stored std::function before
	/// invoking it, so capturing only 'this' keeps that copy free of refcount work.
	nb::callable             m_textureSampledCallback;

	// Asset data handed to async export tasks, which holds Python refs. A worker cannot release
	// the data without taking the GIL, and the main thread only yields the GIL every
	// sys.getswitchinterval() while it churns through the export, so the worker idles there
	// instead of picking up the next job. Workers move the data here instead - moving a
	// shared_ptr only transfers the pointer, so it needs no GIL - and the next export call or
	// finishExport() drops the whole batch under a single acquire.
	std::mutex               m_pendingRefsMtx;
	std::vector<std::shared_ptr<void>> m_pendingRefs;

	/// Hand asset data over to be dropped later. Callable without the GIL.
	void                     queuePendingRef(std::shared_ptr<void>&& data);

	/// Drop every queued Python ref, taking the GIL once for the whole batch.
	void                     drainPendingRefs();

	/// Run an export job on asset data that holds Python refs: on a worker thread when asyncExport
	/// is set, otherwise right away. The job is timed as 'timerName' (with " sync" appended when it
	/// runs right away). An async job hands its data to queuePendingRef() once it is done, and
	/// each call first drops the data queued so far.
	template <class Data, class Job>
	void                     runExportJob(const char* timerName, std::shared_ptr<Data> data, bool asyncExport, Job job);

	std::atomic_bool         m_vrsceneExportInProgress = false; // Waiting for response to a requested .vrscene export operation
	std::atomic_bool         m_proxyExportInProgress = false;   // Waiting for response to a requested .vrmesh export operation
	bool                     m_lastVrsceneExportResult = false;
	std::string              m_lastVrsceneExportMessage;

	std::mutex               m_proxyExportWaitMtx;
	std::condition_variable  m_proxyExportCv;
	bool                     m_lastProxyExportResult = false;
	std::string              m_lastProxyExportMessage;
};

}


