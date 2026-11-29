"""FastAPI service. Serves the API under /api and the front end at /."""
from __future__ import annotations

import csv
import hashlib
import io
import os
import threading
from decimal import Decimal
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .analysis import analyse, parse_check
from .checks import DEFAULT_COSTS, FRICTION_MINUTES, possible_outcomes
from .explain import HYPOTHESES, Config, explain
from .instrument import ASSAY_METHODS, bound
from .ledger import EVENT_TYPES, Event, compute_balance, effective_ledger
from .store import Store, new_id, now
from .units import UG_PER_UNIT, fmt_g, from_ug, to_decimal, to_ug
from .wording import CHECK_TEXT, HYP_TEXT, LANGS, TYPE_LABEL

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("TARAZU_DATA", ROOT / "data"))
FRONT = ROOT / "frontend"
store = Store(os.environ.get("TARAZU_DB", DATA / "tarazu.sqlite3"))
SLIPS = DATA / "slips"
SLIPS.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Tarazu", version=__version__,
              description="Fine-metal dispute investigator. Weighs the evidence; never accuses.")
_last_harness: dict = {}
_harness_lock = threading.Lock()
MAX_SLIP_BYTES = 8 * 1024 * 1024

_COMPRESSED = (".woff2", ".png", ".jpg", ".jpeg", ".webp", ".wasm", ".zip", ".whl")


def _install_transport(app_) -> None:
    """Server only: gzip text responses and set caching rules (the app's in-process dispatcher needs neither).

    Pages, scripts and styles revalidate with their ETag on every load (a 304 costs a few bytes), so an
    update is never stuck behind a cache. Fonts have content-hashed names and are cached for a year.
    """
    if not hasattr(app_, "add_middleware"):
        return
    from starlette.middleware.gzip import GZipMiddleware
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    class _RequestLimit:
        """Reject oversized bodies before the API or multipart parser consumes them."""

        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
                return await self.app(scope, receive, send)
            limit = MAX_SLIP_BYTES + 65536 if scope["path"] == "/api/documents" else 256 * 1024
            chunks = []
            size = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                size += len(message["body"])
                if size > limit:
                    return await JSONResponse({"detail": "Request body too large"}, status_code=413)(scope, receive, send)
                chunks.append(message)
                if not message.get("more_body"):
                    break
            buffered = iter(chunks)

            async def replay():
                message = next(buffered, None)
                return message if message is not None else await receive()

            return await self.app(scope, replay, send)

    class _Gzip(GZipMiddleware):
        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and scope["path"].endswith(_COMPRESSED):
                return await self.app(scope, receive, send)
            return await super().__call__(scope, receive, send)

    @app_.middleware("http")
    async def _cache_headers(request, call_next):
        p = request.url.path
        if request.client and request.client.host not in {"127.0.0.1", "::1", "testclient"}:
            return JSONResponse({"detail": "The workshop server is for local use"}, status_code=403)
        if p == "/api" or p.startswith("/api/"):
            origin = request.headers.get("origin")
            same_origin = f"{request.url.scheme}://{request.url.netloc}"
            if (origin is not None and origin != same_origin) or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "Cross-origin API requests are disabled"}, status_code=403)
        res = await call_next(request)
        res.headers["X-Content-Type-Options"] = "nosniff"
        res.headers["X-Frame-Options"] = "SAMEORIGIN"
        res.headers["Referrer-Policy"] = "same-origin"
        if p.startswith("/api/"):
            res.headers["Cache-Control"] = "no-store"
        elif p.startswith("/assets/fonts/"):
            res.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            res.headers["Cache-Control"] = "no-cache"
            if p in {"/", "/index.html", "/app", "/app.html", "/demo.html", "/phone.html"}:
                res.headers["Content-Security-Policy"] = (
                    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "img-src 'self' blob: data:; media-src 'self' blob:; "
                    "connect-src 'self' http://127.0.0.1:8100 http://localhost:8100; "
                    "frame-src 'self' http://127.0.0.1:8100 http://localhost:8100; "
                    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
                )
        return res

    app_.add_middleware(_RequestLimit)
    app_.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app_.add_middleware(_Gzip, minimum_size=800, compresslevel=6)


