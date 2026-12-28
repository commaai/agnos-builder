// SPDX-License-Identifier: GPL-2.0-only
/*
 * Loads the video firmware and starts it through TZ. On the downstream kernel
 * this was PIL's job. Copied from mainline's venus driver.
 *
 * Copyright (C) 2017 Linaro Ltd.
 */

#include <linux/device.h>
#include <linux/firmware.h>
#include <linux/firmware/qcom/qcom_pas.h>
#include <linux/firmware/qcom/qcom_scm.h>
#include <linux/io.h>
#include <linux/of_reserved_mem.h>
#include <linux/platform_device.h>
#include <linux/soc/qcom/mdt_loader.h>
#include "msm_vidc_debug.h"
#include "venus_hfi.h"

#define VENUS_PAS_ID	9

static int vidc_firmware_copy(struct device *dev, const char *name)
{
	const struct firmware *mdt;
	struct resource mem;
	ssize_t size;
	void *va;
	int rc;

	rc = of_reserved_mem_region_to_resource(dev->of_node, 0, &mem);
	if (rc) {
		dprintk(VIDC_ERR, "No memory region for the firmware\n");
		return rc;
	}

	rc = request_firmware(&mdt, name, dev);
	if (rc) {
		dprintk(VIDC_ERR, "Failed to get firmware %s: %d\n", name, rc);
		return rc;
	}

	size = qcom_mdt_get_size(mdt);
	if (size < 0 || size > resource_size(&mem)) {
		dprintk(VIDC_ERR, "Bad firmware size: %zd\n", size);
		rc = size < 0 ? size : -EINVAL;
		goto exit;
	}

	va = memremap(mem.start, resource_size(&mem), MEMREMAP_WC);
	if (!va) {
		rc = -ENOMEM;
		goto exit;
	}
	rc = qcom_mdt_load(dev, mdt, name, VENUS_PAS_ID, va, mem.start,
			resource_size(&mem), NULL);
	memunmap(va);
	if (rc)
		dprintk(VIDC_ERR, "Failed to load firmware: %d\n", rc);
exit:
	release_firmware(mdt);
	return rc;
}

bool vidc_firmware_available(void)
{
	return qcom_pas_is_available();
}

int vidc_firmware_load(struct msm_vidc_platform_resources *res)
{
	int rc;

	rc = vidc_firmware_copy(&res->pdev->dev, res->fw_name);
	if (rc)
		return rc;

	rc = qcom_pas_auth_and_reset(VENUS_PAS_ID);
	if (rc)
		dprintk(VIDC_ERR, "Failed to start firmware: %d\n", rc);
	return rc;
}

void vidc_firmware_unload(void)
{
	int rc = qcom_pas_shutdown(VENUS_PAS_ID);

	if (rc)
		dprintk(VIDC_ERR, "Failed to stop firmware: %d\n", rc);
}

/* Tell TZ which of the core's addresses are for protected content */
int vidc_firmware_protect_memory(void)
{
	return qcom_scm_mem_protect_video_var(0, VIDC_NON_SECURE_IOVA_START,
			VIDC_SECURE_NON_PIXEL_START, VIDC_SECURE_NON_PIXEL_SIZE);
}

int vidc_firmware_set_state(bool resume)
{
	int rc = qcom_pas_set_remote_state(resume, 0);

	/* venus ignores this one too */
	if (resume && rc == -EINVAL)
		rc = 0;
	if (rc)
		dprintk(VIDC_ERR, "Failed to %s video core: %d\n",
			resume ? "resume" : "suspend", rc);
	return rc;
}
