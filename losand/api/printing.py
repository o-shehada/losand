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

from losand.api.pos import _require_login, _resolve_pos_profile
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
	html = (
		'<!doctype html><html dir="rtl"><head><meta charset="utf-8">'
		"<style>html,body{margin:0;padding:0;background:#fff}</style></head>"
		f'<body><div class="print-format">{body}</div></body></html>'
	)
	html = html.replace(ASSETS_URL, "file://" + PUBLIC_DIR + "/")
	return base64.b64encode(_html_to_png(html, dots)).decode("ascii")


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
