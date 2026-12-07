import frappe


def execute():
	settings = "Los Andalus Manufacture Settings"
	field = "restrict_pos_cashier_desk"
	if field not in frappe.db.get_singles_dict(settings):
		frappe.db.set_single_value(settings, field, 1)
