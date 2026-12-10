"""Proliferate — constraint mode.

Duplicates a component that is held by assembly constraint sets. Every sub-constraint
that touches the source is marked Constant (recreated as-is for each copy) or Varies
(the user picks new other-side geometry for each copy). Each copy is a new occurrence
of the same component, so the copy's own geometry maps exactly through
nativeObject.createForAssemblyContext; only the varying references come from picks.
"""

from __future__ import annotations

import json
import pathlib
import os
import traceback
from typing import Optional

import adsk.core
import adsk.fusion

PALETTE_ID    = "Proliferate_Constraints_Palette"
PALETTE_TITLE = "Proliferate — constraints"

# ui.selectEntity prompts at the cursor with no command dialog; Esc raises, which stops picking.
_PICK_FILTER = ("Faces,Edges,Vertices,ConstructionPlanes,ConstructionLines,"
                "ConstructionPoints,SketchPoints,SketchCurves,Profiles")

_KIND_LABEL   = {"align": "Mate", "angle": "Angle", "tangent": "Tangent", "centered": "Centered"}
_FAMILY_WORDS = {"plane": "a flat face or plane", "axis": "a cylinder, edge or axis",
                 "point": "a point or vertex", "face": "a face"}

_retained: list = []
_palette = None
_ph = None
_state: dict = {}


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def _full_path(occ) -> str:
    try:
        return occ.fullPathName
    except Exception:
        return ""


def _in_occ(entity, occ) -> bool:
    """True when entity lies in occ or in any occurrence nested inside it."""
    target = _full_path(occ)
    try:
        ctx = entity.assemblyContext
    except Exception:
        return False
    while ctx is not None:
        if _full_path(ctx) == target:
            return True
        try:
            ctx = ctx.assemblyContext
        except Exception:
            return False
    return False


def _to_instance(entity, src_occ, new_occ):
    """The same geometry as `entity` (on src_occ) in the context of new_occ."""
    chain = []
    ctx = entity.assemblyContext
    target = _full_path(src_occ)
    while ctx is not None and _full_path(ctx) != target:
        chain.append(ctx.nativeObject)
        ctx = ctx.assemblyContext
    if ctx is None:
        return None
    cur = new_occ
    for native_child in reversed(chain):
        cur = native_child.createForAssemblyContext(cur)
    return entity.nativeObject.createForAssemblyContext(cur)


def _atoms(geom) -> tuple:
    """Centered geometry → ([entities], is_centered_plane_definition)."""
    if isinstance(geom, adsk.fusion.AssemblyConstraintCenteredPlaneDefinition):
        return [geom.planeOne, geom.planeTwo], True
    return [geom], False


def _family(entity) -> str:
    """Coarse geometry family used to check that a pick can stand in for the original."""
    try:
        if isinstance(entity, adsk.fusion.BRepFace):
            cls = type(entity.geometry).__name__
            if cls == "Plane":
                return "plane"
            if cls in ("Cylinder", "Cone", "EllipticalCylinder", "EllipticalCone", "Torus"):
                return "axis"
            return "face"
        if isinstance(entity, adsk.fusion.ConstructionPlane):
            return "plane"
        if isinstance(entity, (adsk.fusion.BRepEdge, adsk.fusion.ConstructionAxis,
                               adsk.fusion.SketchLine, adsk.fusion.SketchArc,
                               adsk.fusion.SketchCircle, adsk.fusion.SketchEllipse)):
            return "axis"
        if isinstance(entity, (adsk.fusion.BRepVertex, adsk.fusion.SketchPoint,
                               adsk.fusion.ConstructionPoint)):
            return "point"
        if isinstance(entity, adsk.fusion.Profile):
            return "plane"
    except Exception:
        pass
    return "other"


def _short(entity) -> str:
    try:
        if isinstance(entity, adsk.fusion.BRepFace):
            cls = type(entity.geometry).__name__
            return {"Plane": "face", "Cylinder": "cylinder", "Cone": "cone",
                    "Torus": "torus", "Sphere": "sphere"}.get(cls, "face")
        if isinstance(entity, adsk.fusion.BRepEdge):
            return "circular edge" if type(entity.geometry).__name__ in ("Circle3D", "Arc3D") else "edge"
        if isinstance(entity, adsk.fusion.ConstructionPlane):
            return "plane"
        if isinstance(entity, adsk.fusion.ConstructionAxis):
            return "axis"
        if isinstance(entity, (adsk.fusion.BRepVertex, adsk.fusion.ConstructionPoint)):
            return "point"
        if isinstance(entity, adsk.fusion.SketchPoint):
            return "sketch point"
        if isinstance(entity, adsk.fusion.SketchCurve):
            return "sketch curve"
    except Exception:
        pass
    return "entity"


def _owner_name(entity) -> str:
    try:
        ctx = entity.assemblyContext
        if ctx is not None:
            return ctx.name
    except Exception:
        pass
    return "root"


def _ref_point(entity) -> Optional[adsk.core.Point3D]:
    """World point used to estimate where a copy should start before solving."""
    try:
        if isinstance(entity, adsk.fusion.BRepEdge):
            g = entity.geometry
            if hasattr(g, "center"):
                return g.center
        if isinstance(entity, (adsk.fusion.BRepVertex,)):
            return entity.geometry
        if isinstance(entity, adsk.fusion.SketchPoint):
            return entity.worldGeometry
        if isinstance(entity, (adsk.fusion.ConstructionPlane, adsk.fusion.ConstructionAxis,
                               adsk.fusion.ConstructionPoint)):
            g = entity.geometry
            return g.origin if hasattr(g, "origin") else g
        bb = entity.boundingBox
        return adsk.core.Point3D.create((bb.minPoint.x + bb.maxPoint.x) / 2,
                                        (bb.minPoint.y + bb.maxPoint.y) / 2,
                                        (bb.minPoint.z + bb.maxPoint.z) / 2)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Reading the source's constraints
# ---------------------------------------------------------------------------