_install_transport(app)

def bad(msg: str, code: int = 422):
    raise HTTPException(code, msg)


def dec(x, name: str) -> Decimal:
    try:
        value = to_decimal(x)
        if len(value.as_tuple().digits) > 30 or not -30 <= value.as_tuple().exponent <= 30:
            bad(f"{name} has too many digits or is outside the supported range")
        return value
    except ValueError:
        bad(f"{name} must be a number")


def mass(value, unit: str, name: str, *, positive: bool = False) -> int:
    try:
        number = dec(value, name)
        ug = to_ug(number, unit)
    except ValueError as exc:
        bad(str(exc))
    if number < 0 or (positive and ug == 0):
        bad(f"{name} must be {'positive' if positive else 'nonnegative'} at microgram resolution")
    return ug


def loss_bounds(lo: str, hi: str) -> None:
    if not (0 <= dec(lo, "wastage minimum") <= dec(hi, "wastage maximum") <= 100):
        bad("Wastage bounds must be ordered and between 0 and 100 percent")


def checked_outcome(check_id: str, outcome: str, event_ids: set[str]) -> None:
    kind, sep, event_id = check_id.partition(":")
    if kind not in DEFAULT_COSTS:
        bad("Unknown check")
    global_check = kind in {"count_pieces", "weigh_scrap_bag", "weigh_bench"}
    if (global_check and sep) or (not global_check and event_id not in event_ids):
        bad("Check must refer to the appropriate record in this job")
    if outcome not in possible_outcomes(parse_check(check_id)):
        bad("Unknown outcome for this check")


class CheckIn(BaseModel):
    check_id: str = Field(max_length=128)
    outcome: str = Field(max_length=128)
    role: Literal["", "jeweller", "karigar"] = ""


# ------------------------------------------------------------------ meta
@app.get("/api/health")
def health():
    return {"ok": True, "version": __version__}


@app.get("/api/meta")
def meta():
    return {"hypotheses": HYPOTHESES, "hyp_text": HYP_TEXT, "check_text": CHECK_TEXT, "type_label": TYPE_LABEL,
            "event_types": sorted(EVENT_TYPES), "units": list(UG_PER_UNIT), "langs": LANGS,
            "check_costs": DEFAULT_COSTS, "friction_minutes": FRICTION_MINUTES,
            "assay_methods": ASSAY_METHODS, "version": __version__}


class ConvertIn(BaseModel):
    value: str
    unit: str = "g"
    fineness: Optional[str] = None


@app.post("/api/convert")
def convert(body: ConvertIn):
    try:
        ug = to_ug(dec(body.value, "weight"), body.unit)
    except ValueError as e:
        bad(str(e))
    out = {"ug": ug, "units": {u: str(from_ug(ug, u).quantize(Decimal("0.0001"))) for u in
                               ("g", "mg", "tola", "masha", "ratti")}}
    if body.fineness not in (None, ""):
        phi = dec(body.fineness, "fineness")
        if not (0 <= phi <= 1):
            bad("Fineness must be between 0 and 1, e.g. 0.925")
        out["fine_g"] = fmt_g(Decimal(ug) * phi, 4)
    return out


# ------------------------------------------------------------- quick check
class QuickEvent(BaseModel):
    event_type: str
    value: str
    unit: str = "g"
    fineness: str
    u_mass_g: str
    u_fineness: str
    pieces: int = Field(default=0, ge=0, le=2**31-1)


class QuickIn(BaseModel):
    events: list[QuickEvent] = Field(max_length=250)
    metal: str = "silver"
    wastage_min_pct: str = "0"
    wastage_max_pct: str = "0"
    pieces_expected: int = Field(default=0, ge=0, le=2**31-1)
    lang: str = "en"
    check_log: list[CheckIn] = Field(default_factory=list, max_length=250)


