// SPDX-License-Identifier: GPL-2.0
/*
 * V4L2 subdev driver for Comma Four / 3X OmniVision camera sensors
 * (OS04C10 2688x1520 RAW12 BGGR and OX03C10 1928x1224 RAW12 GRBG).
 *
 * Auto-detects the connected sensor via chip ID register 0x300a at probe time
 * and exposes standard V4L2 media-controller + exposure/gain controls for
 * mainline Qualcomm CAMSS + CCI.
 */

#include <linux/array_size.h>
#include <linux/bitops.h>
#include <linux/clk.h>
#include <linux/container_of.h>
#include <linux/delay.h>
#include <linux/device/devres.h>
#include <linux/err.h>
#include <linux/gpio/consumer.h>
#include <linux/i2c.h>
#include <linux/module.h>
#include <linux/pm_runtime.h>
#include <linux/regulator/consumer.h>
#include <linux/types.h>
#include <linux/units.h>

#include <media/v4l2-cci.h>
#include <media/v4l2-ctrls.h>
#include <media/v4l2-device.h>
#include <media/v4l2-fwnode.h>
#include <media/v4l2-mediabus.h>

#include "cam-comma-regs.h"

#define COMMA_CAM_XCLK_FREQ		(24 * HZ_PER_MHZ)

#define COMMA_CAM_REG_CTRL_MODE		CCI_REG8(0x0100)
#define COMMA_CAM_MODE_STANDBY		0x00
#define COMMA_CAM_MODE_STREAMING	0x01
#define COMMA_CAM_REG_SW_RESET		CCI_REG8(0x0103)
#define COMMA_CAM_REG_CHIP_ID		CCI_REG16(0x300a)
#define COMMA_CAM_REG_GROUP_HOLD	CCI_REG8(0x3208)
#define COMMA_CAM_GROUP_HOLD_START	0x00
#define COMMA_CAM_GROUP_HOLD_END	0x10
#define COMMA_CAM_GROUP_HOLD_LAUNCH	0xa0

#define CHIP_ID_OS04C10			0x5304
#define CHIP_ID_OX03C10			0x5803

static const char *const comma_cam_supply_names[] = {
	"dovdd",
	"avdd",
	"dvdd",
};

struct comma_cam_variant {
	const char *name;
	u16 chip_id;
	u32 width;
	u32 height;
	u32 mbus_code;
	s64 link_freq;
	u32 bpp;
	s32 exp_min;
	s32 exp_max;
	s32 exp_def;
	s32 gain_min;
	s32 gain_max;
	s32 gain_def;
	const struct cci_reg_sequence *init_regs;
	size_t init_regs_len;
};

static const struct comma_cam_variant variant_os04c10 = {
	.name = "os04c10",
	.chip_id = CHIP_ID_OS04C10,
	.width = 2688,
	.height = 1520,
	.mbus_code = MEDIA_BUS_FMT_SBGGR12_1X12,
	.link_freq = 364000000LL, /* 728 Mbps / lane, 4 lanes */
	.bpp = 12,
	.exp_min = 2,
	.exp_max = 2352,
	.exp_def = 16,
	.gain_min = 0x080,
	.gain_max = 0x7c0,
	.gain_def = 0x080,
	.init_regs = os04c10_init_regs,
	.init_regs_len = ARRAY_SIZE(os04c10_init_regs),
};

static const struct comma_cam_variant variant_ox03c10 = {
	.name = "ox03c10",
	.chip_id = CHIP_ID_OX03C10,
	.width = 1928,
	.height = 1224, /* 1208 active + 16 embedded/extra lines */
	.mbus_code = MEDIA_BUS_FMT_SGRBG12_1X12,
	.link_freq = 600000000LL, /* 1200 Mbps / lane, 4 lanes */
	.bpp = 12,
	.exp_min = 2,
	.exp_max = 2016,
	.exp_def = 16,
	.gain_min = 0x100,
	.gain_max = 0xf80,
	.gain_def = 0x100,
	.init_regs = ox03c10_init_regs,
	.init_regs_len = ARRAY_SIZE(ox03c10_init_regs),
};

