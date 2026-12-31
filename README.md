# RA Billing

Running account (RA) bills for water supply contracts, on Frappe v16. No ERPNext needed.

**Needs the DocTypes Site Project and Town At Project of the site's app `project`.** The names of projects and towns come
from these two lists, which HSC and the other apps use too. RA Billing only reads them: a missing project or town is added
there. `install-app` stops when they are not on the site. The app is not in `required_apps`, because `bench get-app` would
look for another, public app with the name `project`.

Every project and town of the lists is in the dropdowns, also before it has a BOQ. Each town has its own BOQ, site data and RA
bills. All project fields link to Site Project and all town fields to Town At Project. There is no list of its own.

`RA Contract` holds what only billing needs: rules, deductions, LOA, dates, and the values and short code of each town. The app
makes it by itself, one for a Site Project. A User Permission on Site Project or Town At Project counts in RA Billing too.

Page: `/desk/ra-billing`

```
bench --site <site> execute ra_billing.testing.run --kwargs '{"lists": 1}'   create ZZ - TEST, also in the two lists, and run the test plan
bench --site <site> execute ra_billing.testing.cleanup    remove ZZ - TEST and the test users only
```

| File | Does |
|---|---|
| `engine.py` | Money and quantity rules. Copy of the tested kit file, do not edit |
| `api.py` | All methods the page calls |
| `bills.py` | Loads a town for the engine and rebuilds the open bill |
| `rows.py` | Checks every site row |
| `boq.py` | BOQ import and item codes |
| `state.py` | Data in the shape the page draws |
| `masters.py` | Reads Site Project and Town At Project, finds or makes the RA Contract |
| `patches/shared_lists.py` | Takes the empty old record types RA Project and RA Town off a site |
| `permissions.py`, `guard.py` | Who can see what, and locked records |
