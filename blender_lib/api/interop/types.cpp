// SPDX-FileCopyrightText: Chaos Software EOOD
//
// SPDX-License-Identifier: GPL-3.0-or-later

#include "types.h"
#include "conversion.hpp"

namespace VRayForBlender::Interop
{
using ExporterType = VrayZmqWrapper::ExporterType;

void ExporterSettings::setDRHosts(StrList hosts) {
	drHosts = std::move(hosts);
}

ExporterType ExporterSettings::getExporterType() const
{
	return static_cast<ExporterType>(get_exporterType());
}


MeshData::MeshData(nb::object obj) :
	name               (nb::cast<std::string>(obj.attr("name"))),
	normalsDomain      (static_cast<NormalsDomain>(static_cast<int>(nb::cast<int>(obj.attr("normalsDomain"))))),
	vertices           (fromDataArray<float[3]>(obj.attr("vertices"))),
	loops              (fromDataArray<unsigned int>(obj.attr("loops"))),
	loopTris           (fromDataArray<unsigned int[3]>(obj.attr("loopTris"))),
	loopTriPolys       (fromDataArray<unsigned int>(obj.attr("loopTriPolys"))),
	cornerEdges        (fromDataArray<int>(obj.attr("cornerEdges"))),
	edgeCreases        (maybeFromDataArray<float>  (obj.attr("edgeCreases"))),
	edgeVertices       (maybeFromDataArray<int[2]> (obj.attr("edgeVertices"))),
	vertexCreases      (maybeFromDataArray<float>  (obj.attr("vertexCreases"))),
	polyMtlIndices     (fromDataArray<unsigned int>(obj.attr("polyMtlIndices"))),
	mtlIdOffset        (nb::cast<int>(obj.attr("mtlIdOffset"))),
	normals			   (fromDataArray<float[3]>(obj.attr("normals"))),
	uvLayers           (fromUVAttrLayersArr(obj.attr("loopUVs"))),
	colorLayers        (fromAttrLayersArr(obj.attr("loopColors"))),
	options			   (nb::cast<MeshExportOptions>(obj.attr("options"))),
	ref				   (obj)
{
	const auto& subdivAttr = obj.attr("subdiv");
	subdiv.enabled = nb::cast<bool>(subdivAttr.attr("enabled"));
	if (subdiv.enabled) {
		subdiv.level = nb::cast<int>(subdivAttr.attr("level"));
		subdiv.type = nb::cast<int>(subdivAttr.attr("type"));
		subdiv.useCreases = nb::cast<bool>(subdivAttr.attr("useCreases"));
	}

	if ((normalsDomain < NormalsDomain::Face) || (NormalsDomain::Corner < normalsDomain))
	{
		throw std::runtime_error("Invalid normalsDomain value");
	}
}

HairData::HairData(nb::object obj) :
	name            (nb::cast<std::string>(obj.attr("name"))),
	type            (nb::cast<std::string>(obj.attr("type"))),
	widthsInPixels  (nb::cast<bool>(obj.attr("widthsInPixels"))),
	useHairBSpline  (nb::cast<bool>(obj.attr("useHairBSpline"))),
	points          (fromDataArray<float[3]>(obj.attr("points"))),
	pointRadii      (fromNdOrDataArray<float>(obj.attr("pointRadii"), type == "CURVES")),
	strandSegments  (fromNdArray<int>(obj.attr("strandSegments"))),
	strandOffsets   (fromDataArray<int>(obj.attr("strandOffsets"))),
	uvs             (fromNdOrDataArray<float>(obj.attr("uvs"), type == "CURVES")),
	vertColors      (fromNdArray<float>(obj.attr("vertColors"))),
	ref             (obj),
	psys            ((ParticleSystem*)(size_t)nb::cast<size_t>(obj.attr("psys"))),
	firstToExport   (nb::cast<int>(obj.attr("firstToExport"))),
	totalParticles  (nb::cast<int>(obj.attr("totalParticles"))),
	maxSteps        (nb::cast<int>(obj.attr("maxSteps"))),
	shape           (nb::cast<float>(obj.attr("shape"))),
	rootRadius      (nb::cast<float>(obj.attr("rootRadius"))),
	tipRadius       (nb::cast<float>(obj.attr("tipRadius")))
{}


PointCloudData::PointCloudData(nb::object obj) :
	name		(nb::cast<std::string>(obj.attr("name"))),
	renderType	(nb::cast<int>(obj.attr("renderType"))),
	points		(fromNdArray<float[3]>(obj.attr("points"))),
	uvs			(fromNdArray<float[2]>(obj.attr("uvs"))),
	radii		(fromNdArray<float>(obj.attr("radii"))),
	colors		(fromNdArray<float[3]>(obj.attr("colors"))),
	ref			(obj)
{}


GaussianSplatData::GaussianSplatData(nb::object obj) :
	name         (nb::cast<std::string>(obj.attr("name"))),
	positions    (fromDataArray<float[3]>(obj.attr("positions"))),
	radianceBase (fromDataArray<float[4]>(obj.attr("radianceBase"))),
	scales       (fromDataArray<float[3]>(obj.attr("scales"))),
	rotations    (fromDataArray<float[4]>(obj.attr("rotations"))),
	ref          (obj)
{
	for (nb::handle arr : nb::cast<nb::list>(obj.attr("sh"))) {
		sh.push_back(fromDataArray<float[3]>(nb::borrow<nb::object>(arr)));
	}
}


InstancerData::InstancerData(nb::object obj) :
	name		(nb::cast<std::string>(obj.attr("name"))),
	itemCount	(nb::cast<int>(obj.attr("count"))),
	ids		(obj.attr("ids")),
	tms		(obj.attr("tms")),
	meshes		(obj.attr("meshes")),
	indices		(obj.attr("indices")),
	userAttrs	(obj.attr("userAttrs")),
	ref		(obj)
{}


SmokeData::SmokeData(const nb::object& obj) :
	name		(nb::cast<std::string>(obj.attr("name"))),
	cacheDir	(nb::cast<std::string>(obj.attr("cacheDir"))),
	transform	(fromMat<4>(obj.attr("transform"))),
	domainRes	(toVector<int>(obj.attr("domainRes"))),
	ref			(obj)
{
}


std::string ZmqServerArgs::getAddress(int serverPort) const
{
	// In IPC mode 'serverPort' holds the server PID, which names the socket file.
	if (VrayZmqWrapper::useIpcTransport()) {
		return VrayZmqWrapper::ipcEndpointForPid(serverPort);
	}
	return "tcp://127.0.0.1:" + std::to_string(serverPort);
}


} // end namespace VRayForBlender::Interop