@app.post("/api/quick")
def quick(body: QuickIn):
    """Analyse an ad-hoc ledger without saving anything (landing-page live demo)."""
    loss_bounds(body.wastage_min_pct, body.wastage_max_pct)
    evs = []
    for i, q in enumerate(body.events):
        if q.event_type in {"ASSAY", "REWEIGH", "CORRECTION"}:
            bad("Quick analysis accepts source events only")
        try:
            evs.append(Event(f"q{i + 1}", "quick", q.event_type, mass(q.value, q.unit, "weight", positive=True), dec(q.fineness, "fineness"),
                             mass(q.u_mass_g, "g", "weight bound"), dec(q.u_fineness, "u_fineness"), value_original=q.value,
                             unit_original=q.unit, pieces=q.pieces))
        except ValueError as e:
            bad(f"Row {i + 1}: {e}")
    job = {"metal": body.metal, "wastage_min_pct": body.wastage_min_pct, "wastage_max_pct": body.wastage_max_pct,
           "pieces_expected": body.pieces_expected}
    event_ids = {e.event_id for e in evs}
    for entry in body.check_log:
        checked_outcome(entry.check_id, entry.outcome, event_ids)
    return analyse(evs, job, [entry.model_dump() for entry in body.check_log],
                   body.lang if body.lang in LANGS else "en")


# ---------------------------------------------------------------- parties
class PartyIn(BaseModel):
    name: str = Field(max_length=80)
    role: Literal["jeweller", "karigar"]
    code: str = Field(default="", max_length=80)


@app.get("/api/parties")
def parties():
    return store.parties()


@app.post("/api/parties")
def add_party(body: PartyIn):
    if not body.name.strip():
        bad("Name is required")
    try:
        return store.add_party(body.name.strip(), body.role, body.code)
    except ValueError as e:
        bad(str(e))


# ------------------------------------------------------------------- jobs
class JobIn(BaseModel):
    title: str = Field(max_length=120)
    karigar_id: str
    jeweller_id: str = ""
    metal: str = "silver"
    fineness_default: str = "0.925"
    wastage_min_pct: str = "0"
    wastage_max_pct: str = "0"
    pieces_expected: int = Field(default=0, ge=0, le=2**31-1)


def _job_summary(j: dict) -> dict:
    evs = store.events(j["job_id"])
    try:
        bal = compute_balance(effective_ledger(evs), j["wastage_min_pct"], j["wastage_max_pct"])
        verdict, excess = bal.verdict, fmt_g(bal.excess, 3)
    except Exception:
        verdict, excess = "error", "0"
    k = store.party(j["karigar_id"]) or {}
    sets = store.settlements(j["job_id"])
    cur = sets[0] if sets and not sets[0]["stale"] else None
    # last activity: newest slip, approval or settlement action (read-only, for sorting and display)
    stamps = [j["created_at"]]
    for r in store.event_rows(j["job_id"]):
        stamps += [r["created_at"], r.get("approved_jeweller") or "", r.get("approved_karigar") or ""]
    for st_ in sets:
        stamps += [st_["created_at"], st_.get("jeweller_at") or "", st_.get("karigar_at") or ""]
    return {**j, "karigar_name": k.get("name", ""), "n_events": len(evs), "verdict": verdict,
            "excess_g": excess, "settlement": cur["status"] if cur else None,
            "settlement_approvals": {"jeweller_at": cur.get("jeweller_at"), "karigar_at": cur.get("karigar_at")} if cur else None,
            "updated_at": max(x for x in stamps if x)}


@app.get("/api/jobs")
def jobs(karigar_id: Optional[str] = None):
    return [_job_summary(j) for j in store.jobs(karigar_id)]


@app.post("/api/jobs")
def add_job(body: JobIn):
    karigar = store.party(body.karigar_id)
    if not karigar or karigar["role"] != "karigar" or karigar["simulated"]:
        bad("Choose a recorded karigar")
    if body.jeweller_id:
        jeweller = store.party(body.jeweller_id)
        if not jeweller or jeweller["role"] != "jeweller" or jeweller["simulated"]:
            bad("Choose a recorded jeweller")
    loss_bounds(body.wastage_min_pct, body.wastage_max_pct)
    if not (0 < dec(body.fineness_default, "fineness") <= 1):
        bad("Fineness must be between 0 and 1, e.g. 0.925")
    return store.add_job(body.title.strip() or "Untitled job", body.karigar_id, body.jeweller_id, body.metal,
                         body.fineness_default, body.wastage_min_pct, body.wastage_max_pct, body.pieces_expected)


