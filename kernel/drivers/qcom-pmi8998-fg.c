// SPDX-License-Identifier: GPL-2.0-only
/*
 * Minimal Qualcomm PMI8998 Fuel Gauge Gen3 telemetry driver.
 *
 * Exposes the PMI8998 FG_BATT_INFO voltage and current ADC registers
 * (SPMI USID 2, peripheral base 0x4100) as /sys/class/power_supply/bms
 * so userspace can read SoM rail power draw cleanly without debugfs.
 */

#include <linux/kernel.h>
#include <linux/math64.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/power_supply.h>
#include <linux/regmap.h>
#include <linux/slab.h>
#include <linux/spmi.h>
#include <linux/types.h>

#define PMI8998_FG_DEFAULT_BASE		0x4100

#define FG_BATT_INFO_PERPH_TYPE		0x04
#define FG_BATT_INFO_EXPECTED_TYPE	0x0d
#define FG_BATT_INFO_EXPECTED_SUBTYPE	0x11

/* 16-bit LE unsigned: 8.0 V / 65536 = 122.0703125 uV/LSB (125000 / 1024) */
#define FG_BATT_INFO_VBATT_LSB		0xa0
/* 16-bit LE signed two's complement: +/-16.0 A / 32768 = 488.28125 uA/LSB (500000 / 1024) */
#define FG_BATT_INFO_IBATT_LSB		0xa2

struct pmi8998_fg {
	struct device *dev;
	struct regmap *regmap;
	u32 base;
};

static int pmi8998_fg_read_uv(struct pmi8998_fg *fg, int *uv)
{
	u8 buf[2];
	u16 raw;
	int ret;

	ret = regmap_bulk_read(fg->regmap, fg->base + FG_BATT_INFO_VBATT_LSB,
			       buf, sizeof(buf));
	if (ret)
		return ret;

	raw = (u16)buf[0] | ((u16)buf[1] << 8);
	*uv = (int)(((u64)raw * 125000ULL) >> 10);
	return 0;
}

static int pmi8998_fg_read_ua(struct pmi8998_fg *fg, int *ua)
{
	u8 buf[2];
	s16 raw;
	int ret;

	ret = regmap_bulk_read(fg->regmap, fg->base + FG_BATT_INFO_IBATT_LSB,
			       buf, sizeof(buf));
	if (ret)
		return ret;

	raw = (s16)((u16)buf[0] | ((u16)buf[1] << 8));
	*ua = (int)div_s64((s64)raw * 500000LL, 1024);
	return 0;
}

static int pmi8998_fg_read_uw(struct pmi8998_fg *fg, int *uw)
{
	u8 buf[4];
	u16 raw_v;
	s16 raw_i;
	s64 uv, ua;
	int ret;

	ret = regmap_bulk_read(fg->regmap, fg->base + FG_BATT_INFO_VBATT_LSB,
			       buf, sizeof(buf));
	if (ret)
		return ret;

	raw_v = (u16)buf[0] | ((u16)buf[1] << 8);
	raw_i = (s16)((u16)buf[2] | ((u16)buf[3] << 8));
	uv = (s64)(((u64)raw_v * 125000ULL) >> 10);
	ua = div_s64((s64)raw_i * 500000LL, 1024);
	*uw = (int)div_s64(uv * ua, 1000000LL);
	return 0;
}

static int pmi8998_fg_verify_hw(struct device *dev, struct regmap *regmap, u32 base)
{
	u8 id[2];
	int ret;

	ret = regmap_bulk_read(regmap, base + FG_BATT_INFO_PERPH_TYPE, id, sizeof(id));
	if (ret)
		return ret;

	if (id[0] != FG_BATT_INFO_EXPECTED_TYPE ||
	    id[1] != FG_BATT_INFO_EXPECTED_SUBTYPE) {
		dev_err(dev, "unexpected FG_BATT_INFO id 0x%02x/0x%02x at 0x%x\n",
			id[0], id[1], base);
		return -ENODEV;
	}

	return 0;
}

static enum power_supply_property pmi8998_fg_props[] = {
	POWER_SUPPLY_PROP_PRESENT,
	POWER_SUPPLY_PROP_STATUS,
	POWER_SUPPLY_PROP_VOLTAGE_NOW,
	POWER_SUPPLY_PROP_CURRENT_NOW,
	POWER_SUPPLY_PROP_POWER_NOW,
};

static int pmi8998_fg_get_property(struct power_supply *psy,
				   enum power_supply_property psp,
				   union power_supply_propval *val)
{
	struct pmi8998_fg *fg = power_supply_get_drvdata(psy);

	switch (psp) {
	case POWER_SUPPLY_PROP_PRESENT:
		val->intval = 1;
		return 0;
	case POWER_SUPPLY_PROP_STATUS:
		val->intval = POWER_SUPPLY_STATUS_DISCHARGING;
		return 0;
	case POWER_SUPPLY_PROP_VOLTAGE_NOW:
		return pmi8998_fg_read_uv(fg, &val->intval);
	case POWER_SUPPLY_PROP_CURRENT_NOW:
		return pmi8998_fg_read_ua(fg, &val->intval);
	case POWER_SUPPLY_PROP_POWER_NOW:
		return pmi8998_fg_read_uw(fg, &val->intval);
	default:
		return -EINVAL;
	}
}

static const struct power_supply_desc pmi8998_fg_desc = {
	.name = "bms",
	.type = POWER_SUPPLY_TYPE_BATTERY,
	.properties = pmi8998_fg_props,
	.num_properties = ARRAY_SIZE(pmi8998_fg_props),
	.get_property = pmi8998_fg_get_property,
};

