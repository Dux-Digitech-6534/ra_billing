"""RA Billing calculations. Pure Python: no frappe import, so it can be tested anywhere.

Data shapes (plain dicts)
  item  : item_code, town, item_name, description, original_qty, rate, royalty_rate, milestone_template, base_item, rate_slab
  vo    : vo_no, status, items[{boq_item, qty_change, amount}]
  bill  : name, town, ra_no, status, items[{boq_item, stage_idx, this_qty, this_amount, source, reason}],
          holds[{boq_item, stage_idx, hold_after}], manual_holds[{boq_item, stage_idx, qty, reason}], recover_excess,
          provisional[{provisional_sum, amount}], deductions[{head, type, percent, fixed_amount}], include_provisional
Site entries are described at derive(). The bill is always rebuilt with build_bill().
  tpl   : {template_name: {"rate_method": "round"|"exact", "stages": [[stage_name, percent], ...]}}
"""
import math
import re

LOCKED = ("Imported", "PIU Approved", "Paid")
EPS = 1e-4


def _round(x, digits):
    x = float(x or 0)
    f = 10 ** digits
    v = math.floor(abs(x) * f + 0.5 + 1e-7) / f
    return -v if x < 0 and v else v


def r2(x):
    return _round(x, 2)


def r4(x):
    return _round(x, 4)


def stage_rate(item, stage_idx, tpl):
    """Rate for one payment stage. Royalty is deducted from the rate and has no stage split."""
    if item.get("royalty_rate"):
        return float(item["rate"]) - float(item["royalty_rate"])
    t = tpl[item["milestone_template"]]
    raw = float(item["rate"]) * float(t["stages"][stage_idx][1]) / 100
    return raw if t["rate_method"] == "exact" else r2(raw)


def line_amount(item, stage_idx, qty, tpl):
    return r2(float(qty or 0) * stage_rate(item, stage_idx, tpl))


def approved_qty(items, vos, max_vo=None):
    """Original quantity plus approved variation changes. max_vo gives the position after that order."""
    out = {i["item_code"]: float(i["original_qty"] or 0) for i in items}
    for vo in vos:
        if vo["status"] != "Approved" or (max_vo is not None and vo["vo_no"] > max_vo):
            continue
        for x in vo["items"]:
            if x["boq_item"] in out:
                out[x["boq_item"]] = r4(out[x["boq_item"]] + float(x["qty_change"] or 0))
    return out


def previous(bills, town, before_ra_no=None):
    """{(item, stage): (qty, amount)} from locked bills of the town, numbered below before_ra_no."""
    acc = {}
    for b in bills:
        if b["town"] != town or b["status"] not in LOCKED:
            continue
        if before_ra_no is not None and b["ra_no"] >= before_ra_no:
            continue
        for x in b["items"]:
            k = (x["boq_item"], x["stage_idx"])
            q, a = acc.get(k, (0.0, 0.0))
            acc[k] = (q + float(x["this_qty"] or 0), a + float(x["this_amount"] or 0))
    return {k: (r4(q), r2(a)) for k, (q, a) in acc.items()}


def recovery_lines(items, vos, bills, town, tpl):
    """Lines that bring earlier bills back to the latest approved quantity."""
    ap, prev = approved_qty(items, vos), previous(bills, town)
    by = {i["item_code"]: i for i in items}
    out = []
    for (code, st), (q, _a) in sorted(prev.items()):
        if q > ap[code] + EPS:
            d = r4(ap[code] - q)
            out.append(dict(boq_item=code, stage_idx=st, this_qty=d, this_amount=line_amount(by[code], st, d, tpl),
                            source="Recovery", reason="Billed above the latest approved quantity"))
    return out


def money(bill):
    works = r2(sum(float(x["this_amount"] or 0) for x in bill["items"]))
    prov = r2(sum(float(x["amount"] or 0) for x in bill.get("provisional", [])))
    gross = r2(works + (prov if bill.get("include_provisional") else 0))
    ded = add = 0.0
    rows = []
    for d in bill.get("deductions", []):
        a = r2(gross * float(d.get("percent") or 0) / 100 + float(d.get("fixed_amount") or 0))
        rows.append(dict(d, amount=a))
        if d.get("type") == "Add":
            add += a
        else:
            ded += a
    net = int(math.floor(gross + add - ded + 0.5))
    return dict(works=works, provisional=prov, gross=gross, deductions=r2(ded), additions=r2(add), net=net, rows=rows)


