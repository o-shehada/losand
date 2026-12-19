// Picking a paid extra fills its price from the POS price list (still editable).
frappe.ui.form.on("Los Andalus POS Extra", {
	item(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		const item_code = row.item;
		if (!item_code) return;
		frappe.call("losand.api.pos.get_extra_price", { item_code }).then((r) => {
			if (row.item !== item_code) return; // changed again while loading
			frappe.model.set_value(cdt, cdn, "price", r.message);
			if (!r.message) {
				frappe.show_alert({ message: __("No price found for {0}. Enter it manually.", [item_code]), indicator: "orange" });
			}
		});
	},
});
