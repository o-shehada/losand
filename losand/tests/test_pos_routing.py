import unittest
from unittest.mock import Mock, patch

from werkzeug.exceptions import HTTPException
from werkzeug.wrappers import Request

from losand import pos_routing


class TestCashierRouting(unittest.TestCase):
	def setUp(self):
		mock = patch.object(pos_routing, "frappe")
		self.addCleanup(mock.stop)
		self.frappe = mock.start()
		self.frappe.form_dict.cmd = None
		self.frappe.response = {}
		self.frappe.session.user = "cashier@example.org"
		self.frappe.get_roles.return_value = ["POS Cashier"]
		self.settings = self.frappe.get_cached_doc.return_value
		self.settings.restrict_pos_cashier_desk = 1

	def navigate(self, path, cookie=None, method="GET"):
		headers = {"Cookie": f"{pos_routing.ENTRY_COOKIE}={cookie}"} if cookie else {}
		self.frappe.request = Request.from_values(path=path, method=method, headers=headers)
		try:
			pos_routing.route_cashier()
		except HTTPException as exc:
			self.assertEqual(exc.response.status_code, 302)
			self.assertTrue(exc.response.cache_control.no_store)
			return exc.response.location

	def test_login_and_manual_desk_access(self):
		for restricted in (0, 1):
			with self.subTest(restricted=restricted):
				self.settings.restrict_pos_cashier_desk = restricted
				self.frappe.response = {"message": "Logged In", "home_page": "/app"}
				self.navigate("/api/method/login", method="POST")
				self.assertEqual(self.frappe.response["home_page"], pos_routing.POS)
				pos_routing.remember_cashier_login(Mock(user=self.frappe.session.user))
				self.frappe.local.cookie_manager.set_cookie.assert_called_with(
					pos_routing.ENTRY_COOKIE, "landing", httponly=True
				)
				self.assertEqual(self.navigate("/app", "landing"), pos_routing.POS)
				self.assertIsNone(self.navigate(pos_routing.POS, "landing"))
				self.frappe.local.cookie_manager.set_cookie.assert_called_with(
					pos_routing.ENTRY_COOKIE, "pos", httponly=True
				)
				for path in ("/app", "/app/", "/app/sales-invoice", "/app.html"):
					self.assertEqual(self.navigate(path, "pos"), pos_routing.POS if restricted else None)
				self.assertEqual(self.navigate("/"), pos_routing.POS)
				self.assertIsNone(self.navigate("/api/method/losand.api.pos.get_pos_config", method="POST"))

	def test_signed_out_terminal(self):
		self.frappe.session.user = "Guest"
		self.assertEqual(self.navigate(pos_routing.POS + "/history"), pos_routing.POS_LOGIN)
		self.assertIsNone(self.navigate(pos_routing.POS_LOGIN))
		for path in ("/", "/app", "/login"):
			self.assertIsNone(self.navigate(path))
			self.assertEqual(self.navigate(path, "pos"), pos_routing.POS_LOGIN)
		self.assertIsNone(self.navigate("/login?redirect-to=/los-andalus/pos", "pos"))

	def test_other_users_keep_their_landing_and_desk_access(self):
		self.frappe.session.user = "Administrator"
		self.assertIsNone(self.navigate("/app", "pos"))
		self.frappe.session.user = "office@example.org"
		self.frappe.get_roles.return_value = ["Accounts User"]
		self.frappe.response = {"message": "Logged In", "home_page": "/app/accounts"}
		self.navigate("/api/method/login", "pos", method="POST")
		self.assertEqual(self.frappe.response["home_page"], "/app/accounts")
		pos_routing.remember_cashier_login(Mock(user=self.frappe.session.user))
		self.frappe.local.cookie_manager.delete_cookie.assert_called_with(pos_routing.ENTRY_COOKIE)
		self.assertIsNone(self.navigate("/app", "pos"))
