/* Copyright (c) 2018, The Linux Foundation. All rights reserved.
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License version 2 and
 * only version 2 as published by the Free Software Foundation.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 */

#include <linux/dma-mapping.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/pm_opp.h>
#include <linux/slab.h>
#include <linux/types.h>
#include "msm_vidc_internal.h"
#include "msm_vidc_common.h"
#include "msm_vidc_debug.h"


#define CODEC_ENTRY(n, p, vsp, vpp, lp) \
{	\
	.fourcc = n,		\
	.session_type = p,	\
	.vsp_cycles = vsp,	\
	.vpp_cycles = vpp,	\
	.low_power_cycles = lp	\
}

static struct msm_vidc_codec_data sdm845_codec_data[] =  {
	CODEC_ENTRY(V4L2_PIX_FMT_H264, MSM_VIDC_ENCODER, 125, 675, 320),
	CODEC_ENTRY(V4L2_PIX_FMT_HEVC, MSM_VIDC_ENCODER, 125, 675, 320),
	CODEC_ENTRY(V4L2_PIX_FMT_H264, MSM_VIDC_DECODER, 50, 200, 200),
	CODEC_ENTRY(V4L2_PIX_FMT_HEVC, MSM_VIDC_DECODER, 50, 200, 200),
};

/*
 * Custom conversion coefficients for resolution: 176x144 negative
 * coeffs are converted to s4.9 format
 * (e.g. -22 converted to ((1 << 13) - 22)
 * 3x3 transformation matrix coefficients in s4.9 fixed point format
 */
static u32 vpe_csc_custom_matrix_coeff[HAL_MAX_MATRIX_COEFFS] = {
	470, 8170, 8148, 0, 490, 50, 0, 34, 483
};

/* offset coefficients in s9 fixed point format */
static u32 vpe_csc_custom_bias_coeff[HAL_MAX_BIAS_COEFFS] = {
	34, 0, 4
};

/* clamping value for Y/U/V([min,max] for Y/U/V) */
static u32 vpe_csc_custom_limit_coeff[HAL_MAX_LIMIT_COEFFS] = {
	16, 235, 16, 240, 16, 240
};

static struct msm_vidc_platform_data sdm845_data = {
	.codec_data = sdm845_codec_data,
	.codec_data_length =  ARRAY_SIZE(sdm845_codec_data),
	.csc_data.vpe_csc_custom_bias_coeff = vpe_csc_custom_bias_coeff,
	.csc_data.vpe_csc_custom_matrix_coeff = vpe_csc_custom_matrix_coeff,
	.csc_data.vpe_csc_custom_limit_coeff = vpe_csc_custom_limit_coeff,
};

/*
 * The names are those of the upstream device tree. The order matters, it's
 * the one they are turned on in.
 */
static const struct regulator_info sdm845_regulators[] = {
	{ .name = "venus" },
	{ .name = "vcodec0", .has_hw_power_collapse = true },
	{ .name = "vcodec1", .has_hw_power_collapse = true },
};

static const struct clock_info sdm845_clocks[] = {
	{ .name = "core", .has_scaling = true },
	{ .name = "iface" },
	{ .name = "bus" },
	{ .name = "vcodec0_core", .has_scaling = true },
	{ .name = "vcodec0_bus" },
	{ .name = "vcodec1_core", .has_scaling = true },
	{ .name = "vcodec1_bus" },
};

static const struct bus_info sdm845_buses[] = {
	{ .name = "cpu-cfg", .range = { 1000, 1000 }, .is_prfm_gov_used = true },
	{ .name = "video-mem", .range = { 1000, 3388000 } },
};

/* Highest first. These have to match the operating points in the device tree */
static struct allowed_clock_rates_table sdm845_clock_rates[] = {
	{ 533000000 }, { 444000000 }, { 404000000 },
	{ 330000000 }, { 200000000 }, { 100000000 },
};

int read_platform_resources(struct msm_vidc_core *core,
		struct platform_device *pdev)
{
	struct msm_vidc_platform_resources *res = &core->resources;
	struct resource *mem;
	int rc, irq;

	core->platform_data = &sdm845_data;
	core->hfi_type = VIDC_HFI_VENUS;
	res->pdev = pdev;

	res->register_virt = devm_platform_get_and_ioremap_resource(pdev, 0,
			&mem);
	if (IS_ERR(res->register_virt))
		return PTR_ERR(res->register_virt);
	res->register_base = mem->start;
	res->register_size = resource_size(mem);

	irq = platform_get_irq(pdev, 0);
	if (irq < 0)
		return irq;
	res->irq = irq;

	rc = of_property_read_string(pdev->dev.of_node, "firmware-name",
			&res->fw_name);
	if (rc)
		return rc;

	res->codec_data = sdm845_data.codec_data;
	res->codec_data_count = sdm845_data.codec_data_length;
	res->csc_coeff_data = &sdm845_data.csc_data;
	res->allowed_clks_tbl = sdm845_clock_rates;
	res->allowed_clks_tbl_size = ARRAY_SIZE(sdm845_clock_rates);

	res->max_load = 3110400;	/* 4096x2160@90 */
	res->max_hq_mbs_per_frame = 8160;
	res->max_hq_fps = 60;
	res->sw_power_collapsible = true;
	res->never_unload_fw = true;
	res->msm_vidc_pwr_collapse_delay = 1500;
	res->msm_vidc_hw_rsp_timeout = 1000;
	/* Rules out every CPU idle state but WFI, like the camera driver */
	res->pm_qos_latency_us = 100;

	res->regulator_set.regulator_tbl = devm_kmemdup(&pdev->dev,
			sdm845_regulators, sizeof(sdm845_regulators), GFP_KERNEL);
	res->clock_set.clock_tbl = devm_kmemdup(&pdev->dev,
			sdm845_clocks, sizeof(sdm845_clocks), GFP_KERNEL);
	res->bus_set.bus_tbl = devm_kmemdup(&pdev->dev,
			sdm845_buses, sizeof(sdm845_buses), GFP_KERNEL);
	if (!res->regulator_set.regulator_tbl || !res->clock_set.clock_tbl ||
			!res->bus_set.bus_tbl)
		return -ENOMEM;
	res->regulator_set.count = ARRAY_SIZE(sdm845_regulators);
	res->clock_set.count = ARRAY_SIZE(sdm845_clocks);
	res->bus_set.count = ARRAY_SIZE(sdm845_buses);

	/* The addresses the video core can use for non-secure buffers */
	rc = dma_set_mask_and_coherent(&pdev->dev, VIDC_IOVA_END - 1);
	if (rc)
		return rc;
	/* The firmware gets one address per buffer, so map each in one piece */
	dma_set_max_seg_size(&pdev->dev, UINT_MAX);

	return venus_hfi_get_resources(res);
}