def _job_or_404(jid: str, viewer: Optional[str] = None) -> dict:
    j = store.job(jid)
    if not j:
        bad("Job not found", 404)
    if viewer and viewer != j["karigar_id"] and viewer != j.get("jeweller_id"):
        # a karigar sees only his own account, never another worker's
        bad("This account belongs to another karigar", 403)
    return j


@app.get("/api/jobs/{jid}")
def job(jid: str, lang: str = "en", viewer: Optional[str] = None, threshold: float = 0.9):
    j = _job_or_404(jid, viewer)
    loss_bounds(j["wastage_min_pct"], j["wastage_max_pct"])
    if not 0 < threshold <= 1:
        bad("Threshold must be between 0 and 1")
    evs = store.events(jid)
    rows = {r["event_id"]: r for r in store.event_rows(jid)}
    rep = analyse(evs, j, store.check_log(jid), lang if lang in LANGS else "en", threshold=threshold)
    for e in rep["events"]:
        r = rows.get(e["event_id"], {})
        e["approval_status"] = r.get("approval_status", "pending")
        e["created_by"] = r.get("created_by", "")
        e["created_at"] = r.get("created_at", "")
        e["approved_jeweller_at"] = r.get("approved_jeweller")
        e["approved_karigar_at"] = r.get("approved_karigar")
    return {"job": _job_summary(j), "karigar": store.party(j["karigar_id"]),
            "jeweller": store.party(j["jeweller_id"]) if j.get("jeweller_id") else None,
            "report": rep, "settlements": store.settlements(jid), "ledger_version": store.ledger_version(jid)}


# ----------------------------------------------------------------- events
class EventIn(BaseModel):
    event_type: str
    value: str = "0"
    unit: str = "g"
    fineness: Optional[str] = None
    u_mass_g: Optional[str] = None
    instrument_id: str = ""
    u_fineness: Optional[str] = None
    assay_method: str = "declared"
    pieces: int = Field(default=0, ge=0, le=2**31-1)
    note: str = ""
    parent_event_id: str = ""
    document_id: str = ""
    timestamp: str = ""
    void: bool = False
    role: Literal["", "jeweller", "karigar"] = ""
    request_id: str = Field(default="", pattern=r"^(?:[0-9a-f]{32})?$")