def _parse(defn, src_occ) -> Optional[dict]:
    """Split a definition into the source's side and the other side, or None if it doesn't touch the source."""
    try:
        if isinstance(defn, adsk.fusion.CenteredAssemblyConstraintDefinition):
            a1, cpd1 = _atoms(defn.componentOneGeometry)
            a2, cpd2 = _atoms(defn.componentTwoGeometry)
            in1 = any(_in_occ(a, src_occ) for a in a1)
            in2 = any(_in_occ(a, src_occ) for a in a2)
            if in1 == in2:
                return None
            ours_first = in1
            return {"kind": "centered", "ours_first": ours_first,
                    "our": a1 if ours_first else a2, "other": a2 if ours_first else a1,
                    "our_cpd": cpd1 if ours_first else cpd2,
                    "other_cpd": cpd2 if ours_first else cpd1}
        if isinstance(defn, adsk.fusion.AlignAssemblyConstraintDefinition):
            kind = "align"
        elif isinstance(defn, adsk.fusion.AngleAssemblyConstraintDefinition):
            kind = "angle"
        elif isinstance(defn, adsk.fusion.TangentAssemblyConstraintDefinition):
            kind = "tangent"
        else:
            return None
        e1, e2 = defn.entityOne, defn.entityTwo
        in1, in2 = _in_occ(e1, src_occ), _in_occ(e2, src_occ)
        if in1 == in2:
            return None
        return {"kind": kind, "ours_first": in1,
                "our": [e1] if in1 else [e2], "other": [e2] if in1 else [e1],
                "our_cpd": False, "other_cpd": False}
    except Exception:
        return None


def find_constraint_sets(root, src_occ) -> list:
    """Constraint sets in root with at least one sub-constraint touching src_occ."""
    found = []
    try:
        for acs in root.assemblyConstraintSets:
            try:
                if any(_parse(ac.definition, src_occ) for ac in acs.assemblyConstraints):
                    found.append(acs)
            except Exception:
                pass
    except Exception:
        pass
    return found


def _collect(root, src_occ) -> list:
    subs = []
    sets = find_constraint_sets(root, src_occ)
    try:
        sets.sort(key=lambda s: s.timelineObject.index)
    except Exception:
        pass
    for acs in sets:
        for ac in acs.assemblyConstraints:
            p = _parse(ac.definition, src_occ)
            if p is None:
                continue
            if p["kind"] == "centered":
                type_name = "Centered {}–{}".format("2F" if p["our_cpd"] else _short(p["our"][0]),
                                                    "2F" if p["other_cpd"] else _short(p["other"][0]))
            else:
                type_name = _KIND_LABEL[p["kind"]]
            n_other = len(p["other"])
            slots = [(_short(e) + (f" {i + 1}" if n_other > 1 else "")) for i, e in enumerate(p["other"])]
            subs.append({
                "id":       str(len(subs)),
                "ac":       ac,
                "set":      acs,
                "set_name": acs.name,
                "name":     ac.name,
                "kind":     p["kind"],
                "type":     type_name,
                "other":    _owner_name(p["other"][0]),
                "slots":    slots,
                "families": [_family(e) for e in p["other"]],
                "varies":   False,
            })
    return subs


# ---------------------------------------------------------------------------
# Building copies
# ---------------------------------------------------------------------------

def _set_flip(gr, value) -> None:
    try:
        gr.isFlipped = bool(value)
    except Exception:
        pass


def _add_sub(rcol, sub, src_occ, new_occ, other_override: Optional[list], flip_toggle: bool):
    defn = sub["ac"].definition
    p = _parse(defn, src_occ)
    if p is None:
        raise RuntimeError("constraint no longer references the source")
    our = [_to_instance(e, src_occ, new_occ) for e in p["our"]]
    if any(e is None for e in our):
        raise RuntimeError("could not map the source geometry onto the copy")
    other = other_override if other_override is not None else p["other"]

    def ordered(a, b):
        return (a, b) if p["ours_first"] else (b, a)

    try:
        orig_flip = bool(defn.isFlipped)
    except Exception:
        orig_flip = False
    flip = orig_flip != bool(flip_toggle)

    kind = p["kind"]
    if kind == "align":
        e1, e2 = ordered(our[0], other[0])
        gr = rcol.addAlign(e1, e2, adsk.core.ValueInput.createByReal(defn.offset.value))
        if gr is not None:
            _set_flip(gr, flip)
    elif kind == "angle":
        e1, e2 = ordered(our[0], other[0])
        gr = rcol.addAngle(e1, e2, adsk.core.ValueInput.createByReal(defn.angle.value))
        if gr is not None:
            ref = None
            try:
                ref = defn.angleReferenceEntity
                if ref is not None and _in_occ(ref, src_occ):
                    ref = _to_instance(ref, src_occ, new_occ)
                if ref is not None:
                    gr.angleReferenceEntity = ref     # resets isFlipped, so set it first
            except Exception:
                pass
            _set_flip(gr, flip)
    elif kind == "tangent":
        e1, e2 = ordered(our[0], other[0])
        gr = rcol.addTangent(e1, e2)
        if gr is not None:
            _set_flip(gr, flip)
            try:
                gr.isAllFaces = defn.isAllFaces
            except Exception:
                pass
    else:
        CPD = adsk.fusion.AssemblyConstraintCenteredPlaneDefinition
        our_g = CPD.create(our[0], our[1]) if p["our_cpd"] else our[0]
        oth_g = CPD.create(other[0], other[1]) if p["other_cpd"] else other[0]
        g1, g2 = ordered(our_g, oth_g)
        gr = rcol.addCentered(g1, g2)
        if gr is not None:
            _set_flip(gr, flip)
    if gr is None:
        raise RuntimeError(f"Fusion refused to create the {_KIND_LABEL.get(kind, kind)} constraint")
    return gr


def _find_by_token(token: str) -> Optional[object]:
    try:
        des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
        found = des.findEntityByToken(token or "")
        return found[0] if found else None
    except Exception:
        return None


def _src_entity(pick) -> Optional[object]:
    """For a pick on a copy: the same geometry on the source component."""
    ent = pick.get("src_entity")
    try:
        if ent is not None and ent.isValid:
            return ent
    except Exception:
        pass
    ent = _find_by_token(pick.get("src_token", ""))
    if ent is not None:
        pick["src_entity"] = ent
    return ent


def _pick_entity(pick, built: Optional[dict] = None) -> Optional[object]:
    """A stored pick's entity, re-found by token if the original handle went stale.

    A pick on a copy (made on its preview) is stored as the same geometry on the
    source plus the copy's row id; it resolves on that row's built copy, taken
    from built (row id -> occurrence) or, by default, from the current preview.
    """
    if pick is None:
        return None
    if pick.get("on_row") is not None:
        occ = (built if built is not None else _preview_map()).get(pick["on_row"])
        src = _src_entity(pick)
        if occ is None or src is None:
            return None
        try:
            return _to_instance(src, _state["src_occ"], occ)
        except Exception:
            return None
    ent = pick.get("entity")
    try:
        if ent is not None and ent.isValid:
            return ent
    except Exception:
        pass
    try:
        des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
        found = des.findEntityByToken(pick.get("token", ""))
        if found:
            pick["entity"] = found[0]
            return found[0]
    except Exception:
        pass
    return None