static int pmi8998_fg_probe(struct platform_device *pdev)
{
	struct power_supply_config psy_cfg = {};
	struct power_supply *psy;
	struct pmi8998_fg *fg;
	int ret, uv = 0, ua = 0;

	fg = devm_kzalloc(&pdev->dev, sizeof(*fg), GFP_KERNEL);
	if (!fg)
		return -ENOMEM;

	fg->dev = &pdev->dev;
	fg->regmap = dev_get_regmap(pdev->dev.parent, NULL);
	if (!fg->regmap)
		return dev_err_probe(&pdev->dev, -ENODEV, "missing parent regmap\n");

	ret = of_property_read_u32(pdev->dev.of_node, "reg", &fg->base);
	if (ret)
		fg->base = PMI8998_FG_DEFAULT_BASE;

	ret = pmi8998_fg_verify_hw(&pdev->dev, fg->regmap, fg->base);
	if (ret)
		return ret;

	psy_cfg.drv_data = fg;
	psy_cfg.fwnode = dev_fwnode(&pdev->dev);

	psy = devm_power_supply_register(&pdev->dev, &pmi8998_fg_desc, &psy_cfg);
	if (IS_ERR(psy))
		return dev_err_probe(&pdev->dev, PTR_ERR(psy),
				     "failed to register bms power supply\n");

	if (!pmi8998_fg_read_uv(fg, &uv) && !pmi8998_fg_read_ua(fg, &ua))
		dev_info(&pdev->dev, "registered bms (V=%d uV, I=%d uA)\n", uv, ua);

	return 0;
}

static const struct of_device_id pmi8998_fg_of_match[] = {
	{ .compatible = "qcom,pmi8998-fg" },
	{ }
};
MODULE_DEVICE_TABLE(of, pmi8998_fg_of_match);

static struct platform_driver pmi8998_fg_driver = {
	.probe = pmi8998_fg_probe,
	.driver = {
		.name = "qcom-pmi8998-fg",
		.of_match_table = pmi8998_fg_of_match,
	},
};

/*
 * Fallback for live kernels booted with a DTB predating the fuel-gauge@4100
 * child node: locate PMI8998 LSID0 via its existing pmi8998-charger sibling.
 */
static struct spmi_device *standalone_sdev;
static struct pmi8998_fg *standalone_fg;
static struct power_supply *standalone_psy;

static int __init pmi8998_fg_init(void)
{
	struct device_node *fg_np, *charger_np, *pmic_np;
	struct power_supply_config psy_cfg = {};
	struct spmi_device *sdev;
	struct regmap *regmap;
	struct pmi8998_fg *fg;
	struct power_supply *psy;
	int ret, uv = 0, ua = 0;

	ret = platform_driver_register(&pmi8998_fg_driver);
	if (ret)
		return ret;

	fg_np = of_find_compatible_node(NULL, NULL, "qcom,pmi8998-fg");
	if (fg_np) {
		bool avail = of_device_is_available(fg_np);

		of_node_put(fg_np);
		if (avail)
			return 0;
	}

	charger_np = of_find_compatible_node(NULL, NULL, "qcom,pmi8998-charger");
	if (!charger_np)
		return 0;

	pmic_np = of_get_parent(charger_np);
	of_node_put(charger_np);
	if (!pmic_np)
		return 0;

	sdev = spmi_find_device_by_of_node(pmic_np);
	of_node_put(pmic_np);
	if (!sdev)
		return 0;

	regmap = dev_get_regmap(&sdev->dev, NULL);
	if (!regmap) {
		put_device(&sdev->dev);
		return 0;
	}

	ret = pmi8998_fg_verify_hw(&sdev->dev, regmap, PMI8998_FG_DEFAULT_BASE);
	if (ret) {
		put_device(&sdev->dev);
		platform_driver_unregister(&pmi8998_fg_driver);
		return ret;
	}

	fg = kzalloc(sizeof(*fg), GFP_KERNEL);
	if (!fg) {
		put_device(&sdev->dev);
		platform_driver_unregister(&pmi8998_fg_driver);
		return -ENOMEM;
	}

	fg->dev = &sdev->dev;
	fg->regmap = regmap;
	fg->base = PMI8998_FG_DEFAULT_BASE;
	psy_cfg.drv_data = fg;

	psy = power_supply_register(&sdev->dev, &pmi8998_fg_desc, &psy_cfg);
	if (IS_ERR(psy)) {
		ret = PTR_ERR(psy);
		kfree(fg);
		put_device(&sdev->dev);
		platform_driver_unregister(&pmi8998_fg_driver);
		return ret;
	}

	standalone_sdev = sdev;
	standalone_fg = fg;
	standalone_psy = psy;

	if (!pmi8998_fg_read_uv(fg, &uv) && !pmi8998_fg_read_ua(fg, &ua))
		dev_info(&sdev->dev, "registered bms standalone (V=%d uV, I=%d uA)\n",
			 uv, ua);

	return 0;
}

static void __exit pmi8998_fg_exit(void)
{
	if (standalone_psy) {
		power_supply_unregister(standalone_psy);
		standalone_psy = NULL;
	}
	if (standalone_fg) {
		kfree(standalone_fg);
		standalone_fg = NULL;
	}
	if (standalone_sdev) {
		put_device(&standalone_sdev->dev);
		standalone_sdev = NULL;
	}
	platform_driver_unregister(&pmi8998_fg_driver);
}

module_init(pmi8998_fg_init);
module_exit(pmi8998_fg_exit);

MODULE_DESCRIPTION("Qualcomm PMI8998 Fuel Gauge Gen3 telemetry driver");
MODULE_LICENSE("GPL");
