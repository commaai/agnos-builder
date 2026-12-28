/* Copyright (c) 2012-2017, The Linux Foundation. All rights reserved.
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

#include <linux/dma-buf.h>
#include <linux/dma-mapping.h>
#include <linux/slab.h>
#include <linux/types.h>
#include "msm_vidc.h"
#include "msm_vidc_debug.h"
#include "msm_vidc_internal.h"
#include "msm_vidc_resources.h"

/* Mappings kept for buffers the client has back, per instance */
#define MAX_IDLE_MAPPINGS 64

struct smem_client {
	struct device *dev;
	struct mutex lock;
	struct list_head mappings;	/* idle ones in the order they went idle */
};

/*
 * Mapping a frame costs an IOMMU map and a cache pass over all of it, and
 * clients queue the same few buffers over and over. So a buffer stays mapped
 * when the client gets it back, and only the bytes in use are synced.
 *
 * All of them are mapped for reading and writing, as downstream did. Writing to
 * a read-only one makes the codec report a NOC error, and it can stay dead until
 * a reboot.
 */
struct smem_mapping {
	struct list_head list;
	struct dma_buf *dma_buf;
	struct dma_buf_attachment *attach;
	struct sg_table *sgt;
	bool input;
	int users;
};

static bool smem_is_input(enum hal_buffer buffer_type)
{
	return buffer_type & (HAL_BUFFER_INPUT | HAL_BUFFER_EXTRADATA_INPUT);
}

static void smem_free_mapping(struct smem_mapping *map)
{
	list_del(&map->list);
	/*
	 * Unmapping discards what is in the CPU's caches, and the CPU may have
	 * written to the buffer since the client got it back.
	 */
	dma_sync_sgtable_for_device(map->attach->dev, map->sgt,
			DMA_BIDIRECTIONAL);
	dma_buf_unmap_attachment_unlocked(map->attach, map->sgt,
			DMA_BIDIRECTIONAL);
	dma_buf_detach(map->dma_buf, map->attach);
	dma_buf_put(map->dma_buf);
	kfree(map);
}

/* Takes over the caller's reference to dma_buf, unless it fails */
static struct smem_mapping *smem_new_mapping(struct smem_client *client,
		struct dma_buf *dma_buf, bool input)
{
	struct smem_mapping *map;
	int rc;

	map = kzalloc(sizeof(*map), GFP_KERNEL);
	if (!map)
		return ERR_PTR(-ENOMEM);

	map->dma_buf = dma_buf;
	map->input = input;
	map->attach = dma_buf_attach(dma_buf, client->dev);
	if (IS_ERR(map->attach)) {
		rc = PTR_ERR(map->attach);
		goto fail_attach;
	}

	map->sgt = dma_buf_map_attachment_unlocked(map->attach,
			DMA_BIDIRECTIONAL);
	if (IS_ERR(map->sgt)) {
		rc = PTR_ERR(map->sgt);
		goto fail_map;
	}

	/* The firmware gets one address for the whole buffer */
	if (map->sgt->nents != 1) {
		dprintk(VIDC_ERR, "%s: buffer mapped in %u pieces\n",
			__func__, map->sgt->nents);
		rc = -EINVAL;
		goto fail_nents;
	}

	list_add_tail(&map->list, &client->mappings);
	return map;

fail_nents:
	dma_buf_unmap_attachment_unlocked(map->attach, map->sgt,
			DMA_BIDIRECTIONAL);
fail_map:
	dma_buf_detach(dma_buf, map->attach);
fail_attach:
	kfree(map);
	return ERR_PTR(rc);
}

static void smem_evict_mappings(struct smem_client *client)
{
	struct smem_mapping *map, *next, *oldest = NULL;
	int idle = 0;

	list_for_each_entry_safe(map, next, &client->mappings, list) {
		if (map->users)
			continue;
		/* The client freed the buffer, only the mapping holds it */
		if (file_count(map->dma_buf->file) == 1) {
			smem_free_mapping(map);
			continue;
		}
		if (!oldest)
			oldest = map;
		idle++;
	}
	if (idle > MAX_IDLE_MAPPINGS)
		smem_free_mapping(oldest);
}

void *msm_smem_get_dma_buf(int fd)
{
	struct dma_buf *dma_buf;

	dma_buf = dma_buf_get(fd);
	if (IS_ERR_OR_NULL(dma_buf)) {
		dprintk(VIDC_ERR, "Failed to get dma_buf for %d, error %ld\n",
				fd, PTR_ERR(dma_buf));
		dma_buf = NULL;
	}

	return dma_buf;
}

