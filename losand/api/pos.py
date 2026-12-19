from __future__ import annotations

import json

import frappe
from frappe import _

from losand.utils import cancel_as_system, submit_as_system
from frappe.utils import cint, flt, getdate

from losand.api.manufacture import _last_receipt_rate, _stock_map, _stock_rows, cfg
from losand.setup.publish_print_formats import RECEIPT_FORMAT_NAME

# The portal uses the standard ERPNext POS Profile as its single source of truth
# and submits server-side Sales Invoices.


def _require_login():
	if frappe.session.user == "Guest":
		frappe.throw(_("Login required"), frappe.PermissionError)


POS_MANAGER_ROLES = {"POS Manager", "System Manager"}


def _require_pos_manager():
	"""Gate for actions that reverse a submitted invoice's stock/GL impact
	(return, edit, delete) — any cashier can view history, only a supervisor
	can void or rewrite what already posted."""
	if not POS_MANAGER_ROLES & set(frappe.get_roles()):
		frappe.throw(_("Only a POS Manager can do this."), frappe.PermissionError)


def _resolve_pos_profile(name=None):
	"""The single POS access rule: a user works on a POS Profile only when listed in its
	`applicable_for_users`. No role is exempt, and an empty table admits nobody.
	Without a name, the user's default (else first) enabled profile is picked."""
	if name:
		if not frappe.db.exists("POS Profile", name):
			frappe.throw(_("POS Profile {0} does not exist.").format(name))
		if frappe.db.get_value("POS Profile", name, "disabled"):
			frappe.throw(_("POS Profile {0} is disabled.").format(name))
		if not frappe.db.exists(
			"POS Profile User", {"parent": name, "parenttype": "POS Profile", "user": frappe.session.user}
		):
			frappe.throw(_("POS Profile {0} is not assigned to this user.").format(name), frappe.PermissionError)
		return frappe.get_cached_doc("POS Profile", name)

	linked = frappe.get_all(
		"POS Profile User",
		filters={"user": frappe.session.user, "parenttype": "POS Profile"},
		fields=["parent", "default"],
		order_by="`default` desc, idx asc",
	)
	for row in linked:
		if not frappe.db.get_value("POS Profile", row.parent, "disabled"):
			return frappe.get_cached_doc("POS Profile", row.parent)

	frappe.throw(_("No POS Profile is assigned to this user."), frappe.PermissionError)


def _stamp_branch(doc, profile):
	"""Tag the document with the profile's Branch accounting dimension, so revenue
	(Sales Invoice) and stock movement (Stock Entry) are attributable to one branch —
	in our reports and in ERPNext's dimension-aware ones. No branch configured, or a
	doctype the dimension was not installed on: leave it alone."""
	branch = profile.get("losand_branch")
	if branch and doc.meta.has_field("branch") and not doc.get("branch"):
		doc.branch = branch
	# The profile's Cost Center owns every line, overriding ERPNext's company default
	# (one shared "Main"), so branch P&L / variance / waste split per branch. Call this
	# AFTER the item rows are appended. No cost center on the profile: leave the default.
	if profile.get("cost_center"):
		for row in doc.get("items") or []:
			row.cost_center = profile.cost_center
	return doc


def _expanded_groups(doctype, configured):
	"""Expand configured tree nodes to include descendants."""
	if not configured:
		return []

	groups = set()
	for group in configured:
		bounds = frappe.db.get_value(doctype, group, ["lft", "rgt"], as_dict=True)
		if not bounds:
			continue
		groups.update(
			frappe.get_all(
				doctype,
				filters=[["lft", ">=", bounds.lft], ["rgt", "<=", bounds.rgt]],
				pluck="name",
			)
		)
	return sorted(groups)


def _expanded_item_groups(profile):
	"""Profile item groups include their descendants, matching ERPNext POS."""
	return _expanded_groups("Item Group", [row.item_group for row in (profile.item_groups or [])])


@frappe.whitelist()
def get_pos_config(pos_profile=None):
	"""Return the standard ERPNext POS Profile settings used by the portal.

	Operational flags stay flat in the response so every POS screen consumes one
	source of truth. Accounting defaults are applied to the invoice server-side.
	"""
	_require_login()
	p = _resolve_pos_profile(pos_profile)
	symbol = frappe.db.get_value("Currency", p.currency, "symbol") or p.currency
	mop_types = {
		r.mode_of_payment: frappe.get_cached_value("Mode of Payment", r.mode_of_payment, "type")
		for r in p.payments
	}
	return {
		"pos_profile": p.name,
		"is_pos_manager": bool(POS_MANAGER_ROLES & set(frappe.get_roles())),
		"company": p.company,
		"warehouse": p.warehouse,
		"currency": p.currency,
		"currency_symbol": symbol,
		"price_list": p.selling_price_list,
		"customer": p.customer,
		"country": p.country,
		"disabled": bool(p.disabled),
		"company_address": p.company_address,
		"campaign": p.campaign,
		"applicable_users": [
			{"user": row.user, "default": bool(row.default)}
			for row in (p.applicable_for_users or [])
		],
		"payments": [
			{
				"mode_of_payment": r.mode_of_payment,
				"default": bool(r.default),
				"type": mop_types.get(r.mode_of_payment),
			}
			for r in p.payments
		],
		"item_groups": [r.item_group for r in (p.item_groups or [])],
		"customer_groups": [r.customer_group for r in (p.customer_groups or [])],
		"hide_images": bool(p.hide_images),
		"hide_unavailable_items": bool(p.hide_unavailable_items),
		"auto_add_item_to_cart": bool(p.auto_add_item_to_cart),
		"validate_stock_on_save": bool(p.validate_stock_on_save),
		"print_receipt_on_order_complete": bool(p.print_receipt_on_order_complete),
		"update_stock": bool(p.update_stock),
		"ignore_pricing_rule": bool(p.ignore_pricing_rule),
		"allow_rate_change": bool(p.allow_rate_change),
		"allow_discount_change": bool(p.allow_discount_change),
		"disable_grand_total_to_default_mop": bool(p.disable_grand_total_to_default_mop),
		"allow_partial_payment": bool(p.allow_partial_payment),
		# Resolved server-side so the clients don't each carry a default. Falls back to
		# our receipt, not ERPNext's stock "POS Invoice" (which is registered against the
		# POS Invoice doctype, not Sales Invoice).
		"print_format": p.print_format or RECEIPT_FORMAT_NAME,
		"letter_head": p.letter_head,
		"terms_and_conditions": p.tc_name,
		"print_heading": p.select_print_heading,
		"taxes_and_charges": p.taxes_and_charges,
		"tax_category": p.tax_category,
		"apply_discount_on": p.apply_discount_on,
		"disable_rounded_total": bool(p.disable_rounded_total),
		"write_off_account": p.write_off_account,
		"write_off_cost_center": p.write_off_cost_center,
		"write_off_limit": float(p.write_off_limit or 0),
		"account_for_change_amount": p.account_for_change_amount,
		"income_account": p.income_account,
		"expense_account": p.expense_account,
		"cost_center": p.cost_center,
		"project": p.project,
	}