def check_bill(bill, items, vos, bills, tpl, provisional_sums, unlinked=(), untested=0.0, untested_limit=20.0):
    """Returns [{level: error|warning|info, code, boq_item, stage_idx, message}]. Any error stops submission.
    unlinked: from build_bill. untested: from untested_percent. bill["holds"]: from build_bill."""
    out = []
    by = {i["item_code"]: i for i in items}
    ap, prev = approved_qty(items, vos), previous(bills, bill["town"], bill["ra_no"])

    def add(level, code, message, item=None, stage=None):
        out.append(dict(level=level, code=code, boq_item=item, stage_idx=stage, message=message))

    if not bill["items"] and not bill.get("provisional"):
        add("error", "EMPTY", "The bill has no lines")
    for role in unlinked:
        add("error", "UNLINKED", "No BOQ item linked for " + role)
    if untested_limit and untested > untested_limit:
        add("warning", "UNTESTED", f"Untested pipe is {untested:.1f}% of the laid length. The limit is {untested_limit:g}%")
    for h in bill.get("holds", []):
        if h["hold_after"] > EPS:
            add("info", "HOLD", f"On hold: {h['hold_after']:g}", h["boq_item"], h["stage_idx"])
    now = {}
    for x in bill["items"]:
        k = (x["boq_item"], x["stage_idx"])
        now[k] = r4(now.get(k, 0) + float(x["this_qty"] or 0))
        if x["source"] in ("Adjustment", "Recovery") and not (x.get("reason") or "").strip():
            add("error", "REASON", "Reason is missing", *k)
    for (code, st), q in now.items():
        before = prev.get((code, st), (0, 0))[0]
        cum = r4(before + q)
        if cum > ap[code] + EPS:
            add("warning" if q < 0 else "error", "EXCESS", f"Cumulative {cum:g} is above approved {ap[code]:g}", code, st)
        if cum < -EPS:
            add("error", "NEGATIVE", "Cumulative quantity is negative", code, st)
        t = by[code]["milestone_template"]
        if st > 0 and q > 0 and t in ("Pipe", "Equipment"):
            ref = 0 if t == "Pipe" and st in (1, 2) else st - 1
            done = r4(prev.get((code, ref), (0, 0))[0] + now.get((code, ref), 0))
            if cum > done + EPS:
                add("warning", "SEQUENCE", f"{tpl[t]['stages'][st][0]} {cum:g} is ahead of {tpl[t]['stages'][ref][0]} {done:g}", code, st)
    for (code, st), (q, _a) in prev.items():
        if q > ap[code] + EPS and now.get((code, st), 0) >= 0:
            add("warning", "RECOVERY_PENDING", f"Earlier bills are {q - ap[code]:g} above approved", code, st)
    limits = {p["name"]: float(p["provision"]) for p in provisional_sums}
    for p in bill.get("provisional", []):
        n = p["provisional_sum"]
        c = float(p["amount"] or 0) + sum(float(z["amount"] or 0) for b in bills
                                         if b["town"] == bill["town"] and b["status"] in LOCKED and b["ra_no"] < bill["ra_no"]
                                         for z in b.get("provisional", []) if z["provisional_sum"] == n)
        if c > limits[n] + 0.01:
            add("warning", "PROVISIONAL", f"Provisional sum {n}: claimed {c:.2f}, provision {limits[n]:.2f}")
    return out


# ---------------------------------------------------------------- site entries and linked quantities
ROLES = {"cc": "CC breaking", "soil": "Excavation, soil", "soft": "Excavation, soft rock", "hard": "Excavation, hard rock",
         "refill": "Refilling", "crm": "CRM", "dlc": "DLC", "pqc": "CC pavement (PQC)", "car": "Carriage",
         "pn": "New paver block", "po": "Paver block removal", "pr": "Old paver relaying", "mdpe": "MDPE pipe"}
_RE = {"cc": r"dismantling.*(cement|\bcc\b)", "soil": r"excavation.*soil|all kinds? of soil", "soft": r"soft rock", "hard": r"hard rock",
       "refill": r"refill", "crm": r"crusher run", "dlc": r"dry lean", "pqc": r"^(?!.*(dry lean|dismantl)).*cement concrete pavement",
       "car": r"carriage of excavated", "pn": r"80 mm thick cc paver|new paver", "po": r"taking out.*paver", "pr": r"laying old.*paver",
       "mdpe": r"mdpe"}
