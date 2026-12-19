"""Direct (QZ Tray) printing for the POS.

The browser cannot decide how much paper a thermal printer feeds, so for direct
printing the server renders the receipt (the same Jinja Print Format the browser
path uses) into a black-on-white PNG exactly as tall as its content, and the POS
sends it to the printer through QZ Tray as ESC/POS raster + a cut command:
  • the roll stops right after the receipt and is cut;
  • Arabic text is shaped by WebKit here, not by the printer's code pages.

QZ Tray accepts silent jobs only from sites whose requests are signed with a
certificate it trusts — see losand.setup.qz_certificate.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import tempfile

import frappe
from frappe import _
from frappe.utils import flt, nowdate, nowtime

from losand.api.pos import _draft_invoice, _own_parked, _require_login, _resolve_pos_profile
from losand.setup.publish_print_formats import FORMAT_NAME as KITCHEN_FORMAT_NAME, RECEIPT_FORMAT_NAME
from losand.setup.qz_certificate import CERT_FILE, KEY_FILE, qz_path

# The templates draw the receipt 72mm wide (an 80mm roll's printable width).
CONTENT_MM = 72
CSS_PX_PER_MM = 96 / 25.4
# Common thermal print-head widths in dots: 576 = 80mm roll, 384 = 58mm roll.
ALLOWED_DOTS = {384, 512, 576, 640}

PRINTABLE_DOCTYPES = {"Sales Invoice"}

# The templates load fonts and the logo from the site's /assets/losand/ URL;
# wkhtmltoimage renders from a temp file with no site URL, so those URLs are
# pointed at the app's own public files instead (only that folder is opened to it).
ASSETS_URL = "/assets/losand/"
PUBLIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public")


def _require_pos_user():
	_require_login()
	_resolve_pos_profile()  # raises unless the user is assigned to a POS Profile


@frappe.whitelist()
def get_qz_certificate():
	"""Public certificate QZ Tray checks request signatures against."""
	_require_pos_user()
	path = qz_path(CERT_FILE)
	if not os.path.exists(path):
		frappe.throw(_("QZ Tray certificate is not set up. Run bench migrate."))
	with open(path, encoding="utf-8") as f:
		return f.read()


@frappe.whitelist(methods=["POST"])
def sign_qz_message(message: str):
	"""Sign a QZ Tray request (SHA512 / RSA PKCS#1 v1.5, base64)."""
	_require_pos_user()
	from cryptography.hazmat.primitives import hashes, serialization
	from cryptography.hazmat.primitives.asymmetric import padding

	with open(qz_path(KEY_FILE), "rb") as f:
		key = serialization.load_pem_private_key(f.read(), password=None)
	signature = key.sign((message or "").encode("utf-8"), padding.PKCS1v15(), hashes.SHA512())
	return base64.b64encode(signature).decode("ascii")


@frappe.whitelist()
def get_print_image(doctype: str, name: str, print_format: str, dots: int = 576, letterhead: str | None = None):
	"""Render `print_format` for the document as a PNG `dots` pixels wide (base64)."""
	_require_pos_user()
	if doctype not in PRINTABLE_DOCTYPES:
		frappe.throw(_("Direct printing is not available for {0}.").format(doctype), frappe.PermissionError)
	dots = int(dots)
	if dots not in ALLOWED_DOTS:
		frappe.throw(_("Unsupported printer width: {0} dots.").format(dots))

	from frappe.www.printview import get_rendered_template

	doc = frappe.get_doc(doctype, name)
	pf = frappe.get_doc("Print Format", print_format)
	if pf.doc_type != doctype:
		frappe.throw(_("Print Format {0} is not for {1}.").format(print_format, doctype))
	body = get_rendered_template(  # checks the user's print permission on the document
		doc, print_format=pf, no_letterhead=0 if letterhead else 1, letterhead=letterhead
	)
	return _image(_page(body), dots)


def _page(body):
	return (
		'<!doctype html><html dir="rtl"><head><meta charset="utf-8">'
		"<style>html,body{margin:0;padding:0;background:#fff}</style></head>"
		f'<body><div class="print-format">{body}</div></body></html>'
	)


def _image(html, dots):
	html = html.replace(ASSETS_URL, "file://" + PUBLIC_DIR + "/")
	return base64.b64encode(_html_to_png(html, dots)).decode("ascii")


# ── Held orders ──────────────────────────────────────────────────────────
# A held order is only a saved cart, so these render the normal receipt and
# kitchen templates from an unsaved Sales Invoice. `dots` set = a PNG for direct
# printing, else HTML for the browser.


def _render(format_name, doc, dots, **context):
	template = frappe.db.get_value("Print Format", format_name, "html")
	html = _page(frappe.render_template(template, {"doc": doc, **context}))
	if not dots:
		return {"html": html}
	# html too: a kitchen ticket is marked sent once, so the browser fallback
	# after a failed direct print cannot ask for it again.
	if int(dots) not in ALLOWED_DOTS:
		frappe.throw(_("Unsupported printer width: {0} dots.").format(dots))
	return {"html": html, "image": _image(html, int(dots))}


def _stamp(doc, number, table):
	doc.name = number
	doc.po_no = table
	doc.owner = frappe.session.user
	doc.posting_date, doc.posting_time = nowdate(), nowtime()


def _kitchen_lines(cart):
	"""What the kitchen has to prepare: {(item, note): qty}, extras included."""
	lines = {}
	for line in cart:
		note = "، ".join(dict.fromkeys(line.get("notes") or []))
		for code, qty, text in [(line["item_code"], line.get("qty"), note)] + [
			(e["item_code"], e.get("qty"), "") for e in line.get("extras") or []
		]:
			lines[(code, text)] = lines.get((code, text), 0) + flt(qty)
	return lines


def _kitchen_changes(cart, sent):
	"""Lines added (qty > 0) or removed (qty < 0) since `sent` was printed."""
	now = _kitchen_lines(cart)
	before = {(code, note): flt(qty) for code, note, qty in sent or []}
	changes = []
	for key in dict.fromkeys([*before, *now]):
		qty = now.get(key, 0) - before.get(key, 0)
		if qty:
			changes.append((key[0], key[1], qty))
	return changes


def _kitchen_ticket(changes, number, table, dots):
	if not changes:
		return None
	doc = frappe.new_doc("Sales Invoice")
	for code, note, qty in changes:
		name = frappe.db.get_value("Item", code, "item_name") or code
		doc.append("items", {
			"item_code": code,
			"item_name": name if qty > 0 else f"ملغي: {name}",
			"qty": abs(qty),
			"losand_kitchen_note": note,
		})
	_stamp(doc, number, table)
	return _render(KITCHEN_FORMAT_NAME, doc, dots)


@frappe.whitelist(methods=["POST"])
def print_kitchen_changes(cart, sent, number: str, table: str | None = None, dots: int | None = None):
	"""Kitchen ticket with only what changed since `sent`; None if nothing did."""
	_require_pos_user()
	cart, sent = frappe.parse_json(cart) or [], frappe.parse_json(sent) or []
	return _kitchen_ticket(_kitchen_changes(cart, sent), number, table, dots)


@frappe.whitelist(methods=["POST"])
def print_held(name: str, kind: str, cart, discount: float = 0, dots: int | None = None):
	"""Print a held order. kind="bill": the unpaid customer invoice. kind="kitchen":
	what the kitchen has not received yet, remembered on the order so it is not
	printed again."""
	_require_pos_user()
	_own_parked(name)
	order = frappe.get_doc("Los Andalus Parked Order", name)
	cart = frappe.parse_json(cart)

	if kind == "bill":
		profile = _resolve_pos_profile(order.pos_profile)
		doc = _draft_invoice(cart, discount, profile)
		_stamp(doc, name, order.table_label)
		return _render(RECEIPT_FORMAT_NAME, doc, dots, unpaid=True)

	payload = frappe.parse_json(order.payload) or {}
	ticket = _kitchen_ticket(_kitchen_changes(cart, payload.get("sent")), name, order.table_label, dots)
	if ticket:
		payload["sent"] = [[code, note, qty] for (code, note), qty in _kitchen_lines(cart).items()]
		ticket["sent"] = payload["sent"]
		order.db_set("payload", frappe.as_json(payload))
		frappe.db.commit()
	return ticket


def _html_to_png(html: str, dots: int) -> bytes:
	binary = shutil.which("wkhtmltoimage")
	if not binary:
		frappe.throw(_("wkhtmltoimage is not installed on the server."))
	# Scale the 72mm-wide receipt so it fills the print head exactly.
	zoom = dots / (CONTENT_MM * CSS_PX_PER_MM)
	with tempfile.TemporaryDirectory() as tmp:
		src, out = os.path.join(tmp, "r.html"), os.path.join(tmp, "r.png")
		with open(src, "w", encoding="utf-8") as f:
			f.write(html)
		subprocess.run(
			[
				binary, "--quiet", "--encoding", "utf-8", "--format", "png",
				"--width", str(dots), "--disable-smart-width", "--zoom", f"{zoom:.4f}",
				"--disable-javascript", "--disable-local-file-access", "--allow", PUBLIC_DIR,
				src, out,
			],
			check=True, timeout=30, capture_output=True,
		)
		with open(out, "rb") as f:
			return f.read()