@frappe.whitelist()
def get_products(pos_profile=None, item_group=None, search=None):
	"""Sellable items for the register, with price (POS Profile price list) and
	stock (POS Profile warehouse). Categories = the Final Product Classifications
	present; unclassified items have no tab and show only under "all"."""
	_require_login()
	p = _resolve_pos_profile(pos_profile)
	price_list = p.selling_price_list
	warehouse = p.warehouse
	allowed_groups = _expanded_item_groups(p)

	filters = [
		["disabled", "=", 0],
		["is_sales_item", "=", 1],
		["has_variants", "=", 0],
		["is_fixed_asset", "=", 0],
	]
	if item_group and item_group != "all":
		if allowed_groups and item_group not in allowed_groups:
			return {"categories": [], "products": []}
		filters.append(["item_group", "=", item_group])
	elif allowed_groups:
		filters.append(["item_group", "in", allowed_groups])
	if search:
		filters.append(["item_name", "like", f"%{search}%"])

	items = frappe.get_all(
		"Item",
		filters=filters,
		fields=["item_code", "item_name", "item_group", "image", "stock_uom", "is_stock_item",
			"custom_final_product_classification"],
		order_by="item_name asc",
	)
	codes = [i.item_code for i in items]

	price_map = {}
	if codes and price_list:
		for pr in frappe.get_all(
			"Item Price",
			filters={"price_list": price_list, "selling": 1, "item_code": ["in", codes]},
			fields=["item_code", "price_list_rate"],
		):
			price_map.setdefault(pr.item_code, pr.price_list_rate)

	# A profile with update_stock=0 sells without touching the ledger: there is no stock
	# to read, and hide_unavailable_items would otherwise hide every item at zero qty.
	track_stock = bool(p.update_stock)
	stock = _stock_map(codes, warehouse) if warehouse and track_stock else {}

	products = []
	for i in items:
		available_qty = float(stock.get(i.item_code, {}).get("qty") or 0) if track_stock else None
		if track_stock and p.hide_unavailable_items and i.is_stock_item and available_qty <= 0:
			continue
		products.append({
			"id": i.item_code,
			"name": i.item_name,
			"category": i.custom_final_product_classification,
			"price": float(price_map.get(i.item_code) or 0),
			"img": None if p.hide_images else i.image,
			"uom": i.stock_uom,
			"is_stock_item": bool(i.is_stock_item),
			"available_qty": available_qty,
		})

	options = _item_customizations([product["id"] for product in products], p)
	for product in products:
		product.update(options[product["id"]])
	groups = sorted({product["category"] for product in products if product["category"]})
	categories = [{"key": g, "label": g} for g in groups]
	return {"categories": categories, "products": products}


# ---------------------------------------------------------------------------
# Phase 1 — POS shift gate + order submission (server-side Sales Invoice)
# ---------------------------------------------------------------------------
def _open_shift():
	"""The current user's open POS Opening Entry (native ERPNext) that has not been
	closed by a Los Andalus POS Closing, or None."""
	rows = frappe.get_all(
		"POS Opening Entry",
		filters={"user": frappe.session.user, "pos_closing_entry": ["in", ["", None]], "docstatus": 1},
		fields=["name", "company", "pos_profile", "period_start_date"],
		order_by="period_start_date desc",
	)
	for r in rows:
		if not frappe.db.exists("Los Andalus POS Closing", {"opening_entry": r.name}):
			return r
	return None


def _serialize(doctype, name):
	"""Make concurrent requests on the same record run one after another: a double tap or a
	retried request waits here until the first one has finished, then sees its result.

	Call it before the request writes anything. The commit ends the current read snapshot,
	which would otherwise hide what the first request saved. The lock is released when
	Frappe commits or rolls back this request."""
	frappe.db.commit()
	frappe.db.get_value(doctype, name, "name", for_update=True)


ADDON_GROUP = "POS Add-ons"  # business-data Item Group — whatever Items live here are the paid add-ons


def _item_customizations(codes, profile):
	options = {code: {"extras": [], "notes": []} for code in codes}
	if not options:
		return options

	extra_rows = frappe.get_all(
		"Los Andalus POS Extra",
		filters={"parenttype": "Item", "parentfield": "losand_pos_extras", "parent": ["in", codes]},
		fields=["parent", "item", "price"], order_by="idx asc",
	)
	extra_codes = list({row.item for row in extra_rows})
	if extra_codes:
		extras = {
			item.name: item
			for item in frappe.get_all(
				"Item", filters={"name": ["in", extra_codes], "item_group": ADDON_GROUP,
								 "disabled": 0, "is_sales_item": 1},
				fields=["name", "item_name", "is_stock_item"],
			)
		}
		stock = _stock_map(extra_codes, profile.warehouse) if profile.update_stock and profile.warehouse else {}
		for row in extra_rows:
			item = extras.get(row.item)
			if not item:
				continue
			if (profile.update_stock and profile.hide_unavailable_items and item.is_stock_item
				and flt(stock.get(row.item, {}).get("qty")) <= 0):
				continue
			options[row.parent]["extras"].append({
				"id": row.item, "item_code": row.item, "name": item.item_name, "price": flt(row.price),
			})

	note_rows = frappe.get_all(
		"Los Andalus POS Note Option",
		filters={"parenttype": "Item", "parentfield": "losand_pos_notes", "parent": ["in", codes]},
		fields=["parent", "kitchen_note"], order_by="idx asc",
	)
	if note_rows:
		notes = dict(frappe.get_all(
			"Los Andalus Kitchen Note",
			filters={"enabled": 1, "name": ["in", list({row.kitchen_note for row in note_rows})]},
			fields=["name", "note"], as_list=True,
		))
		for row in note_rows:
			if row.kitchen_note in notes:
				options[row.parent]["notes"].append(notes[row.kitchen_note])
	return options


@frappe.whitelist()
def get_extras(pos_profile=None):
	"""Paid add-on items (extra cheese, bacon…) = real Items in the add-on group,
	priced from the profile price list. Empty if the group/items are not set up —
	the register then keeps add-on checkout blocked rather than guessing a price."""
	_require_login()
	p = _resolve_pos_profile(pos_profile)
	if not frappe.db.exists("Item Group", ADDON_GROUP):
		return []
	allowed_groups = _expanded_item_groups(p)
	if allowed_groups and ADDON_GROUP not in allowed_groups:
		return []
	items = frappe.get_all(
		"Item",
		filters={"item_group": ADDON_GROUP, "disabled": 0, "is_sales_item": 1},
		fields=["item_code", "item_name", "stock_uom", "is_stock_item", "losand_addon_groups"],
		order_by="item_name asc",
	)
	codes = [i.item_code for i in items]
	price_map = {}
	if codes and p.selling_price_list:
		for pr in frappe.get_all(
			"Item Price",
			filters={"price_list": p.selling_price_list, "selling": 1, "item_code": ["in", codes]},
			fields=["item_code", "price_list_rate"],
		):
			price_map.setdefault(pr.item_code, pr.price_list_rate)
	stock = _stock_map(codes, p.warehouse) if p.warehouse else {}
	extras = []
	for item in items:
		available_qty = float(stock.get(item.item_code, {}).get("qty") or 0)
		if p.hide_unavailable_items and item.is_stock_item and available_qty <= 0:
			continue
		extras.append(
			{
				"id": item.item_code,
				"item_code": item.item_code,
				"name": item.item_name,
				"price": float(price_map.get(item.item_code) or 0),
				"uom": item.stock_uom,
				"available_qty": available_qty,
				# Item Groups this add-on may be sold with; empty = any item.
				"groups": _expanded_groups("Item Group", [g.strip() for g in (item.losand_addon_groups or "").splitlines() if g.strip()]),
			}
		)
	return extras


@frappe.whitelist()
def get_notes():
	"""Free kitchen notes (no price, no stock) offered on the customize sheet."""
	_require_login()
	_resolve_pos_profile()
	return frappe.get_all("Los Andalus Kitchen Note", filters={"enabled": 1}, order_by="note asc", pluck="note")


GIFT_MODE = "Gift Card"  # Mode of Payment used to tender a redeemed gift card


@frappe.whitelist()
def check_gift_card(code):
	"""Look up a gift card by its code — returns its redeemable balance, or errors."""
	_require_login()
	_resolve_pos_profile()
	gc = frappe.db.get_value(
		"Los Andalus Gift Card", {"card_no": code, "is_active": 1}, ["card_no", "balance"], as_dict=True
	)
	if not gc:
		frappe.throw(_("Invalid or inactive gift card."))
	return {"card_no": gc.card_no, "balance": float(gc.balance or 0)}