# types of pipe, and the words that name them in a BOQ. The first one found counts: "ductile cast iron" is DI
PIPES = ("HDPE", "DI", "PVC", "GI", "MS", "CI", "GRP", "RCC")
_PIPE = (("DI", r"\bdi\b|ductile|\bk-?[79]\b"), ("HDPE", r"hdpe|high density poly"), ("PVC", r"pvc"), ("GI", r"\bg\.?i\b|galvani[sz]ed"),
         ("MS", r"\bm\.?s\b|mild steel"), ("CI", r"\bc\.?i\b|cast iron"), ("GRP", r"\bgrp\b|glass fib(er|re)"), ("RCC", r"\brcc\b|\bnp-?[234]\b"))
_SLAB = {"": 0, "Base": 0, "Up to 10%": 1, "Beyond 10%": 2}


def pipe_kind(name, description=""):
    """Type of pipe of a BOQ item. The name decides, because a description can also name fittings of another material."""
    for s in (name, description):
        for kind, rx in _PIPE:
            if re.search(rx, (s or "").lower()):
                return kind
    return ""


def _f(row, *keys):
    v = 1.0
    for k in keys:
        v *= float(row.get(k) or 0)
    return v


def derive(row, road_deduction=0.4):
    """One site entry -> [{role, qty}]. Field names are those of RA Site Entry.
    Roles for pipes: pipe:<one of PIPES>:<dia>:<lay|test>. For house connections: fer:<saddle dia>."""
    out = []

    def add(role, qty):
        if abs(qty) > 1e-9:
            out.append(dict(role=role, qty=qty))

    kind = row["entry_type"]
    cc, ln = _f(row, "cc_length", "cc_width", "cc_depth"), _f(row, "length")
    dia = "" if kind == "Road restoration" else f"{float(row.get('dia') or 0):g}"
    if kind == "Pipe laying":
        total = _f(row, "length", "soil_width", "soil_depth")
        soil = total - cc if row.get("depth_basis") == "Total with CC" else total
        soft, hard = _f(row, "soft_length", "soft_width", "soft_depth"), _f(row, "hard_length", "hard_width", "hard_depth")
        pipe = math.pi / 4 * (float(row["dia"]) / 1000) ** 2 * ln
        add(f"pipe:{row['pipe_type']}:{dia}:lay", ln)
        for role, q in (("cc", cc), ("soil", soil), ("soft", soft), ("hard", hard)):
            add(role, q)
        dug = cc + soil + soft + hard
        if dug:
            rock = soft + hard if row["pipe_type"] == "DI" else 0
            add("refill", dug - pipe - _f(row, "cc_length", "cc_width") * road_deduction - rock)
            add("car", pipe)
    elif kind == "Pipe testing":
        add(f"pipe:{row['pipe_type']}:{dia}:test", ln)
    elif kind == "Road restoration":
        thick = 0.0
        for role, k in (("crm", "crm_thickness"), ("dlc", "dlc_thickness"), ("pqc", "pqc_thickness")):
            thick += float(row.get(k) or 0)
            add(role, _f(row, "length", "width", k))
        add("car", _f(row, "length", "width") * thick)
        for role, k in (("pn", "paver_new"), ("po", "paver_removed"), ("pr", "paver_relaid")):
            add(role, _f(row, k))
    elif kind == "House connection":
        dug = _f(row, "length", "soil_width", "soil_depth")
        add(f"fer:{dia}", 1)
        add("mdpe", _f(row, "mdpe_length"))
        add("cc", cc)
        add("soil", dug - cc)
        if cc:
            add("pqc", dug - 0.03 * _f(row, "soil_width", "length"))
        else:
            add("refill", dug)
    return out


def link_key(role):
    p = role.split(":")
    return p[1] + p[2] if p[0] == "pipe" else "F" + p[1] if p[0] == "fer" else role


def family(items, base):
    """Base item and its rate slabs, in the order they are filled."""
    return sorted((i for i in items if (i.get("base_item") or i["item_code"]) == base), key=lambda i: _SLAB[i.get("rate_slab") or ""])


