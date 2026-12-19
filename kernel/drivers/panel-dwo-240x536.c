// SPDX-License-Identifier: GPL-2.0-only
/*
 * DRM panel driver for the Comma Four (mici) DWO 240x536 AMOLED display.
 *
 * Timings, reset sequence, and DCS command sequences derived from the
 * downstream Comma Four dsi-panel-bantian.dtsi device tree.
 */

#include <linux/backlight.h>
#include <linux/debugfs.h>
#include <linux/delay.h>
#include <linux/fs.h>
#include <linux/gpio/consumer.h>
#include <linux/mod_devicetable.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/regulator/consumer.h>
#include <linux/sizes.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <linux/uaccess.h>
#include <linux/unaligned.h>

#include <video/mipi_display.h>

#include <drm/drm_mipi_dsi.h>
#include <drm/drm_modes.h>
#include <drm/drm_panel.h>
#include <drm/drm_probe_helper.h>

#define DWO_MIPI_CMD_HDR_LEN		7
#define DWO_MIPI_CMD_MIN_BUF_LEN	(sizeof(u32) + DWO_MIPI_CMD_HDR_LEN + 1)
#define DWO_MIPI_CMD_MAX_CMD_LEN	4096
#define DWO_MIPI_CMD_MAX_WRITE_LEN	SZ_64K

struct dwo_240x536 {
	struct drm_panel panel;
	struct mipi_dsi_device *dsi;
	struct regulator_bulk_data supplies[2];
	struct gpio_desc *reset_gpio;
	struct dentry *debugfs_dir;
	struct mutex lock;
	bool prepared;
	bool display_off;
};

static inline struct dwo_240x536 *to_dwo_240x536(struct drm_panel *panel)
{
	return container_of(panel, struct dwo_240x536, panel);
}

static void dwo_240x536_reset(struct dwo_240x536 *ctx)
{
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	usleep_range(1000, 2000);
	gpiod_set_value_cansleep(ctx->reset_gpio, 0);
	usleep_range(1000, 2000);
	gpiod_set_value_cansleep(ctx->reset_gpio, 1);
	usleep_range(10000, 11000);
}

static int dwo_240x536_on(struct dwo_240x536 *ctx)
{
	struct mipi_dsi_multi_context dsi_ctx = { .dsi = ctx->dsi };

	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xfe, 0x05);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x05, 0x00);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x91, 0x00);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x00, 0x00);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xfe, 0x01);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0x1c, 0x99);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xfe, 0x00);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_set_pixel_format_multi(&dsi_ctx, 0x77);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx,
				     MIPI_DCS_SET_DISPLAY_BRIGHTNESS, 0x00);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, MIPI_DCS_SET_ADDRESS_MODE, 0x00);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_set_tear_on_multi(&dsi_ctx,
				       MIPI_DSI_DCS_TEAR_MODE_VHBLANK);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx, 0xc2, 0x03);
	mipi_dsi_msleep(&dsi_ctx, 10);
	mipi_dsi_dcs_exit_sleep_mode_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 100);
	mipi_dsi_dcs_set_display_on_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 120);
	mipi_dsi_dcs_write_seq_multi(&dsi_ctx,
				     MIPI_DCS_SET_DISPLAY_BRIGHTNESS,
				     0xd0, 0xd0);
	mipi_dsi_msleep(&dsi_ctx, 10);

	return dsi_ctx.accum_err;
}

static int dwo_240x536_off(struct dwo_240x536 *ctx)
{
	struct mipi_dsi_multi_context dsi_ctx = { .dsi = ctx->dsi };

	mipi_dsi_dcs_set_display_off_multi(&dsi_ctx);
	mipi_dsi_dcs_enter_sleep_mode_multi(&dsi_ctx);
	mipi_dsi_msleep(&dsi_ctx, 120);

	return dsi_ctx.accum_err;
}