def _ensure_gift_mode(company):
	"""Ensure a 'Gift Card' Mode of Payment exists, backed by a liability account for
	the company (redemption debits the prepaid gift-card liability)."""
	abbr = frappe.db.get_value("Company", company, "abbr")
	acc_name = f"Gift Card Liability - {abbr}"
	if not frappe.db.exists("Account", acc_name):
		parent = frappe.db.get_value(
			"Account", {"company": company, "account_name": "Current Liabilities", "is_group": 1}, "name"
		) or frappe.db.get_value("Account", {"company": company, "root_type": "Liability", "is_group": 1}, "name")
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "Gift Card Liability",
				"company": company,
				"parent_account": parent,
				"root_type": "Liability",
				"is_group": 0,
			}
		).insert(ignore_permissions=True)
	if not frappe.db.exists("Mode of Payment", GIFT_MODE):
		frappe.get_doc(
			{
				"doctype": "Mode of Payment",
				"mode_of_payment": GIFT_MODE,
				"type": "General",
				"accounts": [{"company": company, "default_account": acc_name}],
			}
		).insert(ignore_permissions=True)
	else:
		mop = frappe.get_doc("Mode of Payment", GIFT_MODE)
		if not any(a.company == company for a in mop.accounts):
			mop.append("accounts", {"company": company, "default_account": acc_name})
			mop.save(ignore_permissions=True)
	return acc_name


@frappe.whitelist()
def check_opening_shift():
	"""Gate for entering the POS: returns the open shift or None."""
	_require_login()
	shift = _open_shift()
	_resolve_pos_profile(shift and shift.get("pos_profile"))
	return shift


@frappe.whitelist(methods=["POST"])
def create_opening_shift(pos_profile, company, balances):
	"""Open the till — POS Opening Entry with opening cash per mode of payment."""
	_require_login()
	if isinstance(balances, str):
		balances = json.loads(balances)
	_serialize("User", frappe.session.user)  # a double tap must not open two tills
	existing = _open_shift()
	if existing:
		_resolve_pos_profile(existing.get("pos_profile"))
		return existing
	profile = _resolve_pos_profile(pos_profile)
	if company != profile.company:
		frappe.throw(_("Company must match POS Profile {0}.").format(profile.name))
	allowed_modes = {row.mode_of_payment for row in profile.payments}
	for balance in balances:
		if balance.get("mode_of_payment") not in allowed_modes:
			frappe.throw(
				_("Payment method {0} is not allowed by POS Profile {1}.").format(
					balance.get("mode_of_payment"), profile.name
				)
			)
	doc = frappe.get_doc(
		{
			"doctype": "POS Opening Entry",
			"period_start_date": frappe.utils.now_datetime(),
			"posting_date": frappe.utils.getdate(),
			"user": frappe.session.user,
			"pos_profile": profile.name,
			"company": profile.company,
			"balance_details": [
				{"mode_of_payment": b["mode_of_payment"], "opening_amount": flt(b.get("opening_amount"))}
				for b in balances
			],
		}
	)
	doc.flags.ignore_permissions = True
	doc.submit()
	return {"name": doc.name, "company": doc.company, "pos_profile": doc.pos_profile}


def _resolve_customer(profile):
	"""POS Profile customer, else a Walk-In Customer (created once if missing)."""
	allowed_groups = _expanded_groups(
		"Customer Group", [row.customer_group for row in (profile.customer_groups or [])]
	)
	if profile.customer:
		customer_group = frappe.db.get_value("Customer", profile.customer, "customer_group")
		if allowed_groups and customer_group not in allowed_groups:
			frappe.throw(
				_("Default customer {0} is outside the customer groups allowed by POS Profile {1}.").format(
					profile.customer, profile.name
				)
			)
		return profile.customer

	if allowed_groups:
		customer = frappe.get_all(
			"Customer",
			filters={"disabled": 0, "customer_group": ["in", allowed_groups]},
			order_by="customer_name asc",
			limit=1,
			pluck="name",
		)
		if customer:
			return customer[0]
		frappe.throw(_("No enabled customer exists in the customer groups allowed by POS Profile {0}.").format(profile.name))

	name = "Walk-In Customer"
	if not frappe.db.exists("Customer", name):
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": name,
				"customer_group": "All Customer Groups",
				"territory": "All Territories",
				"customer_type": "Individual",
			}
		).insert(ignore_permissions=True)
	return name


def _order_result(si, idempotent=False, gift_applied=0.0):
	payable_total = flt(si.rounded_total) or flt(si.grand_total)
	return {
		"name": si.name,
		"net_total": float(si.net_total or 0),
		"taxes": float(si.total_taxes_and_charges or 0),
		"grand_total": float(si.grand_total or 0),
		"rounded_total": float(si.rounded_total or si.grand_total or 0),
		"payable_total": float(payable_total),
		"paid_amount": float(si.paid_amount or 0),
		"change_amount": float(si.change_amount or 0),
		"gift_applied": float(gift_applied or 0),
		"idempotent": idempotent,
	}


def _append_cart_items(invoice, cart, profile, *, submitting=False):
	codes = list({line.get("item_code") or line.get("id") for line in cart if line.get("extras") or line.get("notes")})
	options = _item_customizations(codes, profile)
	configured_rates = {}

	def append(code, qty, rate=None, note=None, *, extra=False):
		if submitting and profile.update_stock:
			allocations = _stock_rows(code, profile.warehouse, qty)
		else:
			if profile.update_stock and profile.validate_stock_on_save:
				_stock_rows(code, profile.warehouse, qty)
			allocations = [(None, qty)]
		for batch_no, quantity in allocations:
			row = {"item_code": code, "qty": quantity}
			if rate is not None:
				row.update(rate=rate, price_list_rate=rate)
			if batch_no:
				row.update(use_serial_batch_fields=1, batch_no=batch_no, warehouse=profile.warehouse)
			if note:
				row["losand_kitchen_note"] = note
			item = invoice.append("items", row)
			if extra:
				configured_rates[id(item)] = rate

	for line in cart:
		code = line.get("item_code") or line.get("id")
		qty = flt(line.get("qty", 1))
		rate = line.get("rate")
		if not code or qty <= 0 or not frappe.db.exists("Item", code):
			frappe.throw(_("Invalid cart line."))
		if rate is not None and not profile.allow_rate_change:
			frappe.throw(_("Rate changes are not allowed by POS Profile {0}.").format(profile.name))
		choices = options.get(code, {"notes": [], "extras": []})
		notes = line.get("notes") or []
		if any(note not in choices["notes"] for note in notes):
			frappe.throw(_("A kitchen note is no longer available for item {0}. Reload the POS and select it again.").format(code))
		append(code, qty, flt(rate) if rate is not None else None, "، ".join(dict.fromkeys(notes)) or line.get("note"))

		prices = {extra["item_code"]: extra["price"] for extra in choices["extras"]}
		seen = set()
		for extra in line.get("extras") or []:
			extra_code = extra.get("item_code")
			extra_qty = flt(extra.get("qty"))
			if extra_code not in prices or extra_code in seen or not (0 < extra_qty <= qty):
				frappe.throw(_("Invalid paid extra {0} for item {1}. Reload the POS and select it again.").format(extra_code, code))
			seen.add(extra_code)
			append(extra_code, extra_qty, prices[extra_code], extra=True)

	if configured_rates:
		_preserve_extra_rates(invoice, configured_rates)