struct comma_cam {
	struct device *dev;
	struct i2c_client *client;
	struct regmap *cci;
	struct clk *xclk;
	struct gpio_desc *reset_gpio;
	struct regulator_bulk_data supplies[ARRAY_SIZE(comma_cam_supply_names)];

	const struct comma_cam_variant *variant;
	u32 data_lanes;
	s64 link_freq_menu[1];

	struct v4l2_subdev sd;
	struct media_pad pad;
	struct v4l2_ctrl_handler handler;
	struct v4l2_ctrl *link_freq;
	struct v4l2_ctrl *pixel_rate;
	struct {
		/* Clustered so VIDIOC_S_EXT_CTRLS latches exposure + gain in one group hold */
		struct v4l2_ctrl *exposure;
		struct v4l2_ctrl *gain;
	};
	bool streaming;
};

static inline struct comma_cam *to_comma_cam(struct v4l2_subdev *sd)
{
	return container_of(sd, struct comma_cam, sd);
}

static int comma_cam_power_on(struct device *dev)
{
	struct v4l2_subdev *sd = dev_get_drvdata(dev);
	struct comma_cam *cam = to_comma_cam(sd);
	int ret;

	/* Hold sensor in reset while bringing up power rails and MCLK */
	gpiod_set_value_cansleep(cam->reset_gpio, 1);

	ret = regulator_bulk_enable(ARRAY_SIZE(comma_cam_supply_names),
				    cam->supplies);
	if (ret) {
		dev_err(dev, "failed to enable regulators: %d\n", ret);
		return ret;
	}

	usleep_range(1000, 2000);

	ret = clk_set_rate(cam->xclk, COMMA_CAM_XCLK_FREQ);
	if (ret)
		dev_warn(dev, "clk_set_rate(24MHz) returned %d\n", ret);

	ret = clk_prepare_enable(cam->xclk);
	if (ret) {
		dev_err(dev, "failed to enable xclk: %d\n", ret);
		goto err_reg_off;
	}

	usleep_range(1000, 2000);

	/* Release reset (physical HIGH) and wait >=34ms before CCI I2C */
	gpiod_set_value_cansleep(cam->reset_gpio, 0);
	msleep(35);

	return 0;

err_reg_off:
	regulator_bulk_disable(ARRAY_SIZE(comma_cam_supply_names),
			       cam->supplies);
	return ret;
}

static int comma_cam_power_off(struct device *dev)
{
	struct v4l2_subdev *sd = dev_get_drvdata(dev);
	struct comma_cam *cam = to_comma_cam(sd);

	clk_disable_unprepare(cam->xclk);
	usleep_range(1000, 2000);
	gpiod_set_value_cansleep(cam->reset_gpio, 1);
	usleep_range(1000, 2000);
	regulator_bulk_disable(ARRAY_SIZE(comma_cam_supply_names),
			       cam->supplies);
	return 0;
}

static int comma_cam_set_exposure(struct comma_cam *cam, s32 exp)
{
	int ret = 0;

	if (cam->variant->chip_id == CHIP_ID_OS04C10) {
		cci_write(cam->cci, CCI_REG8(0x3501), (exp >> 8) & 0xff, &ret);
		cci_write(cam->cci, CCI_REG8(0x3502), exp & 0xff, &ret);
	} else {
		/* OX03C10 HCG/LCG/SPD/VS exposure registers (matching ox03c10.cc) */
		u32 hcg = (u32)exp;
		u32 lcg = hcg;
		u32 max_total = (u32)cam->variant->exp_max + 34;
		u32 spd = clamp_t(u32, hcg, max_total / 3, max_total);
		u32 vs = clamp_t(u32, hcg / 40, 1, 34);

		cci_write(cam->cci, CCI_REG8(0x3501), (hcg >> 8) & 0xff, &ret);
		cci_write(cam->cci, CCI_REG8(0x3502), hcg & 0xff, &ret);
		cci_write(cam->cci, CCI_REG8(0x3581), (lcg >> 8) & 0xff, &ret);
		cci_write(cam->cci, CCI_REG8(0x3582), lcg & 0xff, &ret);
		cci_write(cam->cci, CCI_REG8(0x3541), (spd >> 8) & 0xff, &ret);
		cci_write(cam->cci, CCI_REG8(0x3542), spd & 0xff, &ret);
		cci_write(cam->cci, CCI_REG8(0x35c2), vs & 0xff, &ret);
	}

	return ret;
}