def build_event(jid: str, j: dict, b: EventIn) -> Event:
    et = b.event_type.upper()
    if et not in EVENT_TYPES:
        bad(f"Unknown event type {b.event_type}")
    if et in ("REWEIGH", "ASSAY", "CORRECTION") and not b.parent_event_id:
        bad(f"{et} must point at the event it corrects")
    if (b.parent_event_id and et not in {"REWEIGH", "ASSAY", "CORRECTION"}) or (b.void and et != "CORRECTION"):
        bad("Only corrections, reweighings and assays can reference the original record")
    if b.parent_event_id and b.parent_event_id not in {e.event_id for e in store.events(jid)}:
        bad("The event being corrected is not in this job")
    if b.document_id:
        document = store.document(b.document_id)
        if not document or document["job_id"] != jid:
            bad("The slip photo does not belong to this job")
    inst = store.instrument(b.instrument_id) if b.instrument_id else None
    if b.instrument_id and (not inst or (inst["simulated"] and not j["simulated"])):
        bad("Choose an instrument from this workshop")
    if b.value in ("", None):
        bad("A weight is required (enter 0 only for a void correction or an assay)")
    v = dec(b.value, "weight")
    if v < 0:
        bad("A weight cannot be negative. If a slip was wrong, add a correction.")
    if v == 0 and et not in ("ASSAY", "CORRECTION"):
        bad("A weight of zero is not a weighing. Check the slip.")
    if not b.unit:
        bad("The unit is missing from the slip entry: choose g, tola, masha or ratti")
    ug = mass(v, b.unit, "weight", positive=et not in ("ASSAY", "CORRECTION"))
    if b.fineness in (None, "") and et not in ("REWEIGH", "CORRECTION"):
        if et == "STONE_SET" and j["simulated"]:
            phi = dec(j["fineness_default"], "fineness")
        elif et == "ALLOY_ADD":
            bad("Give the fineness of the alloy's precious content (0 for pure copper)")
        else:
            bad("Fineness is blank. Enter it as written on the slip, e.g. 0.925")
    else:
        phi = dec(b.fineness or "0", "fineness")
    if phi > 1 or phi < 0:
        bad("Fineness must be between 0 and 1. Write 92.5% as 0.925")
    changes_mass = bool(ug) and et != "ASSAY" and not b.void
    changes_fineness = et != "REWEIGH" and (et != "CORRECTION" or b.fineness not in (None, ""))
    if et == "CORRECTION" and not (b.void or changes_mass or changes_fineness or b.pieces):
        bad("Enter the correction or choose to void the record")
    if b.u_mass_g not in (None, ""):
        u_ug = mass(b.u_mass_g, "g", "weight bound")
    elif inst:
        u_ug = inst["u_mass_ug"]
    elif changes_mass:
        bad("Select a scale or enter the weight uncertainty bound")
    else:
        u_ug = 0
    method = (b.assay_method or "declared").lower()
    if b.u_fineness not in (None, ""):
        u_phi = dec(b.u_fineness, "fineness bound")
    elif changes_fineness:
        bad("Enter the fineness uncertainty bound")
    else:
        u_phi = Decimal(0)
    fields = ",".join(k for k, present in (
        ("fineness", changes_fineness), ("u_mass", b.u_mass_g not in (None, "") or bool(inst)),
        ("u_fineness", b.u_fineness not in (None, "")),
    ) if present) if et == "CORRECTION" else ""
    try:
        return Event(new_id("ev"), jid, et, ug, phi, u_ug, u_phi, party_id=j["karigar_id"],
                     value_original=str(b.value).strip(), unit_original=b.unit, assay_method=method,
                     instrument_id=b.instrument_id, document_id=b.document_id, parent_event_id=b.parent_event_id,
                     timestamp=b.timestamp or now(), pieces=max(int(b.pieces or 0), 0), note=b.note[:500],
                     void=b.void, simulated=bool(j.get("simulated")), correction_fields=fields)
    except ValueError as e:
        bad(str(e))


@app.post("/api/jobs/{jid}/events")
def add_event(jid: str, body: EventIn):
    with store.transaction():
        j = _job_or_404(jid)
        if body.request_id:
            payload_hash = hashlib.sha256(body.model_dump_json(exclude={"request_id"}).encode()).hexdigest()
            previous = store.event_request(jid, body.request_id)
            if previous:
                if previous["payload_hash"] != payload_hash:
                    bad("This record request has already been used with different data", 409)
                return next(row for row in store.event_rows(jid) if row["event_id"] == previous["event_id"])
        e = build_event(jid, j, body)
        try:
            effective_ledger(store.events(jid) + [e])
        except ValueError as err:
            bad(str(err))
        store.add_event(e, body.role)
        if body.role in ("jeweller", "karigar"):
            store.approve_event(e.event_id, body.role)  # the author approves his own entry
        if body.request_id:
            store.remember_event_request(jid, body.request_id, e.event_id, payload_hash)
        return store.event_rows(jid)[-1]


class RoleIn(BaseModel):
    role: Literal["jeweller", "karigar"]


@app.post("/api/events/{eid}/approve")
def approve_event(eid: str, body: RoleIn):
    try:
        store.approve_event(eid, body.role)
    except LookupError as e:
        bad(str(e), 404)
    return {"ok": True}


# --------------------------------------------------------- investigation
@app.post("/api/jobs/{jid}/checks")
def log_check(jid: str, body: CheckIn):
    with store.transaction():
        _job_or_404(jid)
        checked_outcome(body.check_id, body.outcome, {e.id for e in effective_ledger(store.events(jid)) if not e.voided})
        store.log_check(jid, body.check_id, body.outcome, body.role)
        return {"ok": True}


@app.delete("/api/jobs/{jid}/checks")
def reset_checks(jid: str):
    with store.transaction():
        _job_or_404(jid)
        store.reset_checks(jid)
        return {"ok": True}