def _preserve_extra_rates(invoice, rates):
	"""Keep configured extra prices through ERPNext item defaults and invoice validation."""
	set_details = invoice.set_missing_item_details
	apply_rule = invoice.apply_pricing_rule_on_items
	set_rule_details = invoice.set_pricing_rule_details

	def apply_pricing_rule(item, args):
		if id(item) not in rates:
			apply_rule(item, args)

	def record_pricing_rule(item, args):
		if id(item) not in rates:
			set_rule_details(item, args)

	def set_item_details(for_validate=False):
		set_details(for_validate)
		for item in invoice.items:
			if id(item) in rates:
				item.rate = item.price_list_rate = rates[id(item)]
				item.discount_amount = item.discount_percentage = 0
				item.margin_type = None
				item.margin_rate_or_amount = 0
				item.pricing_rules = None

	invoice.apply_pricing_rule_on_items = apply_pricing_rule
	invoice.set_pricing_rule_details = record_pricing_rule
	invoice.set_missing_item_details = set_item_details


def _draft_invoice(cart, discount, p):
	"""The cart priced exactly as checkout would, as an unsaved Sales Invoice."""
	si = frappe.new_doc("Sales Invoice")
	si.is_pos = 1
	si.update_stock = cint(p.update_stock)
	si.pos_profile = p.name
	si.company = p.company
	si.customer = _resolve_customer(p)
	si.selling_price_list = p.selling_price_list
	si.currency = p.currency
	if p.warehouse:
		si.set_warehouse = p.warehouse

	si.ignore_pricing_rule = p.ignore_pricing_rule
	_append_cart_items(si, cart, p)

	disc = flt(discount)
	if disc > 0:
		if not p.allow_discount_change:
			frappe.throw(_("Discount changes are not allowed by POS Profile {0}.").format(p.name))
		si.apply_discount_on = p.apply_discount_on or "Grand Total"
		si.discount_amount = disc

	si.flags.ignore_permissions = True
	si.set_missing_values()
	si.calculate_taxes_and_totals()
	return si


@frappe.whitelist()
def preview_order(cart, discount=0, pos_profile=None):
	"""Calculate the cart with the active profile without writing a document.

	This keeps taxes, pricing rules, discount basis, and rounded totals shown in
	the custom UI aligned with the Sales Invoice that checkout will submit.
	"""
	_require_login()
	if isinstance(cart, str):
		cart = json.loads(cart)

	si = _draft_invoice(cart, discount, _resolve_pos_profile(pos_profile))
	return {
		"net_total": float(si.net_total or 0),
		"taxes": float(si.total_taxes_and_charges or 0),
		"grand_total": float(si.grand_total or 0),
		"rounded_total": float(si.rounded_total or si.grand_total or 0),
	}


@frappe.whitelist(methods=["POST"])
def submit_order(
	cart, payments, discount=0, pos_profile=None, request_id=None, table=None, gift_card=None, amended_from=None
):
	"""Build and submit a POS Sales Invoice using the active POS Profile.

	Client rates and discounts are accepted only when their corresponding profile
	permissions are enabled; all other pricing and accounting defaults are server
	derived.
	"""
	_require_login()
	if isinstance(cart, str):
		cart = json.loads(cart)
	if isinstance(payments, str):
		payments = json.loads(payments)

	shift = _open_shift()
	if not shift:
		frappe.throw(_("Open a POS shift before selling."))

	p = _resolve_pos_profile(pos_profile or shift.get("pos_profile"))
	_serialize("POS Opening Entry", shift["name"])
	if not _open_shift():
		frappe.throw(_("Open a POS shift before selling."))

	# Idempotency: check-first (blocks double-click / retry) — the primary guard.
	if request_id:
		existing = frappe.db.get_value("Sales Invoice", {"losand_pos_request_id": request_id, "owner": frappe.session.user}, "name")
		if existing:
			return _order_result(frappe.get_doc("Sales Invoice", existing), idempotent=True)

	si = frappe.new_doc("Sales Invoice")
	si.is_pos = 1
	si.update_stock = cint(p.update_stock)
	si.pos_profile = p.name
	si.company = p.company
	si.customer = _resolve_customer(p)
	si.selling_price_list = p.selling_price_list
	si.currency = p.currency
	if p.warehouse:
		si.set_warehouse = p.warehouse
	_stamp_branch(si, p)
	if request_id:
		si.losand_pos_request_id = request_id
	if table:
		si.po_no = table  # ponytail: stash dine-in table on po_no until a real field exists
	if amended_from:
		# Re-key of an invoice the supervisor cancelled via edit_invoice. Frappe checks
		# the source is really cancelled (Document.validate_amended_from) and names this
		# one <original>-1, so don't re-validate here.
		si.amended_from = amended_from

	for fieldname in (
		"account_for_change_amount",
		"apply_discount_on",
		"campaign",
		"company_address",
		"cost_center",
		"disable_rounded_total",
		"ignore_pricing_rule",
		"letter_head",
		"project",
		"select_print_heading",
		"tax_category",
		"taxes_and_charges",
		"tc_name",
		"write_off_account",
		"write_off_cost_center",
	):
		if si.meta.has_field(fieldname):
			si.set(fieldname, p.get(fieldname))

	_append_cart_items(si, cart, p, submitting=True)
	if not si.get("items"):
		frappe.throw(_("Cart is empty."))

	disc = flt(discount)
	if disc > 0:
		if not p.allow_discount_change:
			frappe.throw(_("Discount changes are not allowed by POS Profile {0}.").format(p.name))
		si.apply_discount_on = p.apply_discount_on or "Grand Total"
		si.discount_amount = disc  # ERPNext's flat additional-discount field

	si.flags.ignore_permissions = True
	si.set_missing_values()
	_stamp_branch(si, p)  # rows exist now: pin the profile's Cost Center on each
	si.calculate_taxes_and_totals()

	# Payments: gift card is tendered first (min of balance and total), the selected
	# mode covers the rest. Split is computed against the SERVER grand_total, so it is
	# correct regardless of what the client showed.
	gc = None
	gift_applied = 0.0
	if gift_card:
		gc = frappe.db.get_value(
			"Los Andalus Gift Card", {"card_no": gift_card, "is_active": 1}, ["name", "balance"],
			as_dict=True, for_update=True,  # another till must not spend the same balance
		)
		if not gc:
			frappe.throw(_("Invalid or inactive gift card."))
		payable_total = flt(si.rounded_total) or flt(si.grand_total)
		gift_applied = min(flt(gc.balance), payable_total)
		if gift_applied > 0:
			_ensure_gift_mode(si.company)
			si.append("payments", {"mode_of_payment": GIFT_MODE, "amount": gift_applied})

	payable_total = flt(si.rounded_total) or flt(si.grand_total)
	remaining = payable_total - gift_applied
	if remaining > 0:
		allowed_modes = {row.mode_of_payment for row in p.payments}
		default_mode = next((row.mode_of_payment for row in p.payments if row.default), None)
		requested = payments or ([{"mode_of_payment": default_mode}] if default_mode else [])
		if not requested:
			frappe.throw(_("No payment method is configured in POS Profile {0}.").format(p.name))

		amounts_supplied = any(row.get("amount") not in (None, "") for row in requested)
		for index, payment in enumerate(requested):
			mode = payment.get("mode_of_payment")
			if mode not in allowed_modes:
				frappe.throw(_("Payment method {0} is not allowed by POS Profile {1}.").format(mode, p.name))
			amount = flt(payment.get("amount")) if amounts_supplied else (remaining if index == 0 else 0)
			if amount > 0:
				si.append("payments", {"mode_of_payment": mode, "amount": amount})

		paid = sum(flt(row.amount) for row in si.payments)
		if paid + 1e-9 < payable_total and not p.allow_partial_payment:
			frappe.throw(_("Partial payment is not allowed by POS Profile {0}.").format(p.name))

	si.insert(ignore_permissions=True)  # validate() recomputes paid/change from payments
	submit_as_system(si)
	# Decrement the card only after the invoice is submitted; an earlier failure rolls
	# back with the transaction (no commit yet), so the balance is never lost.
	if gc and gift_applied > 0:
		frappe.db.set_value("Los Andalus Gift Card", gc.name, "balance", flt(gc.balance) - gift_applied)
	return _order_result(si, gift_applied=gift_applied)