def auto_link(items, approved, key):
    """Suggests the BOQ item for a link key from its description. A person can change it in Setup."""
    bases = [i for i in items if not i.get("base_item")]
    name = lambda i: i["item_name"].lower()
    text = lambda i: (i["item_name"] + " " + (i.get("description") or "")).lower()
    m = re.match("^(" + "|".join(PIPES) + r"|F)([\d.]+)$", key)
    if m:
        dia = re.compile(r"(^|[^\d.])" + re.escape(m[2]) + r" ?(mm|x)")
        if m[1] == "F":
            c = [i for i in bases if "ferrule" in text(i) and dia.search(name(i)) and re.search(r"x ?15|15 ?mm", name(i))]
        else:
            c = [i for i in bases if i["milestone_template"] == "Pipe" and dia.search(name(i))]
            if m[1] == "DI":
                c = [i for i in c if re.search(r"\bdi\b|ductile|k-?9", text(i)) and not re.search(r"flanged|collar|raw water", text(i))]
            elif m[1] == "HDPE":
                c = [i for i in c if not re.search(r"k-?9|ductile", text(i)) and pipe_kind(i["item_name"], i.get("description")) in ("", "HDPE")]
            else:
                c = [i for i in c if pipe_kind(i["item_name"], i.get("description")) == m[1]]
    else:
        rx = re.compile(_RE[key])
        c = [i for i in bases if rx.search(name(i))] or [i for i in bases if rx.search(text(i))]
    cap = lambda i: sum(max(0, approved[x["item_code"]]) for x in family(items, i["item_code"]))
    c.sort(key=lambda i: 0 if cap(i) > 0 else 1)
    return c[0]["item_code"] if c else ""


def link_of(items, approved, links, role, tpl):
    """(item_code, stage_idx), None when nothing is linked, or "skip" when the town says: do not bill.
    links = {link_key: item_code or "-"} from RA Contract. Pass only the items of that town."""
    key = link_key(role)
    by = {i["item_code"]: i for i in items}
    code = links.get(key)
    if code == "-":
        return "skip"
    if code not in by:
        code = auto_link(items, approved, key)
    if not code:
        return None
    p, rx = role.split(":"), None
    if p[0] == "pipe":
        rx = "lay" if p[3] == "lay" else "test"
    elif p[0] == "fer" or role == "mdpe":
        rx = r"install|fit(?!tings)"
    st = 0
    if rx:
        st = next((n for n, s in enumerate(tpl[by[code]["milestone_template"]]["stages"]) if re.search(rx, s[0], re.I)), 0)
    return code, st


# ---------------------------------------------------------------- bill lines with rate slabs and hold
def hold_before(bills, town, ra_no):
    """Quantities still on hold after the last locked bill: {(base item, stage): qty}"""
    b = max((x for x in bills if x["town"] == town and x["status"] in LOCKED and x["ra_no"] < ra_no), key=lambda x: x["ra_no"], default=None)
    return {(h["boq_item"], h["stage_idx"]): float(h["hold_after"]) for h in (b or {}).get("holds", []) if float(h["hold_after"]) > 1e-6}


def build_bill(bill, items, vos, bills, entries, measurements, tpl, links=None, rule="Hold", road_deduction=0.4):
    """Recalculates an open bill from its site data.
    entries      : RA Site Entry rows of this bill
    measurements : RA Measurement rows of this bill (other items)
    bill["manual_holds"] : [{boq_item, stage_idx, qty, reason}]   bill["recover_excess"] : 1 or 0
    Returns dict(items, holds, unlinked). Adjustment lines already in the bill are kept.

    For each base item and stage:  C = billed before + measured now + on hold before
    billed cumulative = min(C, sum of approved slabs) less manual hold.   hold after = C - billed cumulative.
    Slabs are filled in order: Base, Up to 10%, Beyond 10%."""
    items = [i for i in items if i["town"] == bill["town"]]
    ap = approved_qty(items, vos)
    prev = previous(bills, bill["town"], bill["ra_no"])
    pool, count, unlinked = {}, {}, []
    base_of = {i["item_code"]: i.get("base_item") or i["item_code"] for i in items}

    def put(k, q):
        pool[k] = pool.get(k, 0.0) + q
        count[k] = count.get(k, 0) + 1

    cache = {}
    for r in entries:
        for x in derive(r, road_deduction):
            if x["role"] not in cache:
                cache[x["role"]] = link_of(items, ap, links or {}, x["role"], tpl)
            to = cache[x["role"]]
            if to is None:
                if x["role"] not in unlinked:
                    unlinked.append(x["role"])
            elif to != "skip":
                put(to, x["qty"])
    for m in measurements:
        put((base_of[m["boq_item"]], m["stage_idx"]), float(m["qty"]))
    before = hold_before(bills, bill["town"], bill["ra_no"])
    recover = bool(bill.get("recover_excess", 1))
    keys = list(dict.fromkeys([*pool, *before]))
    if recover:
        keys += [k for k in dict.fromkeys((base_of[c], s) for (c, s), (q, _a) in prev.items() if q > ap[c] + EPS) if k not in keys]
    manual = {(h["boq_item"], h["stage_idx"]): float(h["qty"]) for h in bill.get("manual_holds", []) if float(h["qty"]) > 0}
    lines, holds = [], []
    for base, st in keys:
        fam = family(items, base)
        now, h0 = r4(pool.get((base, st), 0)), r4(before.get((base, st), 0))
        pv = [prev.get((i["item_code"], st), (0, 0))[0] for i in fam]
        cap = [max(0.0, ap[i["item_code"]]) for i in fam]
        billed = sum(pv)
        c = billed + now + h0
        man = manual.get((base, st), 0.0)
        target = c if rule == "Block" else min(c, sum(cap))
        if not recover:
            target = max(target, min(billed, c))
        if man:
            target = max(min(billed, target), target - man)
        d, take = target - billed, [0.0] * len(fam)
        if recover:
            for n in range(len(fam)):
                if pv[n] > cap[n] + 1e-6:
                    take[n] = cap[n] - pv[n]
                    d -= take[n]
        if d >= 0:
            for n in range(len(fam)):
                q = min(max(0.0, cap[n] - pv[n] - take[n]), d)
                take[n] += q
                d -= q
        else:
            for n in reversed(range(len(fam))):
                if d >= -1e-9:
                    break
                q = max(-(pv[n] + take[n]), d)
                take[n] += q
                d -= q
        if d > 1e-6:
            take[-1] += d
        for i, q in zip(fam, take):
            q = r4(q)
            if abs(q) < 1e-4:
                continue
            lines.append(dict(boq_item=i["item_code"], stage_idx=st, this_qty=q, this_amount=line_amount(i, st, q, tpl),
                              source="Recovery" if q < 0 else "Measurement",
                              reason="Billed above the latest approved quantity" if q < 0 else ""))
        h1 = max(0.0, r4(c - target))
        if now or h0 or h1:
            holds.append(dict(boq_item=base, stage_idx=st, hold_before=h0, measured_qty=now, billed_qty=r4(target - billed),
                              hold_after=h1, manual_qty=man))
    lines += [x for x in bill.get("items", []) if x["source"] == "Adjustment"]
    return dict(items=lines, holds=holds, unlinked=unlinked)