static int dwo_240x536_prepare(struct drm_panel *panel)
{
	struct dwo_240x536 *ctx = to_dwo_240x536(panel);
	int ret;

	mutex_lock(&ctx->lock);

	ret = regulator_bulk_enable(ARRAY_SIZE(ctx->supplies), ctx->supplies);
	if (ret < 0)
		goto out_unlock;

	/* Post-power-on settle delay matching dsi_panel_pwr_supply */
	msleep(20);

	dwo_240x536_reset(ctx);

	ret = dwo_240x536_on(ctx);
	if (ret < 0) {
		gpiod_set_value_cansleep(ctx->reset_gpio, 0);
		regulator_bulk_disable(ARRAY_SIZE(ctx->supplies),
				       ctx->supplies);
		goto out_unlock;
	}

	ctx->prepared = true;
	ctx->display_off = false;

out_unlock:
	mutex_unlock(&ctx->lock);
	return ret;
}

static int dwo_240x536_disable(struct drm_panel *panel)
{
	struct dwo_240x536 *ctx = to_dwo_240x536(panel);

	mutex_lock(&ctx->lock);

	if (ctx->prepared && !ctx->display_off) {
		dwo_240x536_off(ctx);
		ctx->display_off = true;
	}

	mutex_unlock(&ctx->lock);
	return 0;
}

static int dwo_240x536_unprepare(struct drm_panel *panel)
{
	struct dwo_240x536 *ctx = to_dwo_240x536(panel);

	mutex_lock(&ctx->lock);

	ctx->prepared = false;
	ctx->display_off = true;

	gpiod_set_value_cansleep(ctx->reset_gpio, 0);
	regulator_bulk_disable(ARRAY_SIZE(ctx->supplies), ctx->supplies);

	mutex_unlock(&ctx->lock);
	return 0;
}

static const struct drm_display_mode dwo_240x536_mode = {
	.clock = (240 + 20 + 20 + 40) * (536 + 20 + 4 + 12) * 60 / 1000,
	.hdisplay = 240,
	.hsync_start = 240 + 20,
	.hsync_end = 240 + 20 + 20,
	.htotal = 240 + 20 + 20 + 40,
	.vdisplay = 536,
	.vsync_start = 536 + 20,
	.vsync_end = 536 + 20 + 4,
	.vtotal = 536 + 20 + 4 + 12,
	.width_mm = 36,
	.height_mm = 80,
	.type = DRM_MODE_TYPE_DRIVER | DRM_MODE_TYPE_PREFERRED,
};

static int dwo_240x536_get_modes(struct drm_panel *panel,
				 struct drm_connector *connector)
{
	return drm_connector_helper_get_modes_fixed(connector,
						    &dwo_240x536_mode);
}

static const struct drm_panel_funcs dwo_240x536_panel_funcs = {
	.prepare = dwo_240x536_prepare,
	.disable = dwo_240x536_disable,
	.unprepare = dwo_240x536_unprepare,
	.get_modes = dwo_240x536_get_modes,
};

static int dwo_240x536_bl_update_status(struct backlight_device *bl)
{
	struct dwo_240x536 *ctx = bl_get_data(bl);
	u16 brightness = backlight_get_brightness(bl);
	int ret = 0;

	mutex_lock(&ctx->lock);

	if (!ctx->prepared)
		goto out_unlock;

	if (ctx->display_off && brightness > 0) {
		ret = mipi_dsi_dcs_set_display_on(ctx->dsi);
		if (ret < 0)
			goto out_unlock;
		ctx->display_off = false;
	}

	ret = mipi_dsi_dcs_set_display_brightness(ctx->dsi, brightness);
	if (ret < 0)
		goto out_unlock;

	if (!ctx->display_off && brightness == 0) {
		ret = mipi_dsi_dcs_set_display_off(ctx->dsi);
		if (ret < 0)
			goto out_unlock;
		ctx->display_off = true;
	}

out_unlock:
	mutex_unlock(&ctx->lock);
	return ret;
}

static const struct backlight_ops dwo_240x536_bl_ops = {
	.update_status = dwo_240x536_bl_update_status,
};

