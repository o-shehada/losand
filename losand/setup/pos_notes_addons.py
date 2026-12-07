"""Add-on restriction field on Item + seed the free kitchen notes.

- Item.losand_addon_groups: Item Groups (one per line) an add-on may be sold with.
  Empty = any item (today's behaviour).
- Los Andalus Kitchen Note: the free notes the POS used to hard-code; seeded once.

Idempotent; runs on `bench migrate` (hooks.after_migrate).
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

POS_ITEM_VISIBILITY = "eval:doc.item_group === 'منتجات بيع'"

SEED_NOTES = ["بدون كاتشب", "بدون مايونيز", "بدون بصل", "بدون بيض", "بدون خس", "خبز محمص"]


def run():
	if not frappe.db.exists("Item Group", "POS Add-ons"):
		root = frappe.db.get_value("Item Group", {"parent_item_group": ["in", ["", None]]}, "name")
		frappe.get_doc({
			"doctype": "Item Group", "item_group_name": "POS Add-ons",
			"parent_item_group": root, "is_group": 0,
		}).insert(ignore_permissions=True)
	create_custom_fields(
		{
			"Item": [
				{
					"fieldname": "losand_addon_groups",
					"label": "Add-on Allowed Item Groups",
					"fieldtype": "Small Text",
					"insert_after": "item_group",
					"depends_on": "eval:doc.item_group=='POS Add-ons'",
					"description": "One Item Group per line. This add-on is offered only on items of these groups. Empty = any item.",
				}
			]
		}
	)
	if not frappe.db.count("Los Andalus Kitchen Note"):
		for note in SEED_NOTES:
			frappe.get_doc({"doctype": "Los Andalus Kitchen Note", "note": note, "enabled": 1}).insert(ignore_permissions=True)

	seed_item_options = not frappe.db.exists("Custom Field", "Item-losand_pos_extras")
	create_custom_fields(
		{
			"Item": [
				{
					"fieldname": "losand_pos_customization",
					"label": "POS Customization",
					"fieldtype": "Section Break",
					# Sits at the end of the Details tab, right after the image and
					# before the Description section (moved there in Customize Form,
					# 2026-12-05; mirrors that site's `field_order` Property Setter).
					"insert_after": "image",
					"depends_on": POS_ITEM_VISIBILITY,
				},
				{
					"fieldname": "losand_pos_extras",
					"label": "Paid Extras",
					"fieldtype": "Table",
					"options": "Los Andalus POS Extra",
					"insert_after": "losand_pos_customization",
					"depends_on": POS_ITEM_VISIBILITY,
				},
				{
					"fieldname": "losand_pos_notes",
					"label": "Free Notes",
					"fieldtype": "Table MultiSelect",
					"options": "Los Andalus POS Note Option",
					"insert_after": "losand_pos_extras",
					"depends_on": POS_ITEM_VISIBILITY,
				},
			]
		}
	)
	if seed_item_options:
		_seed_item_options()


def _seed_item_options():
	from losand.api.pos import ADDON_GROUP, _expanded_groups, _expanded_item_groups

	profile = frappe.db.get_value("POS Profile", {"name": "الظهرة", "disabled": 0})
	if not profile:
		return
	profile = frappe.get_doc("POS Profile", profile)
	groups = _expanded_item_groups(profile)
	items = frappe.get_all(
		"Item", filters={"disabled": 0, "is_sales_item": 1, "has_variants": 0, "is_fixed_asset": 0},
		fields=["name", "item_group", "losand_addon_groups"],
	)
	notes = frappe.get_all("Los Andalus Kitchen Note", filters={"enabled": 1}, pluck="name")
	prices = {}
	for price in frappe.get_all(
		"Item Price", filters={"price_list": profile.selling_price_list, "selling": 1},
		fields=["item_code", "price_list_rate"], order_by="creation asc",
	):
		prices.setdefault(price.item_code, price.price_list_rate)
	extras = []
	for item in items:
		if item.item_group == ADDON_GROUP and item.name in prices:
			restrictions = (item.losand_addon_groups or "").splitlines()
			extras.append((item.name, _expanded_groups("Item Group", [g.strip() for g in restrictions if g.strip()])))
	for item in items:
		if item.item_group == ADDON_GROUP or (groups and item.item_group not in groups):
			continue
		doc = frappe.get_doc("Item", item.name)
		for extra, allowed in extras:
			if not allowed or item.item_group in allowed:
				doc.append("losand_pos_extras", {"item": extra, "price": prices[extra]}).db_insert()
		for note in notes:
			doc.append("losand_pos_notes", {"kitchen_note": note}).db_insert()


def validate_item_extras(doc, method=None):
	seen = set()
	for row in doc.get("losand_pos_extras") or []:
		if row.item == doc.name or row.item in seen:
			frappe.throw(frappe._("Row {0}: Select a different paid extra for each row.").format(row.idx))
		if not frappe.db.exists("Item", {"name": row.item, "item_group": "POS Add-ons", "disabled": 0, "is_sales_item": 1}):
			frappe.throw(frappe._("Row {0}: Select an enabled sales item from POS Add-ons.").format(row.idx))
		seen.add(row.item)