static int comma_cam_set_gain(struct comma_cam *cam, s32 gain)
{
	int ret = 0;

	cci_write(cam->cci, CCI_REG8(0x3508), (gain >> 8) & 0xff, &ret);
	cci_write(cam->cci, CCI_REG8(0x3509), gain & 0xff, &ret);

	if (cam->variant->chip_id == CHIP_ID_OS04C10) {
		cci_write(cam->cci, CCI_REG8(0x350c), (gain >> 8) & 0xff, &ret);
		cci_write(cam->cci, CCI_REG8(0x350d), gain & 0xff, &ret);
	}

	return ret;
}

static int comma_cam_set_ctrl(struct v4l2_ctrl *ctrl)
{
	struct comma_cam *cam = container_of(ctrl->handler, struct comma_cam, handler);
	bool use_group_hold;
	int ret = 0;

	if (!pm_runtime_get_if_in_use(cam->dev))
		return 0;

	switch (ctrl->id) {
	case V4L2_CID_EXPOSURE:
		use_group_hold = cam->streaming &&
				 cam->variant->chip_id == CHIP_ID_OS04C10;
		if (use_group_hold)
			cci_write(cam->cci, COMMA_CAM_REG_GROUP_HOLD,
				  COMMA_CAM_GROUP_HOLD_START, &ret);
		if (!ret && cam->exposure->is_new)
			ret = comma_cam_set_exposure(cam, cam->exposure->val);
		if (!ret && cam->gain->is_new)
			ret = comma_cam_set_gain(cam, cam->gain->val);
		if (use_group_hold) {
			cci_write(cam->cci, COMMA_CAM_REG_GROUP_HOLD,
				  COMMA_CAM_GROUP_HOLD_END, &ret);
			cci_write(cam->cci, COMMA_CAM_REG_GROUP_HOLD,
				  COMMA_CAM_GROUP_HOLD_LAUNCH, &ret);
		}
		break;
	default:
		ret = -EINVAL;
		break;
	}

	pm_runtime_put(cam->dev);
	return ret;
}

static const struct v4l2_ctrl_ops comma_cam_ctrl_ops = {
	.s_ctrl = comma_cam_set_ctrl,
};

static int comma_cam_enum_mbus_code(struct v4l2_subdev *sd,
				    struct v4l2_subdev_state *sd_state,
				    struct v4l2_subdev_mbus_code_enum *code)
{
	struct comma_cam *cam = to_comma_cam(sd);

	if (code->index > 0)
		return -EINVAL;

	code->code = cam->variant->mbus_code;
	return 0;
}

static int comma_cam_enum_frame_size(struct v4l2_subdev *sd,
				     struct v4l2_subdev_state *sd_state,
				     struct v4l2_subdev_frame_size_enum *fse)
{
	struct comma_cam *cam = to_comma_cam(sd);

	if (fse->index > 0 || fse->code != cam->variant->mbus_code)
		return -EINVAL;

	fse->min_width = cam->variant->width;
	fse->max_width = cam->variant->width;
	fse->min_height = cam->variant->height;
	fse->max_height = cam->variant->height;
	return 0;
}

static void comma_cam_fill_format(struct comma_cam *cam,
				  struct v4l2_mbus_framefmt *fmt)
{
	fmt->width = cam->variant->width;
	fmt->height = cam->variant->height;
	fmt->code = cam->variant->mbus_code;
	fmt->field = V4L2_FIELD_NONE;
	fmt->colorspace = V4L2_COLORSPACE_RAW;
	fmt->quantization = V4L2_QUANTIZATION_FULL_RANGE;
	fmt->xfer_func = V4L2_XFER_FUNC_NONE;
}

static int comma_cam_set_fmt(struct v4l2_subdev *sd,
			     struct v4l2_subdev_state *sd_state,
			     struct v4l2_subdev_format *fmt)
{
	struct comma_cam *cam = to_comma_cam(sd);
	struct v4l2_mbus_framefmt *format;