# ---------------------------------------------------------------------------
# Phase 3 — inventory ops: stocktake (Stock Reconciliation) + receiving (Stock Entry)
# ---------------------------------------------------------------------------
def _inv_warehouse(profile, warehouse=None):
	"""Every POS inventory screen looks at the BRANCH warehouse on the POS Profile:
	goods arrive there by transfer (استلام الطلبات) and leave it by the end-of-day
	count (الجرد اليومي). The factory's own store (cfg().source) belongs to the
	manufacture app, not to a branch."""
	if warehouse and warehouse != profile.warehouse:
		frappe.throw(
			_("Warehouse {0} does not belong to POS Profile {1}.").format(warehouse, profile.name),
			frappe.PermissionError,
		)
	wh = profile.warehouse
	if not wh:
		frappe.throw(_("POS Profile {0} has no warehouse.").format(profile.name))
	return wh


def _item_rows(codes, wh):
	"""Item codes → stocktake-shaped rows with their live qty in `wh`."""
	stock = _stock_map(codes, wh) if codes else {}
	items = (
		frappe.get_all(
			"Item",
			filters={"item_code": ["in", codes], "disabled": 0, "is_stock_item": 1},
			fields=["item_code", "item_name", "item_group", "stock_uom", "has_batch_no", "safety_stock"],
			order_by="item_name asc",
		)
		if codes
		else []
	)
	return [
		{
			"id": i.item_code,
			"name": i.item_name,
			"category": i.item_group,
			"uom": i.stock_uom,
			"system_qty": float((stock.get(i.item_code) or {}).get("qty") or 0),
			"warn": float(i.safety_stock or 0),  # reorder/low-stock threshold, if set
			"batched": bool(i.has_batch_no),
		}
		for i in items
	]


def _profile_items(profile, fieldname):
	"""Item codes configured in one of the POS Profile pickers (see
	losand/setup/pos_profile_fields.py). Empty = no restriction."""
	return [row.item for row in (profile.get(fieldname) or []) if row.item]


@frappe.whitelist()
def get_inventory(warehouse=None, pos_profile=None):
	"""Everything the branch warehouse holds, with its system qty."""
	_require_login()
	wh = _inv_warehouse(_resolve_pos_profile(pos_profile), warehouse)
	codes = frappe.get_all("Bin", filters={"warehouse": wh}, pluck="item_code")
	return {"warehouse": wh, "items": _item_rows(codes, wh)}


@frappe.whitelist()
def get_stocktake_items(pos_profile=None, warehouse=None):
	"""The end-of-day count sheet: everything the branch warehouse holds, listed with
	what the system still thinks is left. No picker to configure — a branch counts
	what it has, and an item it never received simply has no Bin row here."""
	_require_login()
	p = _resolve_pos_profile(pos_profile)
	wh = _inv_warehouse(p, warehouse)
	codes = frappe.get_all("Bin", filters={"warehouse": wh}, pluck="item_code")
	return {"warehouse": wh, "items": _item_rows(codes, wh)}


@frappe.whitelist()
def get_waste_items(pos_profile=None):
	"""Ready products that can be written off as هالك — exactly the POS Profile's
	`losand_waste_items`. An EMPTY picker lists nothing: waste is opt-in per branch,
	unlike the count sheet which lists whatever the warehouse holds."""
	_require_login()
	p = _resolve_pos_profile(pos_profile)
	if not p.warehouse:
		frappe.throw(_("POS Profile {0} has no warehouse.").format(p.name))
	allowed = _profile_items(p, "losand_waste_items")
	return {"warehouse": p.warehouse, "items": _item_rows(allowed, p.warehouse) if allowed else []}


@frappe.whitelist(methods=["POST"])
def save_stocktake(counts, warehouse=None, pos_profile=None):
	"""End-of-day count of the branch warehouse → adjust each counted item to its
	counted qty by posting the
	DIFFERENCE: Material Issue (FEFO across batches) for shortages, Material Receipt
	for surplus. Batch-capable — shortages consume existing batches, surplus lands in
	a new one. Difference is valued against the Stock Adjustment account.
	ponytail: a difference Stock Entry, not a formal Stock Reconciliation — chosen
	because every store item is batch-tracked and a per-item total can't drive
	reconciliation without per-batch input. Per-batch stocktake is the audit-grade upgrade."""
	_require_login()
	if isinstance(counts, str):
		counts = json.loads(counts)
	p = _resolve_pos_profile(pos_profile)
	wh = _inv_warehouse(p, warehouse)
	_serialize("Warehouse", wh)  # a repeated count must see the first one's adjustment
	company = frappe.db.get_value("Warehouse", wh, "company") or p.company or cfg().company
	adj = cfg().clearing or frappe.db.get_value(
		"Account", {"company": company, "account_type": "Stock Adjustment", "is_group": 0}, "name"
	)

	shortages, surplus = [], []
	detail = []
	counted_n = 0
	for c in counts:
		code = c.get("item_code") or c.get("id")
		counted = c.get("counted")
		if not code or counted in (None, ""):
			continue
		if not frappe.db.exists("Item", code):
			frappe.throw(_("Unknown item: {0}").format(code))
		counted_n += 1
		system = flt(frappe.db.get_value("Bin", {"item_code": code, "warehouse": wh}, "actual_qty") or 0)
		diff = flt(counted) - system
		detail.append({"item": code, "system": system, "counted": flt(counted), "diff": diff})
		if abs(diff) < 1e-9:
			continue
		(surplus if diff > 0 else shortages).append((code, abs(diff)))

	entries = []
	short_value = surplus_value = 0.0
	if shortages:
		se = frappe.new_doc("Stock Entry")
		se.stock_entry_type = "Material Issue"
		se.company = company
		se.from_warehouse = wh
		for code, q in shortages:
			for batch_no, qq in _stock_rows(code, wh, q):
				row = {"item_code": code, "qty": qq, "s_warehouse": wh, "expense_account": adj}
				if batch_no:
					row.update({"use_serial_batch_fields": 1, "batch_no": batch_no})
				se.append("items", row)
		_stamp_branch(se, p)
		se.flags.ignore_permissions = True
		se.insert(ignore_permissions=True)
		submit_as_system(se)
		entries.append(se.name)
		short_value = flt(se.total_amount)
	if surplus:
		se = frappe.new_doc("Stock Entry")
		se.stock_entry_type = "Material Receipt"
		se.company = company
		se.to_warehouse = wh
		for code, q in surplus:
			row = {"item_code": code, "qty": q, "t_warehouse": wh, "expense_account": adj}
			rate = _last_receipt_rate(code, wh)
			if rate:
				row["basic_rate"] = rate
			if frappe.db.get_value("Item", code, "has_batch_no"):
				row["use_serial_batch_fields"] = 1
			se.append("items", row)
		_stamp_branch(se, p)
		se.flags.ignore_permissions = True
		se.insert(ignore_permissions=True)
		submit_as_system(se)
		entries.append(se.name)
		surplus_value = flt(se.total_amount)

	if not counted_n:
		frappe.throw(_("Nothing was counted."))
	# The count itself is the record the shift close checks for — a perfect count
	# (no differences, no Stock Entry) must still count as done.
	frappe.get_doc(
		{
			"doctype": "Los Andalus Stocktake",
			"pos_profile": p.name,
			"warehouse": wh,
			"user": frappe.session.user,
			"counted_items": counted_n,
			"variance_items": len(shortages) + len(surplus),
			"shortage_value": short_value,
			"surplus_value": surplus_value,
			"entries": ", ".join(entries),
			"details": json.dumps(detail, ensure_ascii=False),
		}
	).insert(ignore_permissions=True)
	return {"entries": entries, "counted": counted_n}


