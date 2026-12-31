# Copyright (c) 2026, DUX Digitech. All rights reserved.
from ra_billing.guard import SiteRow, stop


class RAMeasurement(SiteRow):
	def check_values(self):
		from ra_billing.rows import clean_measurement

		values, errors = clean_measurement(self.as_dict(), self.town)
		if errors:
			stop(errors)
		self.update(values)