def _row_complete(row) -> bool:
    for sub in _state.get("subs", []):
        if not sub["varies"]:
            continue
        picks = row["picks"].get(sub["id"], [])
        if len(picks) < len(sub["slots"]) or any(pk is None for pk in picks):
            return False
    return True


def _start_transform(src_occ, row, built: Optional[dict] = None):
    """Source transform shifted by how far the varying references moved, so the solver starts nearby."""
    m = src_occ.transform.copy()
    deltas = []
    for sub in _state["subs"]:
        if not sub["varies"]:
            continue
        p = _parse(sub["ac"].definition, src_occ)
        if p is None:
            continue
        for orig, pick in zip(p["other"], row["picks"].get(sub["id"], [])):
            new = _pick_entity(pick, built)
            a, b = _ref_point(orig), _ref_point(new) if new is not None else None
            if a is not None and b is not None:
                deltas.append((_family(orig) != "plane", b.x - a.x, b.y - a.y, b.z - a.z))
    precise = [d for d in deltas if d[0]] or deltas
    if precise:
        n = len(precise)
        t = m.translation
        m.translation = adsk.core.Vector3D.create(t.x + sum(d[1] for d in precise) / n,
                                                  t.y + sum(d[2] for d in precise) / n,
                                                  t.z + sum(d[3] for d in precise) / n)
    return m


def _build_instance(root, src_occ, row, number: int, built: Optional[dict] = None) -> tuple:
    """Create one copy and its constraint sets. Returns (occurrence, [sets], [errors]).

    built maps row ids to the copies already built, for picks made on a copy.
    """
    errors, made_sets = [], []
    new_occ = root.occurrences.addExistingComponent(src_occ.component,
                                                    _start_transform(src_occ, row, built))
    by_set: dict = {}
    order: list = []
    for sub in _state["subs"]:
        key = sub["set_name"]
        if key not in by_set:
            by_set[key] = []
            order.append(key)
        by_set[key].append(sub)
    for set_name in order:
        ci = root.assemblyConstraintSets.createInput()
        rcol = ci.assemblyConstraintDefinitions
        added = 0
        for sub in by_set[set_name]:
            try:
                override = None
                if sub["varies"]:
                    picks = row["picks"].get(sub["id"], [])
                    override = [_pick_entity(pk, built) for pk in picks]
                    if len(override) < len(sub["slots"]) or any(e is None for e in override):
                        if any(pk and pk.get("on_row") is not None for pk in picks):
                            raise RuntimeError("it references a copy that wasn't built")
                        raise RuntimeError("a picked reference is missing")
                _add_sub(rcol, sub, src_occ, new_occ, override, row["flips"].get(sub["id"], False))
                added += 1
            except Exception as exc:
                errors.append(f"Copy {number}, {sub['name']}: {exc}")
        if not added:
            continue
        try:
            acs = root.assemblyConstraintSets.add(ci)
            if acs is None:
                raise RuntimeError("Fusion returned no constraint set")
            try:
                acs.name = f"{set_name}_P{number}"
            except Exception:
                pass
            made_sets.append(acs)
        except Exception as exc:
            errors.append(f"Copy {number}, {set_name}: {exc}")
    return new_occ, made_sets, errors


def _row_sig(row) -> str:
    """What a row's copy is built from (its picks, flips and which constraints vary)."""
    return json.dumps({"v": [s["varies"] for s in _state.get("subs", [])],
                       "p": {k: [pk.get("token") if pk else None for pk in v]
                             for k, v in row["picks"].items()},
                       "f": row["flips"]}, sort_keys=True)


def _signature() -> str:
    return json.dumps([[row["id"], _row_sig(row)] for row in _state.get("rows", [])
                       if _row_complete(row)])


def _clear_preview() -> None:
    prev = _state.pop("preview", None)
    if not prev:
        return
    _delete_items(prev["items"])
    _refresh_viewport()


def _refresh_viewport() -> None:
    try:
        adsk.core.Application.get().activeViewport.refresh()
    except Exception:
        pass


def _preview_map() -> dict:
    """Row id -> preview copy, for the copies in the current preview."""
    prev = _state.get("preview")
    if not prev:
        return {}
    return {rid: occ for rid, (occ, _sets) in zip(prev["order"], prev["items"])}


def _preview_row_of(entity):
    """(row id, preview copy) when entity lies on a preview copy, else None."""
    for rid, occ in _preview_map().items():
        if _in_occ(entity, occ):
            return rid, occ
    return None


def _row_pos(row_id) -> Optional[int]:
    for i, row in enumerate(_state.get("rows", [])):
        if row["id"] == row_id:
            return i
    return None


def _delete_items(items) -> None:
    for occ, sets in reversed(items):
        for acs in sets:
            try:
                acs.deleteMe()
            except Exception:
                pass
        try:
            occ.deleteMe()
        except Exception:
            pass


def _sync_preview() -> dict:
    """Bring the preview up to date with the complete rows, in order.

    Copies whose row (and every row before it) is unchanged are kept; from the
    first changed row on, copies are rebuilt, since later copies may be
    attached to earlier ones. Returns the preview record.
    """
    des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
    root = des.rootComponent
    try:
        des.timeline.moveToEnd()
    except Exception:
        pass
    src_occ = _state["src_occ"]
    prev = _state.get("preview") or {"items": [], "order": [], "row_sigs": {}, "errors": {}}
    rows = _state["rows"]
    complete = [row for row in rows if _row_complete(row)]

    keep = 0
    for idx, row in enumerate(complete):
        if idx >= len(prev["order"]) or prev["order"][idx] != row["id"] or \
                prev["row_sigs"].get(row["id"]) != _row_sig(row):
            break
        try:
            if not prev["items"][idx][0].isValid:
                break
        except Exception:
            break
        keep += 1

    _delete_items(prev["items"][keep:])
    for rid in prev["order"][keep:]:
        prev["row_sigs"].pop(rid, None)
        prev["errors"].pop(rid, None)
    prev["items"] = prev["items"][:keep]
    prev["order"] = prev["order"][:keep]
    built = dict(zip(prev["order"], (occ for occ, _ in prev["items"])))

    for row in complete[keep:]:
        number = rows.index(row) + 1
        try:
            occ, sets, errs = _build_instance(root, src_occ, row, number, built)
        except Exception as exc:
            prev["errors"][row["id"]] = [f"Copy {number}: {exc}"]
            continue
        built[row["id"]] = occ
        prev["items"].append((occ, sets))
        prev["order"].append(row["id"])
        prev["row_sigs"][row["id"]] = _row_sig(row)
        # Fusion still places a copy whose constraints conflict, just somewhere wrong.
        HS = adsk.fusion.FeatureHealthStates
        for acs in sets:
            try:
                # A conflicting set reports Warning ("Compute Failed"), not Error.
                if acs.healthState in (HS.WarningFeatureHealthState, HS.ErrorFeatureHealthState):
                    msg = (f"Copy {number}: its constraints conflict, so Fusion can't place it. "
                           "Check that each picked face matches the original's (e.g. a side face "
                           "for a side-face constraint), or try Flip.")
                    bad = _existing_conflicts(root, sets)
                    if bad:
                        # A set already in conflict elsewhere makes any new set that ties
                        # two parts together fail too (Fusion re-solves them together).
                        msg += (" The design already has conflicting constraints, which also "
                                "block new ones: " + ", ".join(bad[:4]) + ". Fix or suppress them first.")
                    errs = list(errs) + [msg]
                    break
            except Exception:
                pass
        prev["errors"][row["id"]] = errs

    prev["skipped"] = sum(1 for row in rows if not _row_complete(row)
                          and any(pk for v in row["picks"].values() for pk in v))
    prev["sig"] = _signature()
    _state["preview"] = prev
    _refresh_viewport()
    return prev