void msm_smem_put_dma_buf(void *dma_buf)
{
	if (!dma_buf) {
		dprintk(VIDC_ERR, "%s: NULL dma_buf\n", __func__);
		return;
	}

	dma_buf_put((struct dma_buf *)dma_buf);
}

static int smem_check_size(struct smem_mapping *map, struct msm_smem *smem)
{
	u64 end = (u64)smem->offset + smem->size;

	if (end <= sg_dma_len(map->sgt->sgl))
		return 0;

	dprintk(VIDC_ERR, "%s: buffer has %u bytes, needs %llu\n",
		__func__, sg_dma_len(map->sgt->sgl), end);
	return -EINVAL;
}

int msm_smem_map_dma_buf(struct msm_vidc_inst *inst, struct msm_smem *smem)
{
	struct smem_client *client;
	struct smem_mapping *map;
	struct dma_buf *dma_buf;
	bool input;
	int rc = 0;

	if (!inst || !inst->mem_client || !smem) {
		dprintk(VIDC_ERR, "%s: Invalid params: %pK %pK\n",
				__func__, inst, smem);
		return -EINVAL;
	}

	if (smem->refcount) {
		rc = smem_check_size(smem->handle, smem);
		if (!rc)
			smem->refcount++;
		return rc;
	}

	client = inst->mem_client;
	input = smem_is_input(smem->buffer_type);
	dma_buf = msm_smem_get_dma_buf(smem->fd);
	if (!dma_buf)
		return -EINVAL;

	mutex_lock(&client->lock);
	list_for_each_entry(map, &client->mappings, list) {
		if (map->dma_buf == dma_buf && map->input == input) {
			dma_buf_put(dma_buf);
			goto found;
		}
	}
	smem_evict_mappings(client);
	map = smem_new_mapping(client, dma_buf, input);
	if (IS_ERR(map)) {
		rc = PTR_ERR(map);
		dprintk(VIDC_ERR, "Failed to map buffer: %d\n", rc);
		dma_buf_put(dma_buf);
		goto exit;
	}

found:
	rc = smem_check_size(map, smem);
	if (rc)
		goto exit;

	map->users++;
	smem->dma_buf = map->dma_buf;
	smem->handle = map;
	/* the DMA mask is 32 bits */
	smem->device_addr = (u32)sg_dma_address(map->sgt->sgl) + smem->offset;
	smem->refcount++;
exit:
	mutex_unlock(&client->lock);
	return rc;
}

int msm_smem_unmap_dma_buf(struct msm_vidc_inst *inst, struct msm_smem *smem)
{
	struct smem_client *client;
	struct smem_mapping *map;

	if (!inst || !inst->mem_client || !smem) {
		dprintk(VIDC_ERR, "%s: Invalid params: %pK %pK\n",
				__func__, inst, smem);
		return -EINVAL;
	}

	if (smem->refcount) {
		smem->refcount--;
	} else {
		dprintk(VIDC_WARN,
			"unmap called while refcount is zero already\n");
		return -EINVAL;
	}

	if (smem->refcount)
		return 0;

	client = inst->mem_client;
	map = smem->handle;

	mutex_lock(&client->lock);
	if (!--map->users)
		list_move_tail(&map->list, &client->mappings);
	mutex_unlock(&client->lock);

	smem->device_addr = 0x0;
	smem->handle = NULL;
	smem->dma_buf = NULL;

	return 0;
}

/*
 * Let go of a port's buffers that the hardware is done with. type is any
 * buffer type of that port.
 */
void msm_smem_release_mappings(struct smem_client *client,
		enum hal_buffer buffer_type)
{
	bool input = smem_is_input(buffer_type);
	struct smem_mapping *map, *next;

	mutex_lock(&client->lock);
	list_for_each_entry_safe(map, next, &client->mappings, list) {
		if (!map->users && map->input == input)
			smem_free_mapping(map);
	}
	mutex_unlock(&client->lock);
}

static void smem_sync(struct device *dev, struct smem_mapping *map,
		size_t offset, size_t size, enum smem_cache_ops cache_op)
{
	dma_addr_t base = sg_dma_address(map->sgt->sgl);
	size_t pos = 0, end = offset + size;
	struct scatterlist *sg;
	int i;

	/*
	 * The buffer is contiguous for the device, but the DMA API takes the
	 * range to be contiguous in physical memory too.
	 */
	for_each_sg(map->sgt->sgl, sg, map->sgt->orig_nents, i) {
		size_t from = max(pos, offset);
		size_t to = min(pos + sg->length, end);

		pos += sg->length;
		if (from >= to)
			continue;
		if (cache_op == SMEM_CACHE_INVALIDATE)
			dma_sync_single_for_cpu(dev, base + from, to - from,
					DMA_BIDIRECTIONAL);
		else
			dma_sync_single_for_device(dev, base + from, to - from,
					DMA_BIDIRECTIONAL);
	}
}

