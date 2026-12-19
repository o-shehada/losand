from contextlib import ExitStack
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from frappe.sessions import Session

from losand.utils import cancel_as_system, submit_as_system


class TestSubmitAsSystem(TestCase):
	def test_login_session_survives(self):
		# set_user clears request-local caches even after switching back.
		stack = ExitStack()
		self.addCleanup(stack.close)
		for key in ("cache", "jenv_restricted", "jenv_unrestricted", "role_permissions", "new_doc_templates", "user_perms"):
			stack.enter_context(patch.object(frappe.local, key, None, create=True))
		for action, run in (("submit", submit_as_system), ("cancel", cancel_as_system)):
			for fails in (False, True):
				with self.subTest(action=action, fails=fails):
					self.check_session(action, run, fails)

	def check_session(self, action, run, fails):
		user = "cashier@example.org"
		sid = "test-sid"
		data = frappe._dict(user=user, csrf_token="token", session_expiry="06:00:00")
		session = frappe._dict(user=user, sid=sid, data=data)
		form = frappe._dict(cmd="test")
		doc = MagicMock()

		def perform():
			self.assertEqual(frappe.session.user, "Administrator")
			if fails:
				raise frappe.ValidationError

		getattr(doc, action).side_effect = perform
		with (
			patch.object(frappe.local, "session", session, create=True),
			patch.object(frappe.local, "form_dict", form, create=True),
			patch.object(frappe, "cache") as cache,
			patch("frappe.utils.now", return_value="2026-01-01 12:00:00"),
			patch("frappe.get_cached_value", side_effect=lambda dt, name, field: name == user),
			patch("frappe.auth.validate_ip_address"),
			patch("frappe.translate.get_user_lang", return_value="en"),
			patch.object(frappe.local, "lang", "en", create=True),
			patch.object(frappe.local, "user_lang", "en", create=True),
		):
			if fails:
				self.assertRaises(frappe.ValidationError, run, doc)
			else:
				run(doc)
			getattr(doc, action).assert_called_once_with()
			self.assertIs(frappe.local.form_dict, form)
			self.assertEqual(session.sid, sid)
			self.assertEqual(session.user, user)
			self.assertIs(session.data, data)

			# Model the cache write in Session.update and resume from the original session ID.
			session.data.last_updated = frappe.utils.now()
			cache.hget.return_value = session
			frappe.local.form_dict = frappe._dict(sid=sid)
			resumed = Session(user="", resume=True)
			cache.hget.assert_called_once_with("session", sid)
			self.assertEqual(resumed.user, user)
			self.assertEqual(resumed.data.data.csrf_token, "token")