def _existing_conflicts(root, ours) -> list:
    """Names of other constraint sets Fusion can't solve (not just missing references)."""
    mine = set()
    for acs in ours:
        try:
            mine.add(acs.entityToken)
        except Exception:
            pass
    HS = adsk.fusion.FeatureHealthStates
    out = []
    try:
        for acs in root.assemblyConstraintSets:
            try:
                if acs.entityToken in mine or acs.healthState not in (
                        HS.WarningFeatureHealthState, HS.ErrorFeatureHealthState):
                    continue
                msg = (acs.errorOrWarningMessage or "").lower()
                # Sets solving from cached geometry ("Reference Failures") don't block others.
                if "reference failure" in msg or "missing" in msg:
                    continue
                if acs.timelineObject is not None and acs.timelineObject.isSuppressed:
                    continue
                out.append(acs.name)
            except Exception:
                pass
    except Exception:
        pass
    return out


def _preview_errors(prev) -> list:
    return [e for errs in prev["errors"].values() for e in errs]


# ---------------------------------------------------------------------------
# State / palette data
# ---------------------------------------------------------------------------

_row_seq = [0]


def _empty_row() -> dict:
    # The id stays with the row when rows are added or removed, so a pick on a
    # copy keeps pointing at the right one.
    _row_seq[0] += 1
    return {"id": _row_seq[0], "picks": {}, "flips": {}}


def _varying_subs() -> list:
    return [s for s in _state.get("subs", []) if s["varies"]]


def _sub(sid: str) -> Optional[dict]:
    return next((s for s in _state.get("subs", []) if s["id"] == sid), None)


def _columns() -> list:
    return [(s["id"], k) for s in _varying_subs() for k in range(len(s["slots"]))]


def _cell_filled(row, sid, k) -> bool:
    picks = row["picks"].get(sid, [])
    return k < len(picks) and picks[k] is not None


def _column_count(sid, k) -> int:
    return sum(1 for r in _state["rows"] if _cell_filled(r, sid, k))


def _next_in_column(start_row: int, sid: str, k: int):
    """Next empty cell down one column. The column with the most picks adds new copies as it goes;
    later columns stop at the last existing copy."""
    rows = _state["rows"]
    for r in range(start_row, len(rows)):
        if not _cell_filled(rows[r], sid, k):
            return r, sid, k
    others = [_column_count(s, j) for s, j in _columns() if (s, j) != (sid, k)]
    if _column_count(sid, k) > max(others, default=0):
        rows.append(_empty_row())
        return len(rows) - 1, sid, k
    return None


def _first_empty_cell():
    """First empty cell copy by copy: every varied reference of copy 1, then copy 2, ...
    After the last copy, a new one is added."""
    cols = _columns()
    if not cols:
        return None
    for r, row in enumerate(_state["rows"]):
        for sid, k in cols:
            if not _cell_filled(row, sid, k):
                return r, sid, k
    _state["rows"].append(_empty_row())
    return len(_state["rows"]) - 1, cols[0][0], cols[0][1]


def _trim_empty_rows() -> None:
    rows = _state.get("rows", [])
    while len(rows) > 1 and not any(pk for v in rows[-1]["picks"].values() for pk in v):
        rows.pop()


def _pick_label(pk) -> str:
    if pk.get("on_row") is not None:
        pos = _row_pos(pk["on_row"])
        return f"{pk.get('short', '')} · " + (f"Copy {pos + 1}" if pos is not None else "removed copy")
    return pk.get("label") or ""


def _data() -> dict:
    subs = _state.get("subs", [])
    rows = []
    for row in _state.get("rows", []):
        cells = {}
        for s in subs:
            if not s["varies"]:
                continue
            picks = row["picks"].get(s["id"], [])
            cells[s["id"]] = [_pick_label(pk) if pk else None
                              for pk in (picks + [None] * (len(s["slots"]) - len(picks)))]
        rows.append({"cells": cells, "flips": {k: bool(v) for k, v in row["flips"].items()},
                     "complete": _row_complete(row) and bool(_varying_subs())})
    prev = _state.get("preview")
    src = _state.get("src_occ")
    picking = _state.get("picking")
    return {
        "source":  src.name if src is not None else "",
        "subs":    [{k: s[k] for k in ("id", "set_name", "name", "type", "other", "slots", "varies")}
                    for s in subs],
        "rows":    rows,
        "picking": {"row": picking[0], "sub": picking[1], "slot": picking[2]} if picking else None,
        "preview": ({"count": len(prev["items"]), "current": prev["sig"] == _signature()}
                    if prev else None),
    }


def _send(action: str, data: dict) -> None:
    global _palette
    if _palette is None:
        try:
            _palette = adsk.core.Application.get().userInterface.palettes.itemById(PALETTE_ID)
        except Exception:
            pass
    if _palette is not None:
        try:
            _palette.sendInfoToHTML(action, json.dumps(data))
        except Exception:
            pass


def _push() -> None:
    _send("data", _data())


def _status(msg: str) -> None:
    _send("status", {"message": msg})


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def has_constraints(root, occ) -> bool:
    return bool(find_constraint_sets(root, occ))


def start(src_occ) -> None:
    """Open the collector for src_occ (called from the Proliferate dialog's OK)."""
    des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
    _clear_preview()
    _state.clear()
    _state["src_occ"] = src_occ
    _state["subs"] = _collect(des.rootComponent, src_occ)
    _state["rows"] = [_empty_row()]
    _state["picking"] = None
    _open_palette()
    _push()