@frappe.whitelist(methods=["POST"])
def save_waste(items, pos_profile=None):
	"""Write off READY items spoiled at the branch — a burnt burger, a spilled sauce.

	Posts one Material Issue out of the POS/FG warehouse (where finished goods live),
	FEFO across batches, valued against the Stock Adjustment account — the same
	mechanism save_stocktake uses for a shortage, but the loss is declared up front
	instead of inferred from a count.

	Note: the stocktake above this counts the raw-material store; waste is a separate
	warehouse, so the two never fight over the same qty.
	"""
	_require_login()
	if isinstance(items, str):
		items = json.loads(items)
	p = _resolve_pos_profile(pos_profile)
	wh = p.warehouse
	if not wh:
		frappe.throw(_("POS Profile {0} has no warehouse.").format(p.name))
	company = frappe.db.get_value("Warehouse", wh, "company") or p.company
	adj = cfg().clearing or frappe.db.get_value(
		"Account", {"company": company, "account_type": "Stock Adjustment", "is_group": 0}, "name"
	)

	lines, reasons = [], []
	for row in items:
		code = row.get("item_code") or row.get("id")
		qty = flt(row.get("qty"))
		if not code or qty <= 0:  # 0 = nothing wasted, the table's default
			continue
		if not frappe.db.exists("Item", code):
			frappe.throw(_("Unknown item: {0}").format(code))
		lines.append((code, qty))
		if row.get("reason"):
			reasons.append(f"{row.get('item_name') or code}: {row['reason']}")
	if not lines:
		frappe.throw(_("No waste quantities entered."))

	se = frappe.new_doc("Stock Entry")
	se.stock_entry_type = "Material Issue"
	se.company = company
	se.from_warehouse = wh
	# ponytail: reasons ride in `remarks` — Stock Entry Detail has no per-row reason
	# field, and one free-text line is enough to answer "why" on the audit trail.
	if reasons:
		se.remarks = "هالك — " + "، ".join(reasons)
	else:
		se.remarks = "هالك"
	for code, qty in lines:
		# Throws "Not enough batch stock ..." when the branch never had that much.
		for batch_no, q in _stock_rows(code, wh, qty):
			row = {"item_code": code, "qty": q, "s_warehouse": wh, "expense_account": adj}
			if batch_no:
				row.update({"use_serial_batch_fields": 1, "batch_no": batch_no})
			se.append("items", row)
	_stamp_branch(se, p)
	se.flags.ignore_permissions = True
	se.insert(ignore_permissions=True)
	submit_as_system(se)
	return {"entry": se.name, "items": len(lines)}


# Receiving (استلام الطلبات) is an inbox of DRAFT Material Transfers already created
# in the desk by whoever ships the goods: the branch confirms what actually arrived
# and submitting the draft is what moves the stock. The branch is identified by the
# POS Profile's warehouse — a transfer targeting it belongs to that branch.
def _branch_warehouse(profile):
	if not profile.warehouse:
		frappe.throw(_("POS Profile {0} has no warehouse.").format(profile.name))
	return profile.warehouse


def _incoming_names(wh):
	"""Draft transfers targeting `wh`, matched on the header AND on the item rows —
	a Stock Entry can route each row to its own warehouse, leaving the header blank."""
	by_header = frappe.get_all(
		"Stock Entry",
		filters={"docstatus": 0, "purpose": "Material Transfer", "to_warehouse": wh},
		pluck="name",
	)
	by_row = frappe.get_all(
		"Stock Entry Detail",
		filters={"docstatus": 0, "parenttype": "Stock Entry", "t_warehouse": wh},
		pluck="parent",
	)
	return set(by_header) | set(by_row)


def _transfer_for_branch(name, wh):
	"""Load a draft transfer and refuse anything that is not this branch's to receive."""
	if not frappe.db.exists("Stock Entry", name):
		frappe.throw(_("Transfer {0} does not exist.").format(name))
	se = frappe.get_doc("Stock Entry", name)
	if se.docstatus != 0:
		frappe.throw(_("Transfer {0} is no longer a draft.").format(name))
	if se.purpose != "Material Transfer":
		frappe.throw(_("Stock Entry {0} is not a material transfer.").format(name))
	if se.to_warehouse != wh and not any(row.t_warehouse == wh for row in se.items):
		frappe.throw(_("Transfer {0} is not addressed to {1}.").format(name, wh), frappe.PermissionError)
	return se


@frappe.whitelist()
def list_incoming_transfers(pos_profile=None):
	"""Draft Material Transfers waiting to be received at this branch."""
	_require_login()
	p = _resolve_pos_profile(pos_profile)
	wh = _branch_warehouse(p)
	names = _incoming_names(wh)
	if not names:
		return {"warehouse": wh, "transfers": []}

	entries = frappe.get_all(
		"Stock Entry",
		filters={"name": ["in", list(names)]},
		fields=["name", "posting_date", "posting_time", "from_warehouse", "remarks", "owner"],
		order_by="posting_date asc, posting_time asc",
	)
	totals = {}
	for row in frappe.get_all(
		"Stock Entry Detail",
		filters={"parent": ["in", list(names)], "parenttype": "Stock Entry"},
		fields=["parent", "qty", "s_warehouse", "item_code", "item_name", "uom"],
	):
		agg = totals.setdefault(row.parent, {"lines": 0, "qty": 0.0, "source": None, "items": []})
		agg["lines"] += 1
		agg["qty"] += flt(row.qty)
		agg["source"] = agg["source"] or row.s_warehouse
		agg["items"].append(
			{"id": row.item_code, "name": row.item_name or row.item_code, "qty": flt(row.qty), "uom": row.uom, "from": row.s_warehouse}
		)
	return {
		"warehouse": wh,
		"transfers": [
			{
				"name": e.name,
				"date": str(e.posting_date),
				"time": str(e.posting_time),
				"from_warehouse": e.from_warehouse or totals.get(e.name, {}).get("source"),
				"note": e.remarks,
				"lines": totals.get(e.name, {}).get("lines", 0),
				"total_qty": totals.get(e.name, {}).get("qty", 0.0),
				"items": totals.get(e.name, {}).get("items", []),
			}
			for e in entries
		],
	}


@frappe.whitelist()
def get_transfer(name, pos_profile=None):
	"""One draft transfer, opened for receiving: sent qty per row + what the branch
	holds of that item right now."""
	_require_login()
	p = _resolve_pos_profile(pos_profile)
	wh = _branch_warehouse(p)
	se = _transfer_for_branch(name, wh)
	stock = _stock_map([row.item_code for row in se.items], wh) if se.items else {}
	return {
		"name": se.name,
		"warehouse": wh,
		"from_warehouse": se.from_warehouse or (se.items[0].s_warehouse if se.items else None),
		"date": str(se.posting_date),
		"note": se.remarks,
		"items": [
			{
				"row": row.name,
				"id": row.item_code,
				"name": frappe.db.get_value("Item", row.item_code, "item_name") or row.item_code,
				"uom": row.uom,
				"sent_qty": flt(row.qty),
				"system_qty": float((stock.get(row.item_code) or {}).get("qty") or 0),
			}
			for row in se.items
		],
	}