/*
 * SMEM_CACHE_CLEAN* hands the range to the device, SMEM_CACHE_INVALIDATE
 * gives it back to the CPU. A buffer that isn't mapped yet needs nothing,
 * mapping it cleans all of it.
 */
int msm_smem_cache_operations(struct smem_client *client, void *dma_buf,
		unsigned long offset, unsigned long size,
		enum smem_cache_ops cache_op)
{
	struct smem_mapping *map;

	if (!client || !dma_buf) {
		dprintk(VIDC_ERR, "%s: Invalid params: %pK %pK\n",
			__func__, client, dma_buf);
		return -EINVAL;
	}

	mutex_lock(&client->lock);
	list_for_each_entry(map, &client->mappings, list) {
		if (map->dma_buf == dma_buf)
			smem_sync(client->dev, map, offset, size, cache_op);
	}
	mutex_unlock(&client->lock);

	return 0;
}

void *msm_smem_new_client(struct msm_vidc_platform_resources *res)
{
	struct smem_client *client;

	client = kzalloc(sizeof(*client), GFP_KERNEL);
	if (!client)
		return NULL;

	client->dev = &res->pdev->dev;
	mutex_init(&client->lock);
	INIT_LIST_HEAD(&client->mappings);
	return client;
}

/* The hardware must be done with all of the client's buffers */
void msm_smem_delete_client(void *clt)
{
	struct smem_client *client = clt;
	struct smem_mapping *map, *next;

	if (!client) {
		dprintk(VIDC_ERR, "Invalid  client passed\n");
		return;
	}

	list_for_each_entry_safe(map, next, &client->mappings, list) {
		WARN_ON(map->users);
		smem_free_mapping(map);
	}
	mutex_destroy(&client->lock);
	kfree(client);
}

int msm_smem_alloc(struct smem_client *client, size_t size,
		enum hal_buffer buffer_type, int map_kernel,
		struct msm_smem *smem)
{
	dma_addr_t iova;

	if (!client || !smem || !size) {
		dprintk(VIDC_ERR, "%s: Invalid params %pK %pK %d\n",
				__func__, client, smem, (u32)size);
		return -EINVAL;
	}

	size = ALIGN(size, SZ_4K);
	smem->attrs = DMA_ATTR_WRITE_COMBINE;
	if (!map_kernel)
		smem->attrs |= DMA_ATTR_NO_KERNEL_MAPPING;

	smem->handle = dma_alloc_attrs(client->dev, size, &iova, GFP_KERNEL,
			smem->attrs);
	if (!smem->handle) {
		dprintk(VIDC_ERR, "Failed to allocate %zu bytes, type %#x\n",
			size, buffer_type);
		return -ENOMEM;
	}

	smem->kvaddr = map_kernel ? smem->handle : NULL;
	/* the DMA mask is 32 bits */
	smem->device_addr = (u32)iova;
	smem->buffer_type = buffer_type;
	smem->offset = 0;
	smem->size = size;

	dprintk(VIDC_DBG,
		"%s: handle = %pK, device_addr = %x, size = %d, kvaddr = %pK, buffer_type = %#x\n",
		__func__, smem->handle, smem->device_addr, smem->size,
		smem->kvaddr, smem->buffer_type);
	return 0;
}

int msm_smem_free(void *clt, struct msm_smem *smem)
{
	struct smem_client *client = clt;

	if (!client || !smem) {
		dprintk(VIDC_ERR, "Invalid  client/handle passed\n");
		return -EINVAL;
	}

	dprintk(VIDC_DBG,
		"%s: handle = %pK, device_addr = %x, size = %d, kvaddr = %pK, buffer_type = %#x\n",
		__func__, smem->handle, smem->device_addr, smem->size,
		smem->kvaddr, smem->buffer_type);

	if (smem->handle)
		dma_free_attrs(client->dev, smem->size, smem->handle,
				smem->device_addr, smem->attrs);
	smem->handle = NULL;
	smem->kvaddr = NULL;
	smem->device_addr = 0x0;
	return 0;
}