def _open_palette() -> None:
    global _palette, _ph
    ui = adsk.core.Application.get().userInterface
    _palette = ui.palettes.itemById(PALETTE_ID)
    if _palette is None:
        html = os.path.join(os.path.dirname(__file__), "resources", "constraints", "index.html")
        _palette = ui.palettes.add(PALETTE_ID, PALETTE_TITLE,
                                   pathlib.Path(html).as_uri(),
                                   True, True, True, 380, 480, True)
        _ph = _PaletteHandler()
        _palette.incomingFromHTML.add(_ph)
        _retained.append(_ph)
        closed = _PaletteClosedHandler()
        _palette.closed.add(closed)
        _retained.append(closed)
    else:
        _palette.isVisible = True
        if _ph is None:
            _ph = _PaletteHandler()
            _palette.incomingFromHTML.add(_ph)
            _retained.append(_ph)


def unregister(ui) -> None:
    global _palette, _ph, _run_handler
    try:
        _clear_preview()
    except Exception:
        pass
    _ph = None
    _run_handler = None
    try:
        cd = ui.commandDefinitions.itemById(RUN_CMD_ID)
        if cd is not None:
            cd.deleteMe()
    except Exception:
        pass
    if _palette is not None:
        try:
            _palette.deleteMe()
        except Exception:
            pass
        _palette = None
    _state.clear()
    _retained.clear()


# ---------------------------------------------------------------------------
# Palette events
# ---------------------------------------------------------------------------

def _invalidate_note() -> None:
    if _state.get("preview") and _state["preview"]["sig"] != _signature():
        _status("Preview is out of date — click Preview to rebuild it.")


def _reject_reason(entity, sub, k, row_i: int) -> Optional[str]:
    # Geometry on the source itself is allowed: a copy can attach to the original
    # (e.g. back to back with it). So is an earlier copy's preview: the copy is
    # then attached to that copy, which is built before it.
    hit = _preview_row_of(entity)
    if hit is not None:
        rid, occ = hit
        pos = _row_pos(rid)
        if pos is None or pos >= row_i:
            return (f"That's on copy {pos + 1 if pos is not None else '?'}. A copy can only attach "
                    "to an earlier copy, the original, or other parts.")
        if _to_instance(entity, occ, _state["src_occ"]) is None:
            return "Couldn't match that geometry on the original component. Pick something else."
    want = sub["families"][k] if k < len(sub["families"]) else "other"
    if want != "other" and _family(entity) != want:
        return f"Pick {_FAMILY_WORDS.get(want, want)}: the original reference is a {sub['slots'][k]}."
    return None


def _store_pick(cell, entity) -> None:
    row_i, sid, k = cell
    sub = _sub(sid)
    picks = _state["rows"][row_i]["picks"].setdefault(sid, [])
    while len(picks) < len(sub["slots"]):
        picks.append(None)
    hit = _preview_row_of(entity)
    if hit is not None:
        # On an earlier copy's preview: keep the same geometry on the source and
        # the copy's row, so it can be re-made on whatever copy that row builds.
        rid, occ = hit
        src = _to_instance(entity, occ, _state["src_occ"])
        src_token = ""
        try:
            src_token = src.entityToken
        except Exception:
            pass
        picks[k] = {"on_row": rid, "src_entity": src, "src_token": src_token,
                    "token": f"{src_token}@{rid}", "short": _short(entity)}
        return
    token = ""
    try:
        token = entity.entityToken
    except Exception:
        pass
    picks[k] = {"entity": entity, "token": token, "label": f"{_short(entity)} · {_owner_name(entity)}"}


# ---------------------------------------------------------------------------
# Select similar (per Varies column)
# ---------------------------------------------------------------------------

_SIM_DIR_TOL = 0.9998   # cos(~1.1°)
_SIM_REL_TOL = 1e-3     # relative size tolerance
_SIM_DIA_TOL = 0.005    # cm: holes/pins must have the same diameter within ±0.05 mm
_SIM_FACE_TOL = 0.20    # other faces: area and each frame side within ±20 %


def _face_frame(face) -> Optional[tuple]:
    """Sides of the face's bounding frame, largest first. Planes use their own in-plane extents
    (so a rotated copy of the face still matches); other faces fall back to the world box."""
    try:
        g = face.geometry
        if type(g).__name__ == "Plane":
            n = _vec(g.normal)
            axes = [_vec(g.uDirection)]          # candidate frame directions in the plane
            pts = []
            for edge in face.edges:
                ev = edge.evaluator
                ok, s, e = ev.getParameterExtents()
                if ok:
                    ok, stroke = ev.getStrokes(s, e, 0.005)
                    if ok:
                        pts.extend(stroke)
                try:
                    lg = edge.geometry
                    if type(lg).__name__ == "Line3D" and len(axes) < 24:
                        axes.append(_vec(lg.startPoint.vectorTo(lg.endPoint)))
                except Exception:
                    pass
            best = None
            for a in axes:
                if a is None or n is None:
                    continue
                b = n.crossProduct(a)
                b.normalize()
                ua = [p.x * a.x + p.y * a.y + p.z * a.z for p in pts]
                vb = [p.x * b.x + p.y * b.y + p.z * b.z for p in pts]
                if not ua:
                    break
                w, h = max(ua) - min(ua), max(vb) - min(vb)
                if best is None or w * h < best[0] * best[1]:
                    best = (w, h)
            if best:
                return tuple(sorted(best, reverse=True))
    except Exception:
        pass
    try:
        bb = face.boundingBox
        d = (bb.maxPoint.x - bb.minPoint.x, bb.maxPoint.y - bb.minPoint.y, bb.maxPoint.z - bb.minPoint.z)
        return tuple(sorted(d, reverse=True))
    except Exception:
        return None


def _within(a, b, tol) -> bool:
    return abs(a - b) <= tol * max(abs(a), 1e-6)


def _vec(v) -> Optional[adsk.core.Vector3D]:
    try:
        u = v.copy()
        u.normalize()
        return u
    except Exception:
        return None


def _face_normal(face) -> Optional[adsk.core.Vector3D]:
    """Outward normal of a planar face (respects reversed faces, unlike Plane.normal)."""
    try:
        ok, n = face.evaluator.getNormalAtPoint(face.pointOnFace)
        if ok:
            return _vec(n)
    except Exception:
        pass
    try:
        return _vec(face.geometry.normal)
    except Exception:
        return None


