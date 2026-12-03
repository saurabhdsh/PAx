"""X12 278 (005010X217) bridge: request -> Submission, case -> 278 response.

Most prior auth still arrives as X12 278 through clearinghouses. This bridge
reads the parts PAx needs (payer, member, services, dates, diagnoses, urgency)
and writes a 278 response with an HCR review decision per service, echoing the
requester's identifiers and trace numbers.

Scope: a pragmatic subset for pilots and testing. In production, put a
certified EDI translator (with TA1/999 acknowledgments and full loop
validation) in front, and hand PAx the parsed transaction or a PAS bundle.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import cases as C
from .pas import Submission, ServiceLine, line_codes


class X12Error(ValueError):
    pass


def _separators(text: str) -> tuple[str, str, str]:
    text = text.lstrip()
    if not text.startswith("ISA") or len(text) < 106:
        raise X12Error("not an X12 interchange (missing ISA header)")
    el = text[3]
    # ISA has 16 elements: after the 16th separator comes ISA16 (component separator),
    # then the segment terminator.
    seps = [i for i, c in enumerate(text[:200]) if c == el][:16]
    if len(seps) < 16:
        raise X12Error("malformed ISA header")
    return el, text[seps[15] + 1], text[seps[15] + 2]


def _segments(text: str) -> tuple[list[list[str]], tuple[str, str, str]]:
    el, comp, term = _separators(text)
    segs = []
    for raw in text.strip().split(term):
        raw = raw.strip("\r\n \t")
        if raw:
            segs.append(raw.split(el))
    return segs, (el, comp, term)


def _get(seg: list[str], i: int) -> str:
    return seg[i].strip() if len(seg) > i else ""


def _icd(code: str) -> str:
    code = code.strip().upper()
    return f"{code[:3]}.{code[3:]}" if len(code) > 3 and "." not in code else code


def _date(dtp: list[str]) -> str | None:
    fmt, val = _get(dtp, 2), _get(dtp, 3)
    d = val.split("-")[0] if fmt == "RD8" else val
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 and d.isdigit() else None


def parse_278(text: str) -> Submission:
    segs, (el, comp, term) = _segments(text)
    ids = [s[0] for s in segs]
    if "ST" not in ids or _get(segs[ids.index("ST")], 1) != "278":
        raise X12Error("interchange does not contain a 278 transaction")
    isa, gs = segs[0], next((s for s in segs if s[0] == "GS"), [])
    bht = next((s for s in segs if s[0] == "BHT"), [])

    level, payer, member, requester, subscriber, dmg = "", None, None, None, None, None
    event: dict[str, Any] = {"um": None, "trn": None, "date": None}
    items: list[dict[str, Any]] = []
    diagnoses: list[str] = []
    for s in segs:
        tag = s[0]
        if tag == "HL":
            level = _get(s, 3)
            if level == "SS":
                items.append({"um": None, "trn": None, "date": None, "sv": None})
        elif tag == "NM1":
            role = _get(s, 1)
            if role == "X3":
                payer, payer_seg = _get(s, 9) or _get(s, 3), s
            elif role == "1P":
                requester = s
            elif role == "IL":
                member, subscriber = _get(s, 9), s
        elif tag == "DMG" and level in ("22", "23"):
            dmg = s
        elif tag == "HI":
            diagnoses += [_icd(e.split(comp)[1]) for e in s[1:] if comp in e and e.split(comp)[1]]
        elif tag in ("UM", "TRN", "DTP"):
            target = items[-1] if level == "SS" and items else event if level == "EV" else None
            if target is None:
                continue
            if tag == "UM":
                target["um"] = s
            elif tag == "TRN":
                target["trn"] = s
            elif _get(s, 1) in ("472", "AAH", "435"):
                target["date"] = _date(s)
        elif tag in ("SV1", "SV2") and level == "SS" and items:
            comp_el = _get(s, 1) if tag == "SV1" else _get(s, 2)
            parts = comp_el.split(comp)
            if len(parts) >= 2 and parts[1]:
                items[-1]["sv"] = s
                items[-1]["code"] = parts[1]

    if not payer:
        raise X12Error("278 has no UMO (NM1*X3) payer identifier")
    if not member:
        raise X12Error("278 has no subscriber (NM1*IL) member id")
    lines, kept = [], []
    for i, it in enumerate(items, 1):
        if it.get("code"):
            lines.append(ServiceLine(i, it["code"], it["date"] or event["date"]))
            kept.append(it)
    if not lines:
        raise X12Error("278 has no service lines with a procedure code (SV1/SV2 under HL*SS)")
    um = event["um"] or (kept[0]["um"] if kept else None) or []
    expedited = _get(um, 6) in ("U", "03")
    trace = _get(event["trn"] or [], 2) or _get(bht, 3)
    return Submission(
        source="x12", external_id=trace or None, patient_id=member, payer_id=payer.upper(),
        priority=C.EXPEDITED if expedited else C.STANDARD, items=lines, diagnosis_codes=diagnoses, raw=text,
        meta={"seps": [el, comp, term], "isa": isa, "gs": gs, "bht": bht, "payer_nm1": payer_seg,
              "requester": requester, "subscriber": subscriber, "dmg": dmg, "event_um": event["um"],
              "event_trn": event["trn"], "items": [{"um": it["um"], "trn": it["trn"], "sv": it["sv"]} for it in kept]})


def build_278_response(case: dict[str, Any]) -> str:
    ctx = case.get("response_body") or {}
    m = ctx.get("meta") or {}
    if ctx.get("source") != "x12" or not m.get("isa"):
        raise X12Error("case did not arrive as X12; use the FHIR response instead")
    el, comp, term = m["seps"]
    now = datetime.now(timezone.utc)
    seg = lambda *e: el.join(str(x) for x in e).rstrip(el)  # noqa: E731
    isa = list(m["isa"])
    # swap sender/receiver, keep control number, set date/time
    isa[5], isa[6], isa[7], isa[8] = isa[7], isa[8], isa[5], isa[6]
    isa[9], isa[10] = now.strftime("%y%m%d"), now.strftime("%H%M")
    gs = list(m["gs"]) or ["GS", "HI", "", "", "", "", "1", "X", "005010X217"]
    gs[2], gs[3] = (gs[3] if len(gs) > 3 else ""), (gs[2] if len(gs) > 2 else "")
    gs[4], gs[5] = now.strftime("%Y%m%d"), now.strftime("%H%M")

    body = [seg("ST", "278", "0001", "005010X217"),
            seg("BHT", "0007", "11", _get(m.get("bht") or [], 3) or case["case_id"],
                now.strftime("%Y%m%d"), now.strftime("%H%M"))]
    hl = 1
    body += [seg("HL", hl, "", "20", "1"), el.join(m["payer_nm1"])]
    if m.get("requester"):
        hl += 1
        body += [seg("HL", hl, hl - 1, "21", "1"), el.join(m["requester"])]
    hl += 1
    sub_hl = hl
    body += [seg("HL", hl, hl - 1, "22", "1"), el.join(m["subscriber"])]
    if m.get("dmg"):
        body.append(el.join(m["dmg"]))
    hl += 1
    ev_hl = hl
    body.append(seg("HL", hl, sub_hl, "EV", "1"))
    if m.get("event_trn"):
        body.append(seg("TRN", "2", *m["event_trn"][2:]))
    if m.get("event_um"):
        body.append(el.join(m["event_um"]))
    lines = line_codes(case)
    overall = "A4" if any(l["x12"] == "A4" for l in lines) else lines[0]["x12"] if lines else "A4"
    cert = case.get("auth_number") if overall in ("A1", "A2") else ""
    body.append(seg("HCR", overall, cert or ""))
    body.append(seg("REF", "NT", case["case_id"]))
    for l, it in zip(lines, m.get("items") or []):
        hl += 1
        body.append(seg("HL", hl, ev_hl, "SS", "0"))
        if it.get("trn"):
            body.append(seg("TRN", "2", *it["trn"][2:]))
        if it.get("um"):
            body.append(el.join(it["um"]))
        num = case.get("auth_number") if l["x12"] in ("A1", "A2", "A6") else ""
        body.append(seg("HCR", l["x12"], num or "", l.get("reason_code") or ""))
        if it.get("sv"):
            body.append(el.join(it["sv"]))
        msg = l["message"]
        if l.get("items") and l["x12"] == "A4" and case["status"] == C.PENDED_INFO:
            msg += " Needed: " + "; ".join(l["items"])
        clean = msg.replace(": ", " - ")
        for ch in (el, term, comp):
            clean = clean.replace(ch, " ")
        body.append(seg("MSG", clean[:264]))
    body.append(seg("SE", len(body) + 1, "0001"))
    out = [el.join(isa), el.join(gs)] + body + [seg("GE", "1", _get(gs, 6) or "1"),
                                                seg("IEA", "1", _get(isa, 13))]
    return term.join(out) + term