	comma_cam_fill_format(cam, &fmt->format);
	format = v4l2_subdev_state_get_format(sd_state, fmt->pad);
	*format = fmt->format;
	return 0;
}

static int comma_cam_init_state(struct v4l2_subdev *sd,
				struct v4l2_subdev_state *state)
{
	struct comma_cam *cam = to_comma_cam(sd);
	struct v4l2_mbus_framefmt *format = v4l2_subdev_state_get_format(state, 0);

	comma_cam_fill_format(cam, format);
	return 0;
}

static int comma_cam_enable_streams(struct v4l2_subdev *sd,
				    struct v4l2_subdev_state *state,
				    u32 pad, u64 streams_mask)
{
	struct comma_cam *cam = to_comma_cam(sd);
	int ret;

	ret = pm_runtime_resume_and_get(cam->dev);
	if (ret < 0)
		return ret;

	/* Software reset + settle before bulk register init */
	ret = cci_write(cam->cci, COMMA_CAM_REG_SW_RESET, 0x01, NULL);
	if (ret) {
		dev_err(cam->dev, "software reset failed: %d\n", ret);
		goto err_rpm_put;
	}
	usleep_range(5000, 6000);

	ret = cci_multi_reg_write(cam->cci, cam->variant->init_regs,
				  cam->variant->init_regs_len, NULL);
	if (ret) {
		dev_err(cam->dev, "init register write failed: %d\n", ret);
		goto err_rpm_put;
	}

	ret = __v4l2_ctrl_handler_setup(cam->sd.ctrl_handler);
	if (ret)
		goto err_rpm_put;

	ret = cci_write(cam->cci, COMMA_CAM_REG_CTRL_MODE,
			COMMA_CAM_MODE_STREAMING, NULL);
	if (ret) {
		dev_err(cam->dev, "stream start failed: %d\n", ret);
		goto err_rpm_put;
	}
	cam->streaming = true;

	return 0;

err_rpm_put:
	pm_runtime_put(cam->dev);
	return ret;
}

static int comma_cam_disable_streams(struct v4l2_subdev *sd,
				     struct v4l2_subdev_state *state,
				     u32 pad, u64 streams_mask)
{
	struct comma_cam *cam = to_comma_cam(sd);
	int ret;

	cam->streaming = false;
	ret = cci_write(cam->cci, COMMA_CAM_REG_CTRL_MODE,
			COMMA_CAM_MODE_STANDBY, NULL);
	if (ret)
		dev_err(cam->dev, "stream stop failed: %d\n", ret);

	pm_runtime_put(cam->dev);
	return 0;
}

static const struct v4l2_subdev_video_ops comma_cam_video_ops = {
	.s_stream = v4l2_subdev_s_stream_helper,
};

static const struct v4l2_subdev_pad_ops comma_cam_pad_ops = {
	.enum_mbus_code = comma_cam_enum_mbus_code,
	.get_fmt = v4l2_subdev_get_fmt,
	.set_fmt = comma_cam_set_fmt,
	.enum_frame_size = comma_cam_enum_frame_size,
	.enable_streams = comma_cam_enable_streams,
	.disable_streams = comma_cam_disable_streams,
};

static const struct v4l2_subdev_internal_ops comma_cam_internal_ops = {
	.init_state = comma_cam_init_state,
};

static const struct v4l2_subdev_ops comma_cam_subdev_ops = {
	.video = &comma_cam_video_ops,
	.pad = &comma_cam_pad_ops,
};

static int comma_cam_identify(struct comma_cam *cam)
{
	u64 val = 0;
	int ret;

	ret = cci_read(cam->cci, COMMA_CAM_REG_CHIP_ID, &val, NULL);
	if (ret)
		return dev_err_probe(cam->dev, ret,
				     "failed to read chip ID at 0x300a\n");

	if (val == CHIP_ID_OS04C10) {
		cam->variant = &variant_os04c10;
	} else if (val == CHIP_ID_OX03C10) {
		cam->variant = &variant_ox03c10;
	} else {
		return dev_err_probe(cam->dev, -ENODEV,
				     "unknown camera chip ID 0x%04llx\n", val);
	}

	dev_info(cam->dev, "detected %s (chip_id=0x%04llx, %ux%u RAW12)\n",
		 cam->variant->name, val, cam->variant->width,
		 cam->variant->height);
	return 0;
}