def hold_value(items, base, stage_idx, qty, tpl):
    """Hold is valued at the last slab of the item."""
    return line_amount(family(items, base)[-1], stage_idx, qty, tpl)


def untested_percent(bill, items, bills):
    """Laid but untested pipe as a percentage of the laid length, all sizes together."""
    prev, laid, tested = previous(bills, bill["town"], bill["ra_no"]), 0.0, 0.0
    codes = {i["item_code"] for i in items if i["town"] == bill["town"] and i["milestone_template"] == "Pipe"}
    for c in codes:
        laid += prev.get((c, 2), (0, 0))[0]
        tested += prev.get((c, 3), (0, 0))[0]
    for x in bill["items"]:
        if x["boq_item"] in codes:
            laid += x["this_qty"] if x["stage_idx"] == 2 else 0
            tested += x["this_qty"] if x["stage_idx"] == 3 else 0
    return r2(max(0.0, laid - tested) / laid * 100) if laid else 0.0


def split_variation(items, vos, base, qty):
    """Increase of a base item -> (quantity at the BOQ rate, quantity beyond 10% of the original)"""
    ap = approved_qty(items, vos)
    fam = family(items, base)
    cur = sum(ap[i["item_code"]] for i in fam if i.get("rate_slab") != "Beyond 10%")
    a = r4(max(0.0, min(qty, fam[0]["original_qty"] * 1.1 - cur)))
    return a, r4(qty - a)


_A = ("", "One Two Three Four Five Six Seven Eight Nine Ten Eleven Twelve Thirteen Fourteen Fifteen Sixteen "
      "Seventeen Eighteen Nineteen")
_ONES = [""] + _A[1].split()
_TENS = ["", ""] + "Twenty Thirty Forty Fifty Sixty Seventy Eighty Ninety".split()


def in_words(n):
    """Indian numbering: 6207740 -> Sixty Two Lakh Seven Thousand Seven Hundred Forty"""
    n = int(n)
    if n < 0:
        return "Minus " + in_words(-n)
    if n == 0:
        return "Zero"

    def two(x):
        return _ONES[x] if x < 20 else (_TENS[x // 10] + (" " + _ONES[x % 10] if x % 10 else ""))

    parts = []
    if n >= 10**7:
        parts.append(in_words(n // 10**7) + " Crore")
        n %= 10**7
    for size, label in ((10**5, "Lakh"), (10**3, "Thousand"), (100, "Hundred")):
        if n >= size:
            parts.append(two(n // size) + " " + label)
            n %= size
    if n:
        parts.append(two(n))
    return " ".join(parts)
