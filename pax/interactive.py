"""Interactive `pax`: a guided, menu-driven session over the same engine.

Run `pax` with no arguments (or `pax interactive`). Everything is picked from
lists built from the loaded policy packs and FHIR data; nothing to memorise.
Standard library only.
"""
from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

from .engine import Engine
from .explain import MARK, to_json, to_text
from .models import CriterionResult, Decision, PARequest, Perspective, Requirement, Status
from .policy import PolicyPack
from .sources import InMemorySource

try:  # arrow keys / history in prompts where available
    import readline  # noqa: F401
except ImportError:  # pragma: no cover
    pass


# ---------------------------------------------------------------- styling
class _Style:
    def __init__(self) -> None:
        self.on = sys.stdout.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"

    def _c(self, code: str, s: str) -> str:
        return f"\033[{code}m{s}\033[0m" if self.on else s

    def bold(self, s): return self._c("1", s)
    def dim(self, s): return self._c("2", s)
    def green(self, s): return self._c("32", s)
    def red(self, s): return self._c("31", s)
    def yellow(self, s): return self._c("33", s)
    def cyan(self, s): return self._c("36", s)


S = _Style()
STATUS_COLOR = {Status.MET: S.green, Status.NOT_MET: S.red, Status.UNKNOWN: S.yellow}


class _Back(Exception):
    """User asked to go back to the previous menu."""


# ---------------------------------------------------------------- prompts
def _ask(prompt: str, default: str | None = None) -> str:
    hint = f" {S.dim(f'[{default}]')}" if default else ""
    try:
        ans = input(f"{S.cyan('?')} {prompt}{hint}: ").strip()
    except EOFError:
        print()
        raise KeyboardInterrupt
    if ans.lower() in ("b", "back"):
        raise _Back
    return ans or (default or "")


def _choose(title: str, options: list[tuple[str, str]], default: int = 1, allow_other: str | None = None):
    """Numbered menu. options = [(value, label)]. Returns the chosen value,
    or ('other', text) when `allow_other` is set and the user types free text."""
    print(f"\n{S.bold(title)}")
    for i, (_, label) in enumerate(options, 1):
        print(f"  {S.cyan(str(i).rjust(2))}  {label}")
    extra = f", or type {allow_other}" if allow_other else ""
    while True:
        ans = _ask(f"Choose 1-{len(options)}{extra} {S.dim('(b = back)')}", str(default))
        if ans.isdigit() and 1 <= int(ans) <= len(options):
            return options[int(ans) - 1][0]
        if allow_other and ans:
            return ("other", ans)
        print(S.red(f"  Please enter a number between 1 and {len(options)}."))


def _confirm(prompt: str, default: bool = True) -> bool:
    ans = _ask(f"{prompt} {S.dim('(y/n)')}", "y" if default else "n").lower()
    return ans.startswith("y")


# ---------------------------------------------------------------- catalogue
def _packs(engine: Engine) -> list[PolicyPack]:
    seen, out = set(), []
    for pack in sorted(engine.policies._index.values(), key=lambda p: (p.payer_id, p.policy_id)):
        if id(pack) not in seen:
            seen.add(id(pack))
            out.append(pack)
    return out


def _patients(engine: Engine) -> list[tuple[str, str]]:
    out = []
    for src in engine.sources:
        if not isinstance(src, InMemorySource):
            continue
        for r in src._res:
            if r.get("resourceType") != "Patient":
                continue
            pid = r.get("id", "?")
            bits = []
            name = (r.get("name") or [{}])[0]
            full = " ".join(name.get("given", []) + [name.get("family", "")]).strip()
            if full:
                bits.append(full)
            if r.get("gender"):
                bits.append(r["gender"])
            if r.get("birthDate"):
                try:
                    b = date.fromisoformat(r["birthDate"])
                    t = date.today()
                    bits.append(f"age {t.year - b.year - ((t.month, t.day) < (b.month, b.day))}")
                except ValueError:
                    pass
            n = sum(1 for x in src._res if x.get("resourceType") != "Patient"
                    and (x.get("subject") or x.get("patient") or {}).get("reference", "").endswith(f"/{pid}"))
            bits.append(f"{n} records")
            out.append((pid, f"{S.bold(pid)}  {S.dim(' · '.join(bits))}"))
    return sorted(out)