def _shape_key(entity) -> Optional[dict]:
    """Shape fingerprint used to find look-alikes; None when Select similar can't handle the type."""
    try:
        if isinstance(entity, adsk.fusion.BRepFace):
            g = entity.geometry
            cls = type(g).__name__
            d = {"t": "face", "cls": cls}
            if cls not in ("Cylinder", "Sphere", "Torus"):
                d.update(frame=_face_frame(entity))
            if cls == "Plane":
                d.update(dir=_face_normal(entity), area=entity.area)
            elif cls == "Cylinder":
                d.update(size=g.radius, axis=_vec(g.axis))
            elif cls == "Cone":
                d.update(size=g.halfAngle, axis=_vec(g.axis), area=entity.area)
            elif cls == "Sphere":
                d.update(size=g.radius)
            elif cls == "Torus":
                d.update(size=g.majorRadius, size2=g.minorRadius, axis=_vec(g.axis))
            else:
                d.update(area=entity.area)
            return d
        if isinstance(entity, adsk.fusion.BRepEdge):
            g = entity.geometry
            cls = type(g).__name__
            if cls in ("Circle3D", "Arc3D"):
                return {"t": "edge", "cls": "circle", "size": g.radius, "axis": _vec(g.normal),
                        **({"len": entity.length} if cls == "Arc3D" else {})}
            if cls == "Line3D":
                return {"t": "edge", "cls": cls, "len": entity.length,
                        "axis": _vec(g.startPoint.vectorTo(g.endPoint))}
            return {"t": "edge", "cls": cls, "len": entity.length}
    except Exception:
        pass
    return None


def _close(a, b) -> bool:
    return abs(a - b) <= _SIM_REL_TOL * max(abs(a), abs(b), 1e-6)


def _matches(ref: dict, cand: Optional[dict]) -> bool:
    if cand is None or cand["t"] != ref["t"] or cand["cls"] != ref["cls"]:
        return False
    for key in ("size", "size2", "area", "len"):
        if key not in ref:
            continue
        if key not in cand:
            return False
        if key == "size" and ref["cls"] in ("Cylinder", "circle"):
            if abs(2 * ref[key] - 2 * cand[key]) > _SIM_DIA_TOL:   # diameter ±0.05 mm
                return False
        elif key == "area" and ref["t"] == "face":
            if not _within(ref[key], cand[key], _SIM_FACE_TOL):    # area ±20 %
                return False
        elif not _close(ref[key], cand[key]):
            return False
    if ref.get("frame"):                    # each side of the bounding frame ±20 %
        cf = cand.get("frame")
        if not cf or len(cf) != len(ref["frame"]):
            return False
        if not all(_within(a, b, _SIM_FACE_TOL) for a, b in zip(ref["frame"], cf)):
            return False
    if ref.get("dir") is not None:          # planar face: same facing direction
        if cand.get("dir") is None or ref["dir"].dotProduct(cand["dir"]) < _SIM_DIR_TOL:
            return False
    if ref.get("axis") is not None:         # axes: either sense
        if cand.get("axis") is None or abs(ref["axis"].dotProduct(cand["axis"])) < _SIM_DIR_TOL:
            return False
    return True


def _ekey(entity) -> tuple:
    """Identity of a face/edge in a specific occurrence (proxies of one entity compare equal)."""
    try:
        ctx = entity.assemblyContext
        path = _full_path(ctx) if ctx is not None else ""
    except Exception:
        path = ""
    try:
        body = entity.body.name
    except Exception:
        body = ""
    try:
        tid = entity.tempId
    except Exception:
        tid = id(entity)
    return path, body, type(entity).__name__, tid


def _occ_within(occ, outer) -> bool:
    a, b = _full_path(occ), _full_path(outer)
    return bool(a) and bool(b) and (a == b or a.startswith(b + "+"))


def _used_keys(root) -> set:
    """Faces/edges already referenced by a constraint or joint (an occupied hole is not offered)."""
    used = set()

    def add(e):
        if e is None:
            return
        try:
            for a in _atoms(e)[0]:
                used.add(_ekey(a))
        except Exception:
            pass

    try:
        for acs in root.assemblyConstraintSets:
            for ac in acs.assemblyConstraints:
                d = ac.definition
                try:
                    if isinstance(d, adsk.fusion.CenteredAssemblyConstraintDefinition):
                        add(d.componentOneGeometry)
                        add(d.componentTwoGeometry)
                    else:
                        add(d.entityOne)
                        add(d.entityTwo)
                except Exception:
                    pass
    except Exception:
        pass
    for coll in ("joints", "asBuiltJoints"):
        try:
            for j in getattr(root, coll):
                for geo in (j.geometryOrOriginOne, j.geometryOrOriginTwo):
                    jg = adsk.fusion.JointGeometry.cast(geo)
                    if jg is not None:
                        for attr in ("entityOne", "entityTwo"):
                            try:
                                add(getattr(jg, attr))
                            except Exception:
                                pass
        except Exception:
            pass
    return used


def _similar_candidates(orig) -> list:
    """Faces/edges shaped like `orig` on every occurrence of the component it belongs to."""
    ref = _shape_key(orig)
    if ref is None:
        return []
    des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
    root = des.rootComponent
    src = _state["src_occ"]
    previews = [occ for occ, _ in (_state.get("preview") or {}).get("items", [])]
    bodies = []
    ctx = orig.assemblyContext
    if ctx is None:
        bodies = list(root.bRepBodies)
    else:
        comp = ctx.component
        try:
            occs = list(root.allOccurrencesByComponent(comp))
        except Exception:
            occs = [ctx]
        for occ in occs:
            if _occ_within(occ, src) or any(_occ_within(occ, p) for p in previews):
                continue
            for b in comp.bRepBodies:
                try:
                    bodies.append(b.createForAssemblyContext(occ))
                except Exception:
                    pass
    used = _used_keys(root)
    used.add(_ekey(orig))
    out, seen = [], set()
    for body in bodies:
        try:
            ents = body.faces if ref["t"] == "face" else body.edges
        except Exception:
            continue
        for e in ents:
            k = _ekey(e)
            if k in used or k in seen:
                continue
            if _matches(ref, _shape_key(e)):
                seen.add(k)
                out.append(e)
    return out


def _dist(a, b) -> float:
    if a is None or b is None:
        return float("inf")
    return a.distanceTo(b)