static int comma_cam_init_controls(struct comma_cam *cam)
{
	struct v4l2_ctrl_handler *hdl = &cam->handler;
	struct v4l2_fwnode_device_properties props;
	u64 pixel_rate;
	int ret;

	cam->link_freq_menu[0] = cam->variant->link_freq;
	pixel_rate = div_u64((u64)cam->variant->link_freq * 2 * cam->data_lanes,
			     cam->variant->bpp);

	v4l2_ctrl_handler_init(hdl, 6);

	cam->pixel_rate = v4l2_ctrl_new_std(hdl, &comma_cam_ctrl_ops,
					    V4L2_CID_PIXEL_RATE,
					    pixel_rate, pixel_rate, 1,
					    pixel_rate);
	cam->link_freq = v4l2_ctrl_new_int_menu(hdl, &comma_cam_ctrl_ops,
						V4L2_CID_LINK_FREQ, 0, 0,
						cam->link_freq_menu);
	if (cam->link_freq)
		cam->link_freq->flags |= V4L2_CTRL_FLAG_READ_ONLY;

	cam->exposure = v4l2_ctrl_new_std(hdl, &comma_cam_ctrl_ops,
					  V4L2_CID_EXPOSURE,
					  cam->variant->exp_min,
					  cam->variant->exp_max, 1,
					  cam->variant->exp_def);
	cam->gain = v4l2_ctrl_new_std(hdl, &comma_cam_ctrl_ops,
				      V4L2_CID_ANALOGUE_GAIN,
				      cam->variant->gain_min,
				      cam->variant->gain_max, 1,
				      cam->variant->gain_def);

	if (hdl->error) {
		ret = hdl->error;
		goto err_free;
	}

	v4l2_ctrl_cluster(2, &cam->exposure);

	ret = v4l2_fwnode_device_parse(cam->dev, &props);
	if (ret)
		goto err_free;

	ret = v4l2_ctrl_new_fwnode_properties(hdl, &comma_cam_ctrl_ops, &props);
	if (ret)
		goto err_free;

	cam->sd.ctrl_handler = hdl;
	return 0;

err_free:
	v4l2_ctrl_handler_free(hdl);
	return ret;
}

