import frappe
from werkzeug.exceptions import HTTPException
from werkzeug.utils import redirect


POS = "/los-andalus/pos"
POS_LOGIN = POS + "/login"
ENTRY_COOKIE = "losand_pos_entry"


def is_cashier(user):
	# Frappe gives Administrator every role implicitly.
	return user not in ("Guest", "Administrator") and "POS Cashier" in frappe.get_roles(user)


def remember_cashier_login(login_manager):
	if not frappe.request or login_manager.user == "Guest":
		return
	if is_cashier(login_manager.user):
		# A Desk bookmark or SSO callback may take precedence over the login response.
		frappe.local.cookie_manager.set_cookie(ENTRY_COOKIE, "landing", httponly=True)
	elif ENTRY_COOKIE in frappe.request.cookies:
		frappe.local.cookie_manager.delete_cookie(ENTRY_COOKIE)


def _redirect_to(path):
	response = redirect(path, code=302)
	response.cache_control.no_store = True
	# Frappe handles Werkzeug HTTP responses at the request boundary, before Desk boots.
	raise HTTPException(response=response)


def route_cashier():
	request = frappe.request
	user = frappe.session.user
	if frappe.response.get("message") in ("Logged In", "No App") and is_cashier(user):
		frappe.response["home_page"] = POS

	if request.method not in ("GET", "HEAD", "POST") or frappe.form_dict.cmd:
		return
	path = "/" + request.path.strip("/ ").removesuffix(".html")
	desk = path in ("/app", "/apps") or path.startswith("/app/")
	home = path in ("/", "/index", "/login")
	portal = path == POS or path.startswith(POS + "/")
	if not (desk or home or portal):
		return

	entry = request.cookies.get(ENTRY_COOKIE)
	if user == "Guest":
		# A new browser has no role yet. A POS link always identifies the intended login.
		# Leave explicit login flows (e.g. two-factor verification) with Frappe.
		if (portal and path != POS_LOGIN) or (entry and (desk or home) and not request.args):
			_redirect_to(POS_LOGIN)
	elif is_cashier(user):
		if portal:
			if entry != "pos":
				frappe.local.cookie_manager.set_cookie(ENTRY_COOKIE, "pos", httponly=True)
			if path == POS_LOGIN:
				_redirect_to(POS)
		elif home or entry == "landing" or frappe.get_cached_doc(
			"Los Andalus Manufacture Settings"
		).restrict_pos_cashier_desk:
			_redirect_to(POS)