static struct backlight_device *
dwo_240x536_create_backlight(struct dwo_240x536 *ctx)
{
	struct device *dev = &ctx->dsi->dev;
	const struct backlight_properties props = {
		.type = BACKLIGHT_RAW,
		.brightness = 208,
		.max_brightness = 255,
		.power = BACKLIGHT_POWER_ON,
	};

	return devm_backlight_device_register(dev, "panel0-backlight", dev, ctx,
					      &dwo_240x536_bl_ops, &props);
}

static ssize_t dwo_240x536_mipi_cmd_read(struct file *file,
					 char __user *user_buf,
					 size_t user_len, loff_t *ppos)
{
	return 0;
}

static ssize_t dwo_240x536_mipi_cmd_write(struct file *file,
					  const char __user *user_buf,
					  size_t user_len, loff_t *ppos)
{
	struct dwo_240x536 *ctx = file->private_data;
	u8 *buf;
	size_t offset = 0;
	int ret = 0;

	if (user_len < DWO_MIPI_CMD_MIN_BUF_LEN ||
	    user_len > DWO_MIPI_CMD_MAX_WRITE_LEN)
		return -EINVAL;

	buf = memdup_user(user_buf, user_len);
	if (IS_ERR(buf))
		return PTR_ERR(buf);

	mutex_lock(&ctx->lock);

	if (!ctx->prepared) {
		ret = -ENODEV;
		goto out_unlock;
	}

	while (offset + sizeof(u32) <= user_len) {
		s32 cmd_len = (s32)get_unaligned_le32(buf + offset);
		size_t cmd_total;
		const u8 *cmd;
		u8 dtype, wait_ms;
		u16 tx_len;
		ssize_t xfer_ret;

		if (cmd_len < DWO_MIPI_CMD_HDR_LEN + 1 ||
		    cmd_len > DWO_MIPI_CMD_MAX_CMD_LEN) {
			ret = -EINVAL;
			break;
		}

		cmd_total = sizeof(u32) + (size_t)cmd_len;
		if (cmd_total > user_len - offset) {
			ret = -EINVAL;
			break;
		}

		cmd = buf + offset + sizeof(u32);
		dtype = cmd[0];
		wait_ms = cmd[4];
		tx_len = get_unaligned_be16(&cmd[5]);

		if (tx_len == 0 ||
		    (size_t)tx_len + DWO_MIPI_CMD_HDR_LEN > (size_t)cmd_len) {
			ret = -EINVAL;
			break;
		}

		switch (dtype) {
		case MIPI_DSI_GENERIC_SHORT_WRITE_0_PARAM:
		case MIPI_DSI_GENERIC_SHORT_WRITE_1_PARAM:
		case MIPI_DSI_GENERIC_SHORT_WRITE_2_PARAM:
		case MIPI_DSI_GENERIC_LONG_WRITE:
			xfer_ret = mipi_dsi_generic_write(ctx->dsi,
							  &cmd[DWO_MIPI_CMD_HDR_LEN],
							  tx_len);
			break;
		case MIPI_DSI_DCS_SHORT_WRITE:
			xfer_ret = mipi_dsi_dcs_write_buffer(ctx->dsi,
							     &cmd[DWO_MIPI_CMD_HDR_LEN],
							     1);
			break;
		default:
			xfer_ret = mipi_dsi_dcs_write_buffer(ctx->dsi,
							     &cmd[DWO_MIPI_CMD_HDR_LEN],
							     tx_len);
			break;
		}

		if (xfer_ret < 0) {
			ret = xfer_ret;
			break;
		}

		if (wait_ms)
			msleep(wait_ms);

		offset += cmd_total;
	}

	if (!ret && offset != user_len)
		ret = -EINVAL;

out_unlock:
	mutex_unlock(&ctx->lock);
	kfree(buf);
	return ret < 0 ? ret : user_len;
}

static const struct file_operations dwo_240x536_mipi_cmd_fops = {
	.owner = THIS_MODULE,
	.open = simple_open,
	.read = dwo_240x536_mipi_cmd_read,
	.write = dwo_240x536_mipi_cmd_write,
};