class EvidenceIn(BaseModel):
    mass_g: Optional[str] = None
    fineness: Optional[str] = None
    u_mass_g: Optional[str] = None
    u_fineness: Optional[str] = None
    pieces: int = Field(default=0, ge=0, le=2**31-1)


class ApplyIn(EvidenceIn):
    key: str
    edits: list[EvidenceIn] = Field(default_factory=list, max_length=3)
    role: Literal["", "jeweller", "karigar"] = ""


@app.post("/api/jobs/{jid}/apply")
def apply_explanation(jid: str, body: ApplyIn):
    """Append evidence-backed records together or leave the ledger untouched."""
    with store.transaction():
        j = _job_or_404(jid)
        events = store.events(jid)
        log = store.check_log(jid)
        report = analyse(events, j, log)
        inv = report["investigation"]
        if not log or inv.get("best") != body.key or inv["status"] != "resolved" or inv.get("next_check"):
            bad("Complete the evidence checks for this explanation first", 409)
        eff = effective_ledger(events)
        bal = compute_balance(eff, j["wastage_min_pct"], j["wastage_max_pct"])
        result = explain(eff, bal, Config(), j["pieces_expected"])
        explanation = next((x for x in result.explanations if x.key == body.key and x.edits), None)
        if explanation is None:
            bad("That explanation no longer fits the current ledger", 409)
        evidence = body.edits or [body]
        if len(evidence) != len(explanation.edits):
            bad("Submit evidence for every edit")
        by_id = {ee.id: ee.event for ee in eff}
        pending = []
        for ed, measurement in zip(explanation.edits, evidence):
            ev = by_id.get(ed.event_id)
            info = ed.info
            note = f"Applied after investigation: {ed.key}"
            common = {"note": note, "role": body.role}
            if ed.hyp in {"H1", "H2", "H3", "H5", "H8"} and not measurement.mass_g:
                bad("Enter a measured weight for this correction")
            if ed.hyp in {"H1", "H2", "H3", "H8"}:
                et = {"H1": "RETURN_FINISHED", "H2": "RETURN_SCRAP", "H3": "WIP_HOLD", "H8": "STONE_SET"}[ed.hyp]
                if ed.hyp == "H1" and not measurement.pieces:
                    bad("Enter the number of finished pieces counted")
                if ed.hyp == "H8" and not measurement.fineness:
                    bad("Enter the fineness used to estimate the stone deduction")
                b = EventIn(event_type=et, value=measurement.mass_g, fineness=measurement.fineness,
                            u_mass_g=measurement.u_mass_g, u_fineness=measurement.u_fineness,
                            pieces=measurement.pieces, **common)
            elif ed.hyp == "H4":
                if measurement.fineness in (None, ""):
                    bad("Enter the measured fineness")
                b = EventIn(event_type="ASSAY", fineness=measurement.fineness, u_fineness=measurement.u_fineness,
                            parent_event_id=ev.event_id, **common)
            elif ed.hyp == "H5":
                b = EventIn(event_type="REWEIGH", value=measurement.mass_g, parent_event_id=ev.event_id,
                            u_mass_g=measurement.u_mass_g, **common)
            elif ed.hyp == "H6":
                if "new_fineness" in info:
                    b = EventIn(event_type="CORRECTION", fineness=info["new_fineness"],
                                u_fineness=str(ev.u_fineness), parent_event_id=ev.event_id, **common)
                else:
                    b = EventIn(event_type="CORRECTION", value=info["new_value"], unit=info["new_unit"],
                                u_mass_g=str(from_ug(ev.u_mass_ug)), parent_event_id=ev.event_id, **common)
            else:  # H7
                b = EventIn(event_type="CORRECTION", void=True, parent_event_id=ev.event_id, **common)
            pending.append(build_event(jid, j, b))
        updated = compute_balance(effective_ledger(events + pending), j["wastage_min_pct"], j["wastage_max_pct"])
        if updated.verdict != "balanced":
            bad("The measured evidence does not close this balance. Record it in the ledger using the measured values.", 409)
        for event in pending:
            store.add_event(event, body.role)
            if body.role:
                store.approve_event(event.event_id, body.role)
        ids = {event.event_id for event in pending}
        return {"created": [row for row in store.event_rows(jid) if row["event_id"] in ids]}


