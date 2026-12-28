/* Copyright (c) 2013-2018, The Linux Foundation. All rights reserved.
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

#ifndef __MSM_VIDC_RESOURCES_H__
#define __MSM_VIDC_RESOURCES_H__

#include <linux/clk.h>
#include <linux/interconnect.h>
#include <linux/platform_device.h>
#include <linux/pm_domain.h>
#include "msm_vidc.h"

/*
 * TZ protects everything the video core can reach below this address. The
 * device tree keeps the driver's own buffers above it.
 */
#define VIDC_NON_SECURE_IOVA_START	0x70800000
#define VIDC_SECURE_NON_PIXEL_START	0x01000000
#define VIDC_SECURE_NON_PIXEL_SIZE	0x24800000
#define VIDC_IOVA_END			0xe0000000ULL

struct regulator_info {
	struct device *pd;
	bool has_hw_power_collapse;
	const char *name;
};

struct regulator_set {
	struct regulator_info *regulator_tbl;
	u32 count;
};

struct clock_info {
	const char *name;
	struct clk *clk;
	bool has_scaling;
};

struct clock_set {
	struct clock_info *clock_tbl;
	u32 count;
};

struct bus_info {
	const char *name;
	u32 range[2];	/* kBps */
	bool is_prfm_gov_used;
	struct icc_path *path;
	u32 kbps;	/* the current vote */
};

struct bus_set {
	struct bus_info *bus_tbl;
	u32 count;
};

struct allowed_clock_rates_table {
	u32 clock_rate;
};

struct msm_vidc_platform_resources {
	phys_addr_t register_base;
	void __iomem *register_virt;
	uint32_t register_size;
	uint32_t irq;
	struct allowed_clock_rates_table *allowed_clks_tbl;
	u32 allowed_clks_tbl_size;
	uint32_t max_load;
	uint32_t max_hq_mbs_per_frame;
	uint32_t max_hq_fps;
	struct platform_device *pdev;
	struct regulator_set regulator_set;
	struct clock_set clock_set;
	struct bus_set bus_set;
	struct dev_pm_domain_list *pd_list;
	struct dev_pm_domain_list *cx_list;
	bool sw_power_collapsible;
	bool sys_idle_indicator;
	bool thermal_mitigable;
	const char *fw_name;
	bool never_unload_fw;
	bool debug_timeout;
	uint32_t max_inst_count;
	int msm_vidc_hw_rsp_timeout;
	int msm_vidc_firmware_unload_delay;
	uint32_t msm_vidc_pwr_collapse_delay;
	uint32_t pm_qos_latency_us;
	struct msm_vidc_codec_data *codec_data;
	int codec_data_count;
	struct msm_vidc_csc_coeff *csc_coeff_data;
};

#endif

