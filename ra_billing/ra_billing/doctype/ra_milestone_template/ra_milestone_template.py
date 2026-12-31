# Copyright (c) 2026, DUX Digitech. All rights reserved.
import frappe
from frappe import _
from frappe.model.document import Document


class RAMilestoneTemplate(Document):
	def validate(self):
		if not self.stages:
			frappe.throw(_("Add at least one stage"))
		if any(float(s.percent or 0) <= 0 for s in self.stages) or sum(float(s.percent) for s in self.stages) > 100.0001:
			frappe.throw(_("Each stage needs a percent above 0, and the total cannot be above 100"))
		old = self.get_doc_before_save()
		if not old:
			return
		pick = lambda d: (d.rate_method, [(s.stage_name, float(s.percent)) for s in d.stages])
		if pick(old) != pick(self) and self.in_use():
			frappe.throw(_("This template is used in a bill or measurement. Its stages cannot change"))

	def in_use(self):
		items = frappe.get_all("RA BOQ Item", filters={"milestone_template": self.name}, pluck="name", limit_page_length=0)
		return bool(items) and any(
			frappe.db.exists(d, {"boq_item": ["in", items]}) for d in ("RA Bill Item", "RA Bill Hold", "RA Measurement")
		)