static int comma_cam_probe(struct i2c_client *client)
{
	struct v4l2_fwnode_endpoint bus_cfg = {
		.bus_type = V4L2_MBUS_CSI2_DPHY,
	};
	struct fwnode_handle *ep;
	struct comma_cam *cam;
	int ret;

	cam = devm_kzalloc(&client->dev, sizeof(*cam), GFP_KERNEL);
	if (!cam)
		return -ENOMEM;

	cam->client = client;
	cam->dev = &client->dev;

	v4l2_i2c_subdev_init(&cam->sd, client, &comma_cam_subdev_ops);

	cam->cci = devm_cci_regmap_init_i2c(client, 16);
	if (IS_ERR(cam->cci))
		return dev_err_probe(cam->dev, PTR_ERR(cam->cci),
				     "failed to init CCI regmap\n");

	cam->xclk = devm_v4l2_sensor_clk_get(cam->dev, NULL);
	if (IS_ERR(cam->xclk))
		return dev_err_probe(cam->dev, PTR_ERR(cam->xclk),
				     "failed to get xclk\n");

	for (unsigned int i = 0; i < ARRAY_SIZE(comma_cam_supply_names); i++)
		cam->supplies[i].supply = comma_cam_supply_names[i];

	ret = devm_regulator_bulk_get(cam->dev, ARRAY_SIZE(comma_cam_supply_names),
				      cam->supplies);
	if (ret)
		return dev_err_probe(cam->dev, ret, "failed to get supplies\n");

	ep = fwnode_graph_get_endpoint_by_id(dev_fwnode(cam->dev), 0, 0, 0);
	if (!ep)
		return dev_err_probe(cam->dev, -EINVAL, "missing OF graph endpoint\n");

	ret = v4l2_fwnode_endpoint_alloc_parse(ep, &bus_cfg);
	fwnode_handle_put(ep);
	if (ret)
		return ret;

	cam->data_lanes = bus_cfg.bus.mipi_csi2.num_data_lanes;
	v4l2_fwnode_endpoint_free(&bus_cfg);
	if (cam->data_lanes != 4)
		return dev_err_probe(cam->dev, -EINVAL,
				     "expected 4 data lanes, got %u\n",
				     cam->data_lanes);

	cam->reset_gpio = devm_gpiod_get_optional(cam->dev, "reset", GPIOD_OUT_HIGH);
	if (IS_ERR(cam->reset_gpio))
		return dev_err_probe(cam->dev, PTR_ERR(cam->reset_gpio),
				     "failed to get reset gpio\n");

	ret = comma_cam_power_on(cam->dev);
	if (ret)
		return ret;

	ret = comma_cam_identify(cam);
	if (ret)
		goto err_power_off;

	/* Include detected sensor name in subdev entity name for easy discovery */
	snprintf(cam->sd.name, sizeof(cam->sd.name), "%s %s",
		 cam->variant->name, dev_name(cam->dev));

	ret = comma_cam_init_controls(cam);
	if (ret)
		goto err_power_off;

	cam->sd.flags |= V4L2_SUBDEV_FL_HAS_DEVNODE;
	cam->sd.entity.function = MEDIA_ENT_F_CAM_SENSOR;
	cam->sd.internal_ops = &comma_cam_internal_ops;
	cam->pad.flags = MEDIA_PAD_FL_SOURCE;

	ret = media_entity_pads_init(&cam->sd.entity, 1, &cam->pad);
	if (ret)
		goto err_ctrl_free;

	cam->sd.state_lock = cam->handler.lock;
	ret = v4l2_subdev_init_finalize(&cam->sd);
	if (ret < 0)
		goto err_entity_cleanup;

	pm_runtime_set_active(cam->dev);
	pm_runtime_enable(cam->dev);

	ret = v4l2_async_register_subdev_sensor(&cam->sd);
	if (ret < 0)
		goto err_subdev_cleanup;

	pm_runtime_idle(cam->dev);
	return 0;

err_subdev_cleanup:
	v4l2_subdev_cleanup(&cam->sd);
	pm_runtime_disable(cam->dev);
	pm_runtime_set_suspended(cam->dev);
err_entity_cleanup:
	media_entity_cleanup(&cam->sd.entity);
err_ctrl_free:
	v4l2_ctrl_handler_free(&cam->handler);
err_power_off:
	comma_cam_power_off(cam->dev);
	return ret;
}

static void comma_cam_remove(struct i2c_client *client)
{
	struct v4l2_subdev *sd = i2c_get_clientdata(client);
	struct comma_cam *cam = to_comma_cam(sd);

	v4l2_async_unregister_subdev(sd);
	v4l2_subdev_cleanup(sd);
	media_entity_cleanup(&sd->entity);
	v4l2_ctrl_handler_free(&cam->handler);

	pm_runtime_disable(&client->dev);
	if (!pm_runtime_status_suspended(&client->dev)) {
		comma_cam_power_off(&client->dev);
		pm_runtime_set_suspended(&client->dev);
	}
}

static DEFINE_RUNTIME_DEV_PM_OPS(comma_cam_pm_ops, comma_cam_power_off,
				 comma_cam_power_on, NULL);

static const struct of_device_id comma_cam_of_match[] = {
	{ .compatible = "comma,cam-sensor" },
	{ /* sentinel */ }
};
MODULE_DEVICE_TABLE(of, comma_cam_of_match);

static struct i2c_driver comma_cam_i2c_driver = {
	.driver = {
		.name = "comma-cam-sensor",
		.of_match_table = comma_cam_of_match,
		.pm = pm_ptr(&comma_cam_pm_ops),
	},
	.probe = comma_cam_probe,
	.remove = comma_cam_remove,
};

module_i2c_driver(comma_cam_i2c_driver);

MODULE_DESCRIPTION("Comma Four / 3X OmniVision OS04C10/OX03C10 camera sensor driver");
MODULE_LICENSE("GPL");