def _select_similar(sid: str, k: int) -> None:
    sub = _sub(sid)
    src = _state["src_occ"]
    p = _parse(sub["ac"].definition, src) if sub else None
    if p is None or k >= len(p["other"]):
        _status("That constraint no longer references the source.")
        return
    orig = p["other"][k]
    if _shape_key(orig) is None:
        _status("Select similar works when the original reference is a face or an edge. Pick this column by hand.")
        return
    rows = _state["rows"]
    taken = {_ekey(_pick_entity(r["picks"][sid][k])) for r in rows
             if _cell_filled(r, sid, k) and _pick_entity(r["picks"][sid][k]) is not None}
    found = _similar_candidates(orig)
    cands = [e for e in found if _ekey(e) not in taken]
    if not cands:
        _status(f"No unused references like the original {sub['slots'][k]} were found." if not found
                else "Every similar reference is already in this column.")
        return

    orig_pt = _ref_point(orig)
    anchors = []    # other columns already holding picks: (sid, k, offset from their original to ours)
    for s2, j in _columns():
        if (s2, j) == (sid, k) or not _column_count(s2, j):
            continue
        p2 = _parse(_sub(s2)["ac"].definition, src)
        if p2 is None or j >= len(p2["other"]):
            continue
        a = _ref_point(p2["other"][j])
        if a is None or orig_pt is None:
            continue
        anchors.append((_family(p2["other"][j]) != "plane", s2, j, a.vectorTo(orig_pt)))
    anchors.sort(key=lambda t: not t[0])

    filled = 0
    if anchors:
        # Pair with copies that already exist: where should this copy's reference be?
        predicted = {}
        for ri, row in enumerate(rows):
            if _cell_filled(row, sid, k):
                continue
            for _, s2, j, off in anchors:
                if _cell_filled(row, s2, j):
                    pt = _ref_point(_pick_entity(row["picks"][s2][j]))
                    if pt is not None:
                        pt = pt.copy()
                        pt.translateBy(off)
                        predicted[ri] = pt
                        break
        pts = [_ref_point(e) for e in cands]
        spacing = min((_dist(pts[a], pts[b]) for a in range(len(pts)) for b in range(a + 1, len(pts))),
                      default=float("inf"))
        tol = max(spacing * 0.5, 0.05) if spacing != float("inf") else float("inf")
        pairs = sorted((_dist(pt, pts[ci]), ri, ci) for ri, pt in predicted.items() for ci in range(len(cands)))
        used_r, used_c = set(), set()
        for d, ri, ci in pairs:
            if d > tol or ri in used_r or ci in used_c:
                continue
            used_r.add(ri)
            used_c.add(ci)
            _store_pick((ri, sid, k), cands[ci])
            filled += 1
        left = len(predicted) - filled
        msg = f"Matched {filled} of {len(predicted)} cop{'y' if len(predicted) == 1 else 'ies'}"
        msg += f" ({left} left to pick by hand)." if left else "."
    else:
        # Leading column: nearest first, filling empty cells, then adding copies.
        cands.sort(key=lambda e: _dist(orig_pt, _ref_point(e)))
        queue = list(cands)
        for ri, row in enumerate(rows):
            if queue and not _cell_filled(row, sid, k):
                _store_pick((ri, sid, k), queue.pop(0))
                filled += 1
        for e in queue:
            rows.append(_empty_row())
            _store_pick((len(rows) - 1, sid, k), e)
            filled += 1
        msg = f"Found {filled} similar reference{'' if filled == 1 else 's'} for {sub['name']}."
    _trim_empty_rows()
    _push()
    _invalidate_note()
    _highlight_column(sid, k)
    _status(msg + " Remove any you don't want with × (or the row's ✕).")


def _highlight_column(sid: str, k: int) -> None:
    ui = adsk.core.Application.get().userInterface
    try:
        ui.activeSelections.clear()
        for row in _state["rows"]:
            if _cell_filled(row, sid, k):
                e = _pick_entity(row["picks"][sid][k])
                if e is not None:
                    ui.activeSelections.add(e)
    except Exception:
        pass


def _next_cell(mode: str, cell):
    """The cell to pick after cell: copy by copy ("copy" mode) or down its column."""
    if mode == "copy":
        return _first_empty_cell()
    row_i, sid, k = cell
    return _next_in_column(row_i + 1, sid, k)


def _pick_loop(cell, mode: str = "column") -> None:
    """Pick cells one at a time until done or the user presses Esc.

    mode "column" goes down one column; "copy" fills every varied reference of a
    copy before moving to the next. When a pick completes a copy, picking pauses
    while that copy is previewed (so the next copy can attach to it) and then
    carries on (_auto_preview, then the palette sends "resume_pick").
    """
    if _state.get("selecting"):
        return
    if cell is None:
        _push()   # the palette greys itself out on click; tell it nothing is being picked
        _status("Nothing left to pick in that column.")
        return
    ui = adsk.core.Application.get().userInterface
    _state["selecting"] = True
    end_msg = "Picking stopped."
    pause_for_preview = False
    try:
        while cell is not None:
            row_i, sid, k = cell
            sub = _sub(sid)
            if sub is None:
                break
            _state["picking"] = cell
            _push()
            try:
                ui.activeSelections.clear()   # a leftover selection must not count as the next pick
            except Exception:
                pass
            try:
                sel = ui.selectEntity(f"Copy {row_i + 1} · {sub['name']}: pick the {sub['slots'][k]}"
                                      "  (Esc to stop)", _PICK_FILTER)
            except Exception:
                sel = None
            entity = sel.entity if sel is not None else None
            if entity is None:
                break
            reason = _reject_reason(entity, sub, k, row_i)
            if reason:
                _status(reason)
                continue
            _store_pick(cell, entity)
            _status("")
            if _row_complete(_state["rows"][row_i]):
                pause_for_preview = True
                _state["resume"] = (mode, cell)
                break
            cell = _next_cell(mode, cell)
        else:
            end_msg = "Column filled. Pick another column, or Preview / Create."
    finally:
        _state["selecting"] = False
        _state["picking"] = None
        _trim_empty_rows()
        try:
            ui.activeSelections.clear()
        except Exception:
            pass
        _push()
        if not pause_for_preview:
            _status(end_msg)
            _invalidate_note()
    if pause_for_preview:
        _status(f"Previewing copy {cell[0] + 1}…")
        _run_as_command(_auto_preview, "Proliferate preview")


def _auto_preview() -> None:
    """Preview the copy just completed (and any that changed), then resume picking."""
    try:
        prev = _sync_preview()
    except Exception as exc:
        _state.pop("resume", None)
        _push()     # never leave the palette waiting for a pick that won't come
        _status(f"Preview failed: {exc}. Picking stopped.")
        return
    _push()
    errors = _preview_errors(prev)
    if errors:
        _state.pop("resume", None)
        _status(f"{len(errors)} problem(s): " + "; ".join(errors[:3]) + " Picking stopped.")
        return
    if _state.get("resume"):
        _send("resume", {})