@frappe.whitelist(methods=["POST"])
def confirm_transfer(name, lines=None, pos_profile=None):
	"""Confirm receipt: rewrite the draft to the qty that actually arrived, then submit.

	A short receipt is submitted as received — the shortfall is recorded in `remarks`,
	not left pending, so the draft never lingers half-done in the inbox. Rows received
	at 0 are dropped from the entry entirely."""
	_require_login()
	if isinstance(lines, str):
		lines = json.loads(lines)
	p = _resolve_pos_profile(pos_profile)
	wh = _branch_warehouse(p)
	_serialize("Stock Entry", name)
	se = _transfer_for_branch(name, wh)

	edits = {row.get("row"): flt(row.get("qty")) for row in (lines or []) if row.get("row")}
	changes, keep = [], []
	for row in se.items:
		received = edits.get(row.name, flt(row.qty))
		if received < 0:
			frappe.throw(_("Received quantity cannot be negative."))
		if received != flt(row.qty):
			changes.append(f"{row.item_code}: {flt(row.qty)} → {received}")
		if received > 0:
			row.qty = received
			keep.append(row)
	if not keep:
		frappe.throw(_("Nothing was received."))

	se.items = keep
	for idx, row in enumerate(keep, start=1):
		row.idx = idx
	_stamp_branch(se, p)  # the desk creates the draft; the receiving branch owns the movement
	if changes:
		se.remarks = " / ".join(x for x in [se.remarks, "تعديل عند الاستلام — " + "، ".join(changes)] if x)
	se.flags.ignore_permissions = True
	se.save(ignore_permissions=True)
	submit_as_system(se)
	return {"name": se.name, "lines": len(se.items), "total_qty": sum(flt(r.qty) for r in se.items)}


# ---------------------------------------------------------------------------
# Phase 4 — parked orders (persisted holds) + shift close (reconciliation)
# ---------------------------------------------------------------------------
@frappe.whitelist(methods=["POST"])
def park_order(payload, table=None, total=0, pos_profile=None):
	"""Persist the current order (full cart JSON) so it survives navigation/reload.
	The payload only restores the register UI — money is always re-priced server-side
	at checkout — so it is stored verbatim, not validated here."""
	_require_login()
	shift = _open_shift()
	if not shift:
		frappe.throw(_("Open a POS shift first."))
	p = _resolve_pos_profile(pos_profile or shift.get("pos_profile"))
	doc = frappe.get_doc(
		{
			"doctype": "Los Andalus Parked Order",
			"pos_profile": p.name,
			"user": frappe.session.user,
			"table_label": table,
			"total": flt(total),
			"payload": payload if isinstance(payload, str) else json.dumps(payload),
		}
	)
	doc.flags.ignore_permissions = True
	doc.insert(ignore_permissions=True)
	return {"name": doc.name}


@frappe.whitelist()
def list_parked():
	"""The current user's parked orders."""
	_require_login()
	_resolve_pos_profile()
	return frappe.get_all(
		"Los Andalus Parked Order",
		filters={"user": frappe.session.user},
		fields=["name", "table_label", "total", "payload"],
		order_by="creation desc",
	)


def _own_parked(name):
	"""Lock and return the user's parked order, or None if it is already gone."""
	row = frappe.db.get_value(
		"Los Andalus Parked Order", name, ["user", "pos_profile", "payload"], as_dict=True, for_update=True
	)
	if not row:
		return None
	if row.user != frappe.session.user:
		frappe.throw(_("Not your parked order."), frappe.PermissionError)
	_resolve_pos_profile(row.pos_profile)
	return row


@frappe.whitelist(methods=["POST"])
def resume_order(name):
	"""Return a parked order's payload and remove it — it moves back to the register."""
	_require_login()
	row = _own_parked(name)
	if not row:
		frappe.throw(_("This parked order was already resumed or deleted."), frappe.DoesNotExistError)
	frappe.delete_doc("Los Andalus Parked Order", name, ignore_permissions=True, force=True)
	return {"name": name, "payload": json.loads(row.payload) if row.payload else None}


@frappe.whitelist(methods=["POST"])
def discard_parked(name):
	"""Delete a parked order without resuming it. Deleting it twice is not an error."""
	_require_login()
	if _own_parked(name):
		frappe.delete_doc("Los Andalus Parked Order", name, ignore_permissions=True, force=True)
	return {"name": name}


def _shift_stock(opening, start):
	"""This shift's stock-count and waste figures for the branch: the count rows are
	our own Stocktake records, waste is the هالك Material Issues posted by the user."""
	count = frappe.get_all(
		"Los Andalus Stocktake",
		filters={"pos_profile": opening.pos_profile, "user": frappe.session.user, "creation": [">=", start]},
		fields=["name", "variance_items", "shortage_value", "surplus_value"],
	)
	wh = frappe.db.get_value("POS Profile", opening.pos_profile, "warehouse")
	waste = frappe.get_all(
		"Stock Entry",
		filters=[
			["docstatus", "=", 1],
			["purpose", "=", "Material Issue"],
			["from_warehouse", "=", wh],
			["owner", "=", frappe.session.user],
			["creation", ">=", start],
			["remarks", "like", "هالك%"],
			# production waste (هالك إنتاج, posted from the factory) is not branch waste
			["remarks", "not like", "هالك إنتاج%"],
		],
		pluck="total_amount",
	)
	return {
		"counted": bool(count),
		"variance_items": sum(c.variance_items for c in count),
		"shortage_value": sum(flt(c.shortage_value) for c in count),
		"surplus_value": sum(flt(c.surplus_value) for c in count),
		"waste_value": sum(flt(w) for w in waste),
	}


def _shift_reconciliation(shift):
	"""Aggregate the open shift's POS sales in its time window, per mode of payment:
	expected = opening float + cash taken. Reconciliation-only — GL/stock already
	posted at each sale, so nothing is settled here."""
	opening = frappe.get_doc("POS Opening Entry", shift["name"])
	start = opening.period_start_date
	end = frappe.utils.now_datetime()
	opening_map = {b.mode_of_payment: flt(b.opening_amount) for b in opening.balance_details}

	sis = frappe.get_all(
		"Sales Invoice",
		filters={
			"is_pos": 1,
			"docstatus": 1,
			"pos_profile": opening.pos_profile,
			"owner": frappe.session.user,
			"creation": ["between", [start, end]],
		},
		fields=["name", "grand_total"],
	)
	sales_total = sum(flt(s.grand_total) for s in sis)
	mode_sales = {}
	for s in sis:
		for pay in frappe.get_all(
			"Sales Invoice Payment", filters={"parent": s.name}, fields=["mode_of_payment", "amount"]
		):
			mode_sales[pay.mode_of_payment] = mode_sales.get(pay.mode_of_payment, 0) + flt(pay.amount)

	modes = sorted(set(opening_map) | set(mode_sales))
	recon = [
		{
			"mode": m,
			"opening": opening_map.get(m, 0.0),
			"sales": mode_sales.get(m, 0.0),
			"expected": opening_map.get(m, 0.0) + mode_sales.get(m, 0.0),
		}
		for m in modes
	]
	return opening, start, end, sales_total, len(sis), recon


@frappe.whitelist()
def get_shift_summary():
	"""Preview totals for the close-shift screen (before counting cash)."""
	_require_login()
	shift = _open_shift()
	if not shift:
		frappe.throw(_("No open shift."))
	profile = _resolve_pos_profile(shift.get("pos_profile"))
	symbol = frappe.db.get_value("Currency", profile.currency, "symbol") or profile.currency
	_opening, start, end, sales_total, count, recon = _shift_reconciliation(shift)
	return {
		"opening_entry": shift["name"],
		"pos_profile": shift.get("pos_profile"),
		"period_start": str(start),
		"sales_total": sales_total,
		"invoice_count": count,
		"reconciliation": recon,
		"stock": _shift_stock(_opening, start),
		"currency": profile.currency,
		"currency_symbol": symbol,
	}