# ---------------------------------------------------------------- rendering
REQ_STYLE = {Requirement.REQUIRED: S.yellow, Requirement.NOT_REQUIRED: S.green, Requirement.UNKNOWN: S.red}


def _summary(d: Decision) -> None:
    r = d.request
    bar = "─" * 60
    print(f"\n{S.dim(bar)}")
    print(f" Patient {S.bold(r.patient_id)} · procedure {S.bold(r.service_code)} · payer {S.bold(r.payer_id)}"
          f" · {r.perspective.value} view")
    print(S.dim(bar))
    print(f" Prior authorization   {REQ_STYLE[d.requirement](S.bold(d.requirement.value))}")
    if d.policy_id:
        print(f" Policy                {d.policy_id} v{d.policy_version} — {d.policy_title}")
    if d.eligibility:
        e = d.eligibility
        ok = e["status"] == "ACTIVE"
        print(f" Coverage              {(S.green if ok else S.red)(e['status'])}"
              f"{'  ' + e['plan_id'] if e.get('plan_id') else ''}  {S.dim(e['reason'])}")
    if d.criteria:
        color = STATUS_COLOR[d.determination]
        print(f" Criteria              {color(MARK[d.determination] + ' ' + d.determination.value)}"
              f"  {S.dim(d.criteria.reason)}")
    print(f"\n {S.bold('Next action:')} {S.cyan(d.next_action.code.value)}")
    print(f"   {d.next_action.summary}")
    for item in d.next_action.items:
        print(f"   {S.yellow('•')} {item}")
    if d.criteria:
        print(f"\n {S.bold('Criteria at a glance:')}")
        _glance(d.criteria, 1)
    print(S.dim(bar))


def _glance(c: CriterionResult, depth: int) -> None:
    for k in c.children:
        cite = S.dim(f"  [{k.citation}]") if k.citation else ""
        print(f"{'  ' * depth} {STATUS_COLOR[k.status](MARK[k.status])} {k.description}{cite}")
        if k.children:
            _glance(k, depth + 1)


def _trace(d: Decision) -> str:
    text = to_text(d)
    if not S.on:
        return text
    for st, mark in MARK.items():
        text = text.replace(f"{mark} ", f"{STATUS_COLOR[st](mark)} ")
    return text