# ------------------------------------------------------------ settlements
@app.post("/api/jobs/{jid}/settlements")
def draft_settlement(jid: str):
    with store.transaction():
        j = _job_or_404(jid)
        evs = store.events(jid)
        if not evs:
            bad("Nothing to settle yet")
        bal = compute_balance(effective_ledger(evs), j["wastage_min_pct"], j["wastage_max_pct"])
        if bal.fine_in <= 0:
            bad("A settlement requires issued fine metal", 409)
        if bal.verdict != "balanced":
            bad("The balance does not close yet. Resolve the unaccounted fine metal first, "
                "or both parties can record an agreed correction.", 409)
        summary = {"fine_in_g": fmt_g(bal.fine_in, 4), "fine_out_g": fmt_g(bal.fine_out, 4),
                   "fine_deduct_g": fmt_g(bal.fine_deduct, 4), "wastage_used_g": fmt_g(bal.raw, 4),
                   "wastage_band_g": [fmt_g(bal.loss_band.lo, 4), fmt_g(bal.loss_band.hi, 4)],
                   "residual_g": [fmt_g(bal.residual.lo, 4), fmt_g(bal.residual.hi, 4)],
                   "wastage_used_pct": str((bal.raw / bal.fine_in * 100).quantize(Decimal("0.001"))) if bal.fine_in else "0",
                   "metal": j["metal"], "events": len(evs)}
        return store.add_settlement(jid, summary)


@app.post("/api/settlements/{sid}/approve")
def approve_settlement(sid: str, body: RoleIn):
    with store.transaction():
        s = store.settlement(sid)
        if not s:
            bad("Settlement not found", 404)
        if s["stale"]:
            bad("The ledger changed after this draft. Draft a new settlement.", 409)
        if body.role not in ("jeweller", "karigar"):
            bad("role must be jeweller or karigar")
        store.approve_settlement(sid, body.role)
        return store.settlement(sid)


# -------------------------------------------------------------- documents
@app.post("/api/documents")
async def upload(file: UploadFile = File(...), job_id: str = Form("")):
    data = await file.read(MAX_SLIP_BYTES + 1)
    if len(data) > MAX_SLIP_BYTES:
        bad("Slip photo must be under 8 MB", 413)
    mime = next((kind for kind, sig in (
        ("image/png", b"\x89PNG\r\n\x1a\n"),
        ("image/jpeg", b"\xff\xd8\xff"),
    ) if data.startswith(sig)), None)
    if not mime and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
    if not mime:
        bad("Upload a PNG, JPEG or WebP photo")
    _job_or_404(job_id)
    did = new_id("doc")
    path = SLIPS / did
    try:
        path.write_bytes(data)
        store.add_document(job_id, Path(file.filename or "slip").name[:255], mime, did)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return {"document_id": did}


@app.get("/api/documents/{did}")
def document(did: str):
    d = store.document(did)
    if not d or not (SLIPS / did).exists():
        bad("No photo stored for this slip", 404)
    mime = d["mime"]
    if mime not in {"image/png", "image/jpeg", "image/webp"}:
        return Response((SLIPS / did).read_bytes(), media_type="application/octet-stream",
                        headers={"Content-Disposition": 'attachment; filename="slip"'})
    return Response((SLIPS / did).read_bytes(), media_type=mime)


# ------------------------------------------------------------ instruments
class InstrumentIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    readability_g: str
    u_mass_g: str


@app.get("/api/instruments")
def instruments():
    return store.instruments()


@app.post("/api/instruments")
def add_instrument(body: InstrumentIn):
    readability = mass(body.readability_g, "g", "readability", positive=True)
    width = mass(body.u_mass_g, "g", "weight bound", positive=True)
    if width < readability:
        bad("The bound must be at least the scale readability")
    return store.add_instrument(body.name.strip(), readability, width, "entered by hand")


