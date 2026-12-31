# Copyright (c) 2026, DUX Digitech. All rights reserved.
"""Status and locked records change only through ra_billing.api.

The mark that lets a save through is on frappe.flags. It lives for one request on the server and cannot be sent by a
browser, a REST call or an import. save(), insert() and delete() below set it only while they run."""
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.model.document import Document

LOCKED_BILL = ("PIU Approved", "Paid", "Imported")
OPEN_BILL = ("Draft", "Submitted", "PMC Verified")


@contextmanager
def internal():
	before = frappe.flags.ra_internal
	frappe.flags.ra_internal = True
	try:
		yield
	finally:
		frappe.flags.ra_internal = before


def is_internal():
	return bool(frappe.flags.ra_internal)


def save(doc):
	with internal():
		return doc.save(ignore_permissions=True)


def insert(doc):
	with internal():
		return doc.insert(ignore_permissions=True)


def delete(doctype, name):
	with internal():
		frappe.delete_doc(doctype, name, ignore_permissions=True)


def refuse(message=None):
	frappe.throw(message or _("This record changes only on the RA Billing page"), frappe.PermissionError)


def stop(messages, title=None):
	"""Refuses with a list. The messages can hold text typed by a user, so they are escaped."""
	frappe.throw([frappe.utils.escape_html(str(m)) for m in messages], title=title, as_list=True)


class ChildRow(Document):
	"""Saving through the parent does not call validate() of the row. A direct save or delete of one row, by REST or
	Desk, does. It would skip every rule of the parent, so it is refused."""

	def validate(self):
		if not is_internal():
			refuse(_("Change this row in its parent record"))

	def on_trash(self):
		if not is_internal():
			refuse(_("Change this row in its parent record"))


class SiteRow(Document):
	"""RA Site Entry and RA Measurement"""

	KEEP = ("status", "ra_bill", "town", "verified_by", "verified_on", "reject_reason", "upload")

	def validate(self):
		if is_internal():
			return
		if self.is_new():
			if (self.status or "Submitted") != "Submitted" or self.ra_bill or self.verified_by:
				refuse(_("A new row starts with the status Submitted and without a bill"))
		else:
			old = self.get_doc_before_save()
			if old.status == "Billed" or old.ra_bill:
				refuse(_("{0} is in a bill. Correct it on the RA Billing page").format(self.name))
			if old.status == "Verified":
				refuse(_("{0} is already checked. Undo the check on the RA Billing page first").format(self.name))
			for f in self.KEEP:
				if (old.get(f) or None) != (self.get(f) or None):
					refuse(_("{0} changes only on the RA Billing page").format(_(self.meta.get_label(f))))
		self.check_values()

	def check_values(self):
		pass

	def on_trash(self):
		if frappe.flags.ra_cleanup:
			return
		if self.status == "Billed" or self.ra_bill:
			refuse(_("{0} is in a bill and cannot be deleted").format(self.name))
		if not is_internal() and self.status == "Verified":
			refuse(_("{0} is already checked. Undo the check first").format(self.name))