def _highlight(sub_id: str) -> None:
    sub = next((s for s in _state.get("subs", []) if s["id"] == sub_id), None)
    if sub is None:
        return
    ui = adsk.core.Application.get().userInterface
    try:
        p = _parse(sub["ac"].definition, _state["src_occ"])
        ui.activeSelections.clear()
        for e in (p["our"] + p["other"]) if p else []:
            try:
                ui.activeSelections.add(e)
            except Exception:
                pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Model changes run inside a dialog-less command so each is ONE undo step
# (Fusion groups everything done in a command's execute into one transaction).
# ---------------------------------------------------------------------------

RUN_CMD_ID = "Proliferate_ConstraintRun"
_run_pending: dict = {}
_run_handler = None


class _RunCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            h = _RunExecute()
            args.command.execute.add(h)
            _retained.append(h)
        except Exception:
            _status("Error: " + traceback.format_exc().splitlines()[-1])


class _RunExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        fn = _run_pending.pop("fn", None)
        if fn is None:
            return
        try:
            fn()
        except Exception:
            try:
                _push()
            except Exception:
                pass
            _status("Error: " + traceback.format_exc().splitlines()[-1])


def _run_as_command(fn, label: str) -> None:
    """Run fn inside a command (no inputs, so it executes straight away) as one undo step."""
    global _run_handler
    ui = adsk.core.Application.get().userInterface
    cd = ui.commandDefinitions.itemById(RUN_CMD_ID)
    if cd is not None and _run_handler is None:     # left over from before a reload: stale handler
        try:
            cd.deleteMe()
        except Exception:
            pass
        cd = None
    if cd is None:
        cd = ui.commandDefinitions.addButtonDefinition(RUN_CMD_ID, "Proliferate", "Proliferate with constraints")
        _run_handler = _RunCreated()
        cd.commandCreated.add(_run_handler)
        _retained.append(_run_handler)
    try:
        cd.name = label    # shown in Undo
    except Exception:
        pass
    _run_pending["fn"] = fn
    cd.execute()


def _do_preview() -> None:
    prev = _sync_preview()
    items, errors = prev["items"], _preview_errors(prev)
    _push()
    msg = f"Previewing {len(items)} cop{'y' if len(items) == 1 else 'ies'}."
    if errors:
        msg += f" {len(errors)} problem(s): " + "; ".join(errors[:3])
    _status(msg)


def _do_clear_preview() -> None:
    _clear_preview()
    _push()
    _status("Preview cleared.")


def _create() -> None:
    app = adsk.core.Application.get()
    # The preview copies become the real copies; only rows that changed since
    # the last preview are (re)built.
    prev = _sync_preview()
    items, errors, skipped = prev["items"], _preview_errors(prev), prev.get("skipped", 0)
    _state.pop("preview", None)
    msg = f"Created {len(items)} cop{'y' if len(items) == 1 else 'ies'} of {_state['src_occ'].name}."
    if skipped:
        msg += f"\n{skipped} incomplete row(s) were skipped."
    if errors:
        msg += "\n\nProblems:\n" + "\n".join(errors[:12])
        if len(errors) > 12:
            msg += f"\n… and {len(errors) - 12} more."
    app.userInterface.messageBox(msg, "Proliferate")
    _state["rows"] = [_empty_row()]
    _push()
    _status(msg.splitlines()[0])


class _PaletteHandler(adsk.core.HTMLEventHandler):
    def notify(self, args):
        try:
            action = args.action
            try:
                data = json.loads(args.data or "{}")
            except Exception:
                data = {}
            if not _state.get("src_occ") and action != "ready":
                return
            if action == "ready":
                if _state.get("src_occ"):
                    _push()
            elif _state.get("selecting"):
                _status("Finish picking first: press Esc in the viewport.")
            elif action == "set_varies":
                for s in _state["subs"]:
                    if s["id"] == data.get("sub"):
                        s["varies"] = bool(data.get("varies"))
                _push()
                _invalidate_note()
            # All picking goes copy by copy (every varied reference of a copy, then
            # the next copy), so each copy is complete, and previewed, before the
            # next one, which can then attach to it. A cell or column header only
            # chooses where to start.
            elif action == "start_pick":
                _pick_loop((int(data.get("row", 0)), str(data.get("sub", "")), int(data.get("slot", 0))),
                           "copy")
            elif action == "pick_column":
                _pick_loop(_next_in_column(0, str(data.get("sub", "")), int(data.get("slot", 0)))
                           or _first_empty_cell(), "copy")
            elif action == "pick_next":
                _pick_loop(_first_empty_cell(), "copy")
            elif action == "resume_pick":
                res = _state.pop("resume", None)
                nxt = _next_cell(res[0], res[1]) if res else None
                if nxt is None:
                    _push()
                    _status("Column filled. Pick another column, or Preview / Create."
                            if res else "")
                else:
                    _pick_loop(nxt, res[0])
            elif action == "similar":
                _select_similar(str(data.get("sub", "")), int(data.get("slot", 0)))
            elif action == "clear_cell":
                row = _state["rows"][int(data["row"])]
                picks = row["picks"].get(str(data["sub"]), [])
                k = int(data.get("slot", 0))
                if k < len(picks):
                    picks[k] = None
                # A copy with nothing left picked is gone (deselecting a Select-similar match).
                rows = _state["rows"]
                if len(rows) > 1 and not any(pk for v in row["picks"].values() for pk in v):
                    rows.remove(row)
                _push()
                _invalidate_note()
            elif action == "toggle_flip":
                row = _state["rows"][int(data["row"])]
                sid = str(data["sub"])
                row["flips"][sid] = not row["flips"].get(sid, False)
                _push()
                _invalidate_note()
            elif action == "add_row":
                _state["rows"].append(_empty_row())
                _push()
            elif action == "delete_row":
                r = int(data["row"])
                if 0 <= r < len(_state["rows"]):
                    del _state["rows"][r]
                if not _state["rows"]:
                    _state["rows"].append(_empty_row())
                _push()
                _invalidate_note()
            elif action == "highlight":
                _highlight(str(data.get("sub", "")))
            elif action == "preview":
                _run_as_command(_do_preview, "Proliferate preview")
            elif action == "clear_preview":
                _run_as_command(_do_clear_preview, "Proliferate clear preview")
            elif action == "create":
                _run_as_command(_create, "Proliferate")
        except Exception:
            try:
                _push()   # resync so the palette is never left greyed out
            except Exception:
                pass
            _status("Error: " + traceback.format_exc().splitlines()[-1])


class _PaletteClosedHandler(adsk.core.UserInterfaceGeneralEventHandler):
    def notify(self, args):
        global _palette
        _palette = None
        try:
            _clear_preview()
        except Exception:
            pass
        try:
            adsk.core.Application.get().userInterface.activeSelections.clear()
        except Exception:
            pass