class CalibrationIn(BaseModel):
    check_weight_g: str
    readings_g: list[str] = Field(min_length=5, max_length=1000)


@app.post("/api/instruments/{iid}/calibrate")
def calibrate(iid: str, body: CalibrationIn):
    """Use repeat readings of a certified check weight to estimate a tolerance bound."""
    inst = store.instrument(iid)
    if not inst:
        bad("Instrument not found", 404)
    ref = mass(body.check_weight_g, "g", "check weight", positive=True)
    rd = [mass(r, "g", "reading") for r in body.readings_g]
    result = {**bound(ref, rd, inst["readability_ug"]),
              "method": f"Maximum absolute deviation or readability, from {len(rd)} readings"}
    store.add_calibration(iid, ref, rd, result)
    return {**result, "instrument": store.instrument(iid)}


# ----------------------------------------------------------------- export
@app.get("/api/parties/{pid}/export")
def export(pid: str, format: str = "json"):
    p = store.party(pid)
    if not p:
        bad("Party not found", 404)
    js = store.jobs(pid) if p["role"] == "karigar" else [j for j in store.jobs() if j.get("jeweller_id") == pid]
    acct = {"party": p, "exported_at": now(), "tarazu_version": __version__, "jobs": []}
    rows = []
    for j in js:
        evs = store.events(j["job_id"])
        bal = compute_balance(effective_ledger(evs), j["wastage_min_pct"], j["wastage_max_pct"])
        acct["jobs"].append({"job": j, "balance": {"verdict": bal.verdict, "fine_in_g": fmt_g(bal.fine_in, 4),
                                                   "fine_out_g": fmt_g(bal.fine_out, 4),
                                                   "residual_g": [fmt_g(bal.residual.lo, 4), fmt_g(bal.residual.hi, 4)]},
                             "events": store.event_rows(j["job_id"]), "settlements": store.settlements(j["job_id"])})
        for r in store.event_rows(j["job_id"]):
            rows.append({"job": j["title"], **{k: r[k] for k in ("event_id", "event_type", "value_original",
                                                                 "unit_original", "mass_ug", "fineness",
                                                                 "u_mass_ug", "u_fineness", "parent_event_id",
                                                                 "timestamp", "approval_status", "note")}})
    fname = f"tarazu-account-{p['party_id']}"
    if format == "csv":
        buf = io.StringIO()
        if rows:
            w = csv.DictWriter(buf, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows({
                key: "'" + value if isinstance(value, str) and
                (value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@", "?", "?", "?", "?")))
                else value for key, value in row.items()
            } for row in rows)
        return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="{fname}.csv"'})
    return JSONResponse(acct, headers={"Content-Disposition": f'attachment; filename="{fname}.json"'})


# ---------------------------------------------------------------- harness
class HarnessIn(BaseModel):
    seed: int = 2026
    n_clean: int = 60
    n_per_fault: int = 10
    n_sweep: int = 8
    n_pairs: int = Field(default=10, ge=0, le=40)


@app.post("/api/harness/run")
def harness(body: HarnessIn):
    if not (10 <= body.n_clean <= 200 and 2 <= body.n_per_fault <= 40 and 2 <= body.n_sweep <= 30):
        bad("Keep run counts modest: clean 10-200, per fault 2-40, sweep 2-30")
    from .harness import run_suite  # imported on demand: it is the heaviest module and rarely used
    global _last_harness
    if not _harness_lock.acquire(blocking=False):
        bad("An evaluation is already running", 409)
    try:
        _last_harness = run_suite(body.seed, body.n_clean, 40, body.n_per_fault, body.n_sweep, body.n_pairs)
        return _last_harness
    finally:
        _harness_lock.release()


@app.get("/api/harness/last")
def harness_last():
    return _last_harness or {}


# ------------------------------------------------------------------ demo
@app.post("/api/demo/seed")
def demo_seed():
    from .demo import seed_demo
    with store.transaction():
        return seed_demo(store)


# ----------------------------------------------------------- front end
if FRONT.exists():
    @app.get("/app")
    def app_page():
        return FileResponse(FRONT / "app.html")

    app.mount("/", StaticFiles(directory=FRONT, html=True), name="front")