@frappe.whitelist(methods=["POST"])
def close_shift(counted=None):
	"""Close the open shift: record expected-vs-counted per mode and mark the shift
	closed (a Los Andalus POS Closing referencing the opening entry). `counted` is an
	optional {mode: amount} map; unspecified modes default to their expected amount."""
	_require_login()
	if isinstance(counted, str):
		counted = json.loads(counted)
	counted = counted or {}
	shift = _open_shift()
	if not shift:
		frappe.throw(_("No open shift."))
	_resolve_pos_profile(shift.get("pos_profile"))
	_serialize("POS Opening Entry", shift["name"])  # no second closing, no sale mid-close
	if not _open_shift():
		frappe.throw(_("No open shift."))
	opening, start, end, sales_total, _count, recon = _shift_reconciliation(shift)
	stock = _shift_stock(opening, start)
	# A shift cannot close before the day's stock count (الجرد اليومي) is done.
	if not stock["counted"]:
		frappe.throw(_("Complete the daily stock count (الجرد اليومي) before closing the shift."))

	expected_cash = counted_cash = 0.0
	for r in recon:
		r["counted"] = flt(counted.get(r["mode"], r["expected"]))
		r["difference"] = r["counted"] - r["expected"]
		if r["mode"] == "Cash":
			expected_cash = r["expected"]
			counted_cash = r["counted"]

	doc = frappe.get_doc(
		{
			"doctype": "Los Andalus POS Closing",
			"opening_entry": opening.name,
			"pos_profile": opening.pos_profile,
			"user": frappe.session.user,
			"period_start": start,
			"period_end": end,
			"sales_total": sales_total,
			"expected_cash": expected_cash,
			"counted_cash": counted_cash,
			"difference": counted_cash - expected_cash,
			"stock_variance_value": stock["shortage_value"] - stock["surplus_value"],
			"waste_value": stock["waste_value"],
			"reconciliation": json.dumps(recon, ensure_ascii=False),
		}
	)
	doc.flags.ignore_permissions = True
	doc.insert(ignore_permissions=True)
	return {"name": doc.name, "sales_total": sales_total, "reconciliation": recon, "stock": stock}


# ---------------------------------------------------------------------------
# Phase 5 — invoice history for the current shift + return / edit / delete
# ---------------------------------------------------------------------------
@frappe.whitelist()
def get_shift_invoices():
	"""Sales Invoices created during the CURRENT open shift, for the cashier's
	history screen. Read-only — any logged-in POS user can see it; the
	destructive actions below (return/edit/delete) are supervisor-gated."""
	_require_login()
	shift = _open_shift()
	if not shift:
		frappe.throw(_("No open shift."))
	_resolve_pos_profile(shift.get("pos_profile"))
	opening = frappe.get_doc("POS Opening Entry", shift["name"])
	return frappe.get_all(
		"Sales Invoice",
		filters={
			"is_pos": 1,
			"pos_profile": opening.pos_profile,
			"owner": frappe.session.user,
			"creation": ["between", [opening.period_start_date, frappe.utils.now_datetime()]],
			# Cancelled invoices stay in the list (badged "ملغاة", read-only) — voiding is
			# not deleting, and the cashier should still see what was voided this shift.
			"docstatus": ["in", [1, 2]],
		},
		fields=["name", "customer", "grand_total", "paid_amount", "posting_date", "po_no", "docstatus", "is_return"],
		order_by="creation desc",
	)


def _branch_invoice(invoice):
	"""A POS invoice belonging to a profile the user is listed on."""
	doc = frappe.get_doc("Sales Invoice", invoice)
	if not doc.is_pos or not doc.pos_profile:
		frappe.throw(_("{0} is not a POS invoice.").format(invoice), frappe.PermissionError)
	_resolve_pos_profile(doc.pos_profile)
	return doc


@frappe.whitelist(methods=["POST"])
def return_invoice(invoice):
	"""Create and submit a return (credit note) against a submitted POS invoice —
	the audit-safe way to undo a sale: the original stays on record, a negative
	invoice offsets its stock and GL impact. Supervisor-only."""
	_require_login()
	_require_pos_manager()
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	_serialize("Sales Invoice", invoice)
	original = _branch_invoice(invoice)
	if original.docstatus != 1:
		frappe.throw(_("Only a submitted invoice can be returned."))
	return_doc = make_return_doc("Sales Invoice", invoice)
	return_doc.flags.ignore_permissions = True
	return_doc.insert(ignore_permissions=True)
	submit_as_system(return_doc)
	return {"name": return_doc.name, "return_against": invoice}


@frappe.whitelist(methods=["POST"])
def edit_invoice(invoice):
	"""Cancel a submitted invoice and hand its item lines back to the register so
	the cashier can re-key and re-submit a corrected order. Supervisor-only —
	cancelling reverses the original's stock and GL impact.

	ponytail: per-piece add-ons/notes aren't reconstructable (they were already
	flattened into plain Item rows at checkout, same simplification as elsewhere
	in this app) — the cart comes back as flat item/qty/rate lines, not the
	original pieces/extras structure. The cashier re-applies any customization."""
	_require_login()
	_require_pos_manager()
	_serialize("Sales Invoice", invoice)
	doc = _branch_invoice(invoice)
	if doc.docstatus != 1:
		frappe.throw(_("Only a submitted invoice can be edited."))
	merged = {}
	for row in doc.items:
		line = merged.setdefault(
			row.item_code, {"item_code": row.item_code, "item_name": row.item_name, "qty": 0, "rate": row.rate}
		)
		line["qty"] += flt(row.qty)
	table = doc.po_no
	doc.flags.ignore_permissions = True
	cancel_as_system(doc)
	# The corrected order is submitted as an AMENDMENT of this now-cancelled invoice
	# (submit_order's `amended_from`), so ERPNext names it <original>-1 and the audit
	# trail links the two instead of leaving an orphan pair.
	return {"cart": list(merged.values()), "table": table, "amended_from": doc.name}


@frappe.whitelist(methods=["POST"])
def cancel_invoice(invoice):
	"""Void an invoice: cancel it, reversing its stock and GL impact but LEAVING the
	record. Supervisor-only.

	Deliberately never deletes — a submitted invoice is an accounting document, and
	the cancelled docstatus is the audit trail of what was voided and by whom."""
	_require_login()
	_require_pos_manager()
	_serialize("Sales Invoice", invoice)
	doc = _branch_invoice(invoice)
	if doc.docstatus != 1:
		frappe.throw(_("Only a submitted invoice can be cancelled."))
	doc.flags.ignore_permissions = True
	cancel_as_system(doc)
	return {"name": invoice}


def _extra_price_list():
	return frappe.db.get_value(
		"POS Profile", {"disabled": 0}, "selling_price_list", order_by="creation asc"
	) or frappe.db.get_single_value("Selling Settings", "selling_price_list")


@frappe.whitelist()
def get_extra_price(item_code):
	"""Default price for a paid-extra row on the Item form, from the POS price
	list. Only a starting value — the row's price stays editable."""
	frappe.has_permission("Item", "write", throw=True)
	price_list = _extra_price_list()
	return flt(frappe.db.get_value("Item Price", {"price_list": price_list, "selling": 1, "item_code": item_code}, "price_list_rate"))


def sync_extra_prices(doc, method=None):
	"""Item Price saved on the POS price list → copy it to every Paid Extras row
	of that item (overwriting hand-edited rows). Future or expired prices are
	ignored."""
	today = getdate()
	if not doc.selling or doc.price_list != _extra_price_list():
		return
	if (doc.valid_from and getdate(doc.valid_from) > today) or (doc.valid_upto and getdate(doc.valid_upto) < today):
		return
	frappe.db.set_value(
		"Los Andalus POS Extra",
		{"parenttype": "Item", "parentfield": "losand_pos_extras", "item": doc.item_code},
		"price",
		flt(doc.price_list_rate),
	)