# ---------------------------------------------------------------- flows
class Session:
    def __init__(self, engine: Engine, policies_path: str, data_path: str | None):
        self.engine = engine
        self.policies_path = policies_path
        self.data_path = data_path
        self.last: dict[str, str] = {}

    # -- pick helpers
    def pick_patient(self) -> str:
        pts = self._patient_list()
        if not pts:
            return _ask("Patient ID", self.last.get("patient"))
        default = next((i for i, (v, _) in enumerate(pts, 1) if v == self.last.get("patient")), 1)
        v = _choose("Which patient?", pts, default, allow_other="another patient ID")
        return v[1] if isinstance(v, tuple) else v

    def _patient_list(self):
        return _patients(self.engine)

    def pick_service(self) -> tuple[str, str]:
        rows = []
        for p in _packs(self.engine):
            for code in p.service_codes:
                rows.append(((p.payer_id, code),
                             f"{S.bold(code):<8} {p.title}  {S.dim(f'{p.payer_id} · {p.policy_id} v{p.version}')}"))
        rows.append((None, S.dim("Something else (enter procedure code and payer)")))
        last = (self.last.get("payer"), self.last.get("procedure"))
        default = next((i for i, (v, _) in enumerate(rows, 1) if v == last), 1)
        v = _choose("Which procedure?", rows, default)
        if v is None:
            code = _ask("Procedure code (CPT/HCPCS)", self.last.get("procedure"))
            payer = _ask("Payer ID", self.last.get("payer"))
            return payer.upper(), code
        return v

    def pick_perspective(self) -> Perspective:
        opts = [(Perspective.PROVIDER, "Provider  — what do I need before submitting?"),
                (Perspective.PAYER, "Payer     — how should this request be routed?")]
        default = 2 if self.last.get("perspective") == Perspective.PAYER.value else 1
        return _choose("Whose point of view?", opts, default)

    # -- flows
    def check(self) -> None:
        patient = self.pick_patient()
        payer, code = self.pick_service()
        persp = self.pick_perspective()
        when = _ask("Service date (YYYY-MM-DD)", self.last.get("date") or date.today().isoformat())
        try:
            date.fromisoformat(when)
        except ValueError:
            print(S.red(f"  '{when}' is not a valid date; using today."))
            when = date.today().isoformat()
        self.last.update(patient=patient, payer=payer, procedure=code, perspective=persp.value, date=when)
        self._run(PARequest(patient, code, payer, persp, service_date=when))

    def _run(self, req: PARequest) -> None:
        try:
            d = self.engine.check(req)
        except Exception as e:  # surface engine/data errors without dropping the session
            print(S.red(f"\n  Could not run the check: {e}"))
            return
        _summary(d)
        while True:
            other = Perspective.PAYER if req.perspective == Perspective.PROVIDER else Perspective.PROVIDER
            act = _choose("What next?", [
                ("trace", "Show the full decision trace (evidence + citations)"),
                ("flip", f"See the same request from the {other.value} side"),
                ("json", "Show as JSON"),
                ("save", "Save this decision to a file"),
                ("again", "Check another request"),
                ("menu", "Back to main menu"),
            ], 1)
            if act == "trace":
                print("\n" + _trace(d))
            elif act == "flip":
                req = PARequest(req.patient_id, req.service_code, req.payer_id, other, service_date=req.service_date)
                self.last["perspective"] = other.value
                d = self.engine.check(req)
                _summary(d)
            elif act == "json":
                print(to_json(d))
            elif act == "save":
                self._save(d)
            elif act == "again":
                return self.check()
            else:
                return

    def _save(self, d: Decision) -> None:
        fmt = _choose("Save as", [("json", "JSON (machine-readable)"), ("txt", "Text (decision trace)")], 1)
        r = d.request
        name = _ask("File name", f"pax-{r.patient_id}-{r.service_code}-{r.perspective.value}.{fmt}")
        try:
            Path(name).write_text(to_json(d) if fmt == "json" else to_text(d))
            print(S.green(f"  Saved {Path(name).resolve()}"))
        except OSError as e:
            print(S.red(f"  Could not save: {e}"))

    def requires(self) -> None:
        payer, code = self.pick_service()
        req = self.engine.requires_pa(payer, code)
        pack = self.engine.policies.lookup(payer, code)
        print(f"\n  {code} with {payer}: prior authorization {REQ_STYLE[req](S.bold(req.value))}"
              + (S.dim(f"  ({pack.policy_id} v{pack.version} — {pack.title})") if pack else ""))
        if req == Requirement.UNKNOWN:
            print(S.dim("  No policy pack is loaded for this payer, so PAx cannot say."))

    def policies(self) -> None:
        packs = _packs(self.engine)
        if not packs:
            print(S.yellow("\n  No policy packs loaded."))
            return
        p = _choose("Loaded policy packs — pick one for details", [
            (p, f"{S.bold(p.policy_id)} v{p.version}  {p.title}  {S.dim(p.payer_id + ' · ' + ', '.join(p.service_codes))}")
            for p in packs])
        print(f"\n  {S.bold(p.title)}  ({p.policy_id} v{p.version}, payer {p.payer_id})")
        print(f"  Procedures: {', '.join(p.service_codes)}   PA required: {'yes' if p.pa_required else 'no'}"
              + (f"   effective {p.effective}" if p.effective else ""))
        print(f"\n  {S.bold('Criteria:')}")
        _criteria_tree(p.criteria, 2)

    def pilot(self) -> None:
        from .pilot import CaseFileError, load_cases, render_report, run_pilot, write_outputs
        print(S.dim("\n  Replays historical PA cases through PAx (payer view) and compares with what reviewers decided."
                    "\n  Shadow mode: nothing is written to any system. Columns: case_id, patient_id, service_code,"
                    "\n  payer_id, service_date, outcome (approved / denied / pended / withdrawn)."))
        sample = Path(self.policies_path).parent / "pilot" / "historical-cases.csv"
        path = _ask("Historical cases file (CSV or JSONL)",
                    self.last.get("cases") or (str(sample) if sample.exists() else None))
        try:
            cases = load_cases(path)
        except (CaseFileError, ValueError) as e:
            print(S.red(f"  {e}"))
            return
        self.last["cases"] = path
        mins = _ask("Average minutes a reviewer spends per case (Enter to skip)", self.last.get("minutes", ""))
        try:
            minutes = float(mins) if mins else None
        except ValueError:
            minutes = None
        if minutes:
            self.last["minutes"] = mins
        print(S.dim(f"  Evaluating {len(cases)} case(s)…"))
        results, summary = run_pilot(self.engine, cases, minutes)
        report = render_report(summary, results)
        if S.on:
            for word, color in (("PAX_MET_HUMAN_DENIED", S.red), ("HUMAN_APPROVED_PAX_CRITERIA_NOT_MET", S.yellow),
                                ("HUMAN_APPROVED_PAX_MISSING_EVIDENCE", S.yellow), ("AGREE_APPROVE", S.green),
                                ("AGREE_NOT_CLEARED", S.green)):
                report = report.replace(word, color(word))
        print("\n" + report)
        if _confirm("\nSave report.txt, summary.json and cases.csv?", True):
            out = _ask("Folder", "pilot-results")
            try:
                print(S.green(f"  Saved to {write_outputs(out, results, summary, render_report(summary, results)).resolve()}"))
            except OSError as e:
                print(S.red(f"  Could not save: {e}"))

    def settings(self) -> None:
        print(f"\n  Policies: {S.bold(self.policies_path)}   Data: {S.bold(self.data_path or '(none)')}")
        pol = _ask("Policy pack file or folder", self.policies_path)
        data = _ask("FHIR data file or folder", self.data_path or "")
        try:
            self.engine = Engine.from_paths(pol, data or None)
            self.policies_path, self.data_path = pol, data or None
            print(S.green(f"  Loaded {len(_packs(self.engine))} policy pack(s), "
                          f"{len(self._patient_list())} patient(s)."))
        except Exception as e:
            print(S.red(f"  Could not load: {e}. Keeping previous settings."))

    def loop(self) -> int:
        n_pol, n_pt = len(_packs(self.engine)), len(self._patient_list())
        print(S.bold("\n  PAx — Prior Authorization Intelligence"))
        print(S.dim(f"  {n_pol} policy pack(s) · {n_pt} patient(s) loaded · Ctrl-C to quit · b = back\n"))
        actions = [
            ("check", "Check a patient's prior authorization"),
            ("requires", "Is prior authorization required for a procedure?"),
            ("policies", "Browse policy packs"),
            ("pilot", "Run a shadow pilot on historical cases"),
            ("settings", "Change policy / data folders"),
            ("quit", "Quit"),
        ]
        while True:
            try:
                act = _choose("What would you like to do?", actions, 1)
                if act == "quit":
                    break
                getattr(self, act)()
            except _Back:
                continue
            except KeyboardInterrupt:
                break
        print(S.dim("\n  Bye."))
        return 0


def _criteria_tree(node: dict, depth: int) -> None:
    desc = node.get("description") or node.get("id") or node.get("op", "")
    cite = S.dim(f"  [{node['citation']}]") if node.get("citation") else ""
    kids = node.get("all_of") or node.get("any_of") or []
    op = "all of" if "all_of" in node else "any of" if "any_of" in node else None
    label = f"{desc}" + (S.dim(f"  (needs {op})") if kids and op else "")
    hint = S.dim(f"  — {node['hint']}") if node.get("hint") else ""
    print(f"{'  ' * depth}• {label}{cite}{hint}")
    for k in kids:
        if isinstance(k, dict):
            _criteria_tree(k, depth + 1)


def run(policies: str, data: str | None) -> int:
    try:
        engine = Engine.from_paths(policies, data)
    except Exception as e:
        print(S.red(f"Could not load policies/data ({policies}, {data}): {e}"))
        return 1
    return Session(engine, policies, data).loop()
