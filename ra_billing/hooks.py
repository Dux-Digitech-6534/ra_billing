app_name = "ra_billing"
app_title = "RA Billing"
app_publisher = "DUX Digitech"
app_description = "Running account bills for water supply contracts"
app_email = "support@duxdigitech.in"
app_license = "Proprietary"

add_to_apps_screen = [
	{
		"name": "ra_billing",
		"logo": "/assets/ra_billing/ra_billing/images/dux-mark.webp",
		"title": "RA Billing",
		"route": "/desk/ra-billing",
		"has_permission": "ra_billing.permissions.has_app_permission",
	}
]

before_install = "ra_billing.install.before_install"
after_install = "ra_billing.install.after_install"

# A User Permission on Site Project or Town At Project limits a user to these projects and towns
_TOWN_DOCTYPES = (
	"RA BOQ Item",
	"RA Provisional Sum",
	"RA Measurement",
	"RA Site Entry",
	"RA Site Upload",
	"RA Bill",
	"RA Variation Order",
)
_CHILD_DOCTYPES = (
	"RA Contract Town",
	"RA Contract Link",
	"RA Bill Item",
	"RA Bill Hold",
	"RA Bill Provisional",
	"RA Bill Deduction",
	"RA Bill Log",
	"RA Bill Revision",
	"RA Variation Item",
)
has_permission = {d: "ra_billing.permissions.has_permission" for d in _TOWN_DOCTYPES}
permission_query_conditions = {d: "ra_billing.permissions.query" for d in _TOWN_DOCTYPES + _CHILD_DOCTYPES}