static void dwo_240x536_debugfs_init(struct dwo_240x536 *ctx)
{
	ctx->debugfs_dir = debugfs_create_dir("dsi_dwo_video_display", NULL);
	if (IS_ERR_OR_NULL(ctx->debugfs_dir)) {
		ctx->debugfs_dir = NULL;
		return;
	}

	debugfs_create_file("mipi_command", 0600, ctx->debugfs_dir, ctx,
			    &dwo_240x536_mipi_cmd_fops);
}

static int dwo_240x536_probe(struct mipi_dsi_device *dsi)
{
	struct device *dev = &dsi->dev;
	struct dwo_240x536 *ctx;
	int ret;

	ctx = devm_drm_panel_alloc(dev, struct dwo_240x536, panel,
				   &dwo_240x536_panel_funcs,
				   DRM_MODE_CONNECTOR_DSI);
	if (IS_ERR(ctx))
		return PTR_ERR(ctx);

	mutex_init(&ctx->lock);

	ctx->supplies[0].supply = "vddio";
	ctx->supplies[1].supply = "vddcore";
	ret = devm_regulator_bulk_get(dev, ARRAY_SIZE(ctx->supplies),
				      ctx->supplies);
	if (ret < 0)
		return dev_err_probe(dev, ret, "Failed to get regulators\n");

	ctx->reset_gpio = devm_gpiod_get(dev, "reset", GPIOD_OUT_LOW);
	if (IS_ERR(ctx->reset_gpio))
		return dev_err_probe(dev, PTR_ERR(ctx->reset_gpio),
				     "Failed to get reset-gpios\n");

	ctx->dsi = dsi;
	mipi_dsi_set_drvdata(dsi, ctx);

	dsi->lanes = 1;
	dsi->format = MIPI_DSI_FMT_RGB888;
	dsi->mode_flags = MIPI_DSI_MODE_VIDEO | MIPI_DSI_MODE_VIDEO_BURST |
			  MIPI_DSI_CLOCK_NON_CONTINUOUS | MIPI_DSI_MODE_LPM;

	ctx->panel.prepare_prev_first = true;

	ctx->panel.backlight = dwo_240x536_create_backlight(ctx);
	if (IS_ERR(ctx->panel.backlight))
		return dev_err_probe(dev, PTR_ERR(ctx->panel.backlight),
				     "Failed to create backlight\n");

	drm_panel_add(&ctx->panel);

	ret = mipi_dsi_attach(dsi);
	if (ret < 0) {
		drm_panel_remove(&ctx->panel);
		return dev_err_probe(dev, ret, "Failed to attach to DSI host\n");
	}

	dwo_240x536_debugfs_init(ctx);

	return 0;
}

static void dwo_240x536_remove(struct mipi_dsi_device *dsi)
{
	struct dwo_240x536 *ctx = mipi_dsi_get_drvdata(dsi);
	int ret;

	debugfs_remove_recursive(ctx->debugfs_dir);

	ret = mipi_dsi_detach(dsi);
	if (ret < 0)
		dev_err(&dsi->dev, "Failed to detach from DSI host: %d\n", ret);

	drm_panel_remove(&ctx->panel);
}

static const struct of_device_id dwo_240x536_of_match[] = {
	{ .compatible = "comma,dwo-240x536" },
	{ /* sentinel */ }
};
MODULE_DEVICE_TABLE(of, dwo_240x536_of_match);

static struct mipi_dsi_driver dwo_240x536_driver = {
	.probe = dwo_240x536_probe,
	.remove = dwo_240x536_remove,
	.driver = {
		.name = "panel-dwo-240x536",
		.of_match_table = dwo_240x536_of_match,
	},
};
module_mipi_dsi_driver(dwo_240x536_driver);

MODULE_DESCRIPTION("DRM driver for Comma Four DWO 240x536 AMOLED panel");
MODULE_LICENSE("GPL");
