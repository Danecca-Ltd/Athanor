"""Supplant command — core logic (v0.5.0 — HTML palette UI).

Workflow:
  1. Click Supplant button → setup dialog to select original and replacement.
  2. On OK, the HTML palette opens showing all joint references.
  3. Click a joint row to highlight the original geometry in the viewport.
  4. Click Pick → on a row, then click the matching face or edge on the
     replacement in the viewport (Esc cancels). No dialog is shown.
  5. When all joints are mapped, click Execute Supplant in the palette footer.
"""

from __future__ import annotations

import json
import pathlib
import os
import traceback
from typing import Optional

import math

import adsk.core
import adsk.fusion

# ---------------------------------------------------------------------------
# IDs
# ---------------------------------------------------------------------------

COMMAND_SETUP_ID    = "Supplant_Setup"
BATCHINSERT_ID      = "BatchInsert_Command"
PALETTE_ID          = "Supplant_Palette"
PALETTE_TITLE       = "Supplant"

INPUT_ORIGINAL    = "sp_original"
INPUT_REPLACEMENT = "sp_replacement"

_retained: list = []
_palette = None   # active palette instance
_ph      = None   # _PaletteHTMLHandler for the current session (avoid duplicates)

# ---------------------------------------------------------------------------
# Mapping state
# ---------------------------------------------------------------------------

_mapping: dict = {}


def _extract_face_slots(geom_obj):
    """Return [(slot_name, face_or_entity), ...] for all face/edge/plane attrs on geom_obj."""
    if geom_obj is None:
        return []
    _face_types = (adsk.fusion.BRepFace, adsk.fusion.BRepEdge,
                   adsk.fusion.ConstructionPlane, adsk.fusion.ConstructionAxis,
                   adsk.fusion.ConstructionPoint)
    slots = []
    seen_ids = set()
    for attr in ("planeOne", "planeTwo", "entityOne", "entityTwo",
                 "face", "entity", "edge", "planarFace", "cylindricalFace",
                 "conicalFace", "plane", "axis"):
        try:
            val = getattr(geom_obj, attr, None)
            if val is not None and isinstance(val, _face_types):
                fid = id(val)
                if fid not in seen_ids:
                    seen_ids.add(fid)
                    slots.append((attr, val))
        except Exception:
            pass
    if not slots:
        for attr in dir(geom_obj):
            if attr.startswith('_'):
                continue
            try:
                val = getattr(geom_obj, attr)
                if val is not None and isinstance(val, _face_types):
                    fid = id(val)
                    if fid not in seen_ids:
                        seen_ids.add(fid)
                        slots.append((attr, val))
            except Exception:
                pass
    return slots


def _init_mapping(orig_occ, repl_occ, refs: dict) -> None:
    _mapping.clear()
    _mapping["orig_occ"]      = orig_occ
    _mapping["repl_occ"]      = repl_occ
    _mapping["refs"]          = refs
    _mapping["picking_token"]   = None
    _mapping["preview_enabled"] = True
    try:
        _mapping["repl_occ_original_transform"] = repl_occ.transform.copy()
    except Exception:
        _mapping["repl_occ_original_transform"] = None
    items = []
    for joint, side in refs["joints"]:
        try:
            other      = joint.occurrenceTwo if side == "one" else joint.occurrenceOne
            other_name = other.name if other else "other"
        except Exception:
            other_name = "other"
        label = f"{joint.name}  →  {other_name}"
        items.append((joint, side, label))
    for ac, our_side, slot_key in refs.get("assembly_constraints", []):
        try:
            defn      = ac.definition
            _cls      = type(defn).__name__
            if "Angle" in _cls:
                type_name, kind = "Angle", "angle"
            elif "Tangent" in _cls:
                type_name, kind = "Tangent", "tangent"
            elif "Centered" in _cls or "Center" in _cls:
                type_name, kind = "Centered", "centered"
            elif "Align" in _cls or "Mate" in _cls:
                type_name, kind = "Mate", "mate"
            else:
                _ACT = adsk.fusion.AssemblyConstraintTypes
                type_name, kind = {
                    _ACT.AlignAssemblyConstraintType:    ("Mate", "mate"),
                    _ACT.AngleAssemblyConstraintType:    ("Angle", "angle"),
                    _ACT.CenteredAssemblyConstraintType: ("Centered", "centered"),
                    _ACT.TangentAssemblyConstraintType:  ("Tangent", "tangent"),
                }.get(getattr(defn, 'constraintType', None), (_cls or "Unknown", "mate"))

            # Parse slot_key variants:
            #   "componentOneGeometry::planeOne" — geometry container → face attr
            #   "componentOneGeometry::self"     — geometry container IS the face
            #   "defn::entityOne"                — direct property on the definition
            _sk_parts      = slot_key.split("::", 1)
            our_geom_name  = _sk_parts[0] if len(_sk_parts) > 1 else "componentOneGeometry"
            face_attr_name = _sk_parts[1] if len(_sk_parts) > 1 else _sk_parts[0]
            # Refine Centered sub-type label so flip-button grouping logic triggers.
            if kind == "centered" and our_geom_name != "defn":
                if face_attr_name == "planeOne":
                    type_name = "2 Faces-2 Faces (1/2)"
                elif face_attr_name == "planeTwo":
                    type_name = "2 Faces-2 Faces (2/2)"
                else:
                    type_name = "Plane-2 Faces"

            if our_geom_name == "defn":
                # Direct property on definition (Tangent entityOne / entityTwo).
                our_geom   = None
                other_geom = None
                our_face   = getattr(defn, face_attr_name, None)
                # Identify the other-side entity for naming.
                _other_da  = "entityTwo" if face_attr_name == "entityOne" else "entityOne"
                _other_ent = getattr(defn, _other_da, None)
            else:
                other_geom_name = ("componentTwoGeometry" if our_geom_name == "componentOneGeometry"
                                   else "componentOneGeometry")
                our_geom   = getattr(defn, our_geom_name, None)
                other_geom = getattr(defn, other_geom_name, None)
                _other_ent = None
                if our_geom is None:
                    continue
                if face_attr_name == "self":
                    our_face = our_geom          # geometry IS the face entity
                else:
                    our_face = getattr(our_geom, face_attr_name, None)

            # Parent set name for grouping in the browser tree.
            try:
                group_name = ac.parentAssemblyConstraintSet.name
            except Exception:
                group_name = ac.name

            # Other-side occurrence name, occ, and centre point.
            other_name = "other"
            other_pt   = None
            other_key  = "planar"
            other_occ  = None
            # For direct defn entities, look up the other-side entity directly.
            if _other_ent is not None:
                try:
                    ctx = _other_ent.assemblyContext
                    if ctx is not None:
                        other_occ  = ctx
                        other_name = ctx.name
                except Exception:
                    pass
                try:
                    if isinstance(_other_ent, adsk.fusion.BRepFace):
                        other_pt  = _face_centroid(_other_ent)
                        other_key = "planar"
                    elif isinstance(_other_ent, adsk.fusion.BRepEdge):
                        other_pt  = _edge_ref_point(_other_ent)
                        other_key = "edge"
                except Exception:
                    pass
            if other_geom is not None:
                # Try matching slot first, then fall back to common attrs.
                for _fa in (face_attr_name, "planeOne", "entityOne", "face", "entity"):
                    _face = getattr(other_geom, _fa, None)
                    if _face is None:
                        continue
                    try:
                        ctx = _face.assemblyContext
                        if ctx is not None:
                            other_occ  = ctx
                            other_name = ctx.name
                    except Exception:
                        pass
                    try:
                        if isinstance(_face, adsk.fusion.BRepFace):
                            other_pt  = _face_centroid(_face)
                            other_key = "planar"
                        elif isinstance(_face, adsk.fusion.BRepEdge):
                            other_pt  = _edge_ref_point(_face)
                            other_key = "edge"
                    except Exception:
                        pass
                    break

            # Our-side body-local centroid for highlight.
            local_ctr = None
            ctr_key   = "planar"
            _inv = orig_occ.transform.copy()
            _inv.invert()
            if our_face is not None:
                try:
                    if isinstance(our_face, adsk.fusion.BRepFace):
                        _w = _face_centroid(our_face)
                        ctr_key = "planar"
                    elif isinstance(our_face, adsk.fusion.BRepEdge):
                        _w = _edge_ref_point(our_face)
                        ctr_key = "edge"
                    else:
                        _w = None
                        try:
                            _cp_c = adsk.fusion.ConstructionPlane.cast(our_face)
                            if _cp_c is not None:
                                _cp_geom = _cp_c.geometry
                                if _cp_geom is not None:
                                    _w = _cp_geom.origin
                                    ctr_key = "construction_plane"
                        except Exception:
                            pass
                    if _w is not None:
                        local_ctr = adsk.core.Point3D.create(_w.x, _w.y, _w.z)
                        local_ctr.transformBy(_inv)
                except Exception:
                    pass

            is_flipped = False
            try:
                is_flipped = defn.isFlipped
            except Exception:
                pass

            angle_val, angle_ref = 0.0, None
            if kind == "angle":
                try:
                    angle_val = defn.angle.value
                except Exception:
                    pass
                try:
                    angle_ref = defn.angleReferenceEntity
                except Exception:
                    pass

            rel_cache = {
                "sub_ac":            ac,
                "angle_val":         angle_val,
                "angle_ref":         angle_ref,
                "other_occ":         other_occ,
                "other_pt":          other_pt,
                "other_key":         other_key,
                "is_mate":           kind == "mate",
                "offset_val":        0.0,
                "is_flipped":        is_flipped,
                "skip_api":          True,
                "constraint_kind":   kind,
                "orig_world_normal": None,
                "our_geom_name":     our_geom_name,
                "face_attr_name":    face_attr_name,
            }
            # rel_key = slot_key (unique per face slot within this ac)
            rel_key        = slot_key
            _slot_label    = face_attr_name
            label          = f"{group_name} [{ac.name}:{type_name}:{_slot_label}]  →  {other_name}"
            # item[7] = group_name for _build_joint_data grouping
            items.append((ac, rel_key, label, local_ctr, ctr_key, type_name, rel_cache, group_name))
        except Exception:
            pass
    _mapping["all_items"] = items
    _mapping["done"]      = {}  # token → (source_pt, geom_key, side, label, pick_transform)


def _item_token(item) -> str:
    """Return the done-dict key for an all_items entry.

    Joints use the joint entityToken directly.
    Constraint relationship rows use a synthetic key "{ac_token_or_name}::{rel_key}".
    """
    entity, side = item[0], item[1]
    if isinstance(entity, adsk.fusion.AssemblyConstraint):
        # all_items holds a strong reference to entity, so id() is stable.
        return f"ac_{id(entity)}::{side}"
    return entity.entityToken


def _build_joint_data() -> list:
    """Return serialisable list for the HTML palette.

    Joints emit a flat {kind:"joint"} entry.
    Assembly constraints are grouped: one {kind:"constraint_group"} per constraint
    feature, with child {kind:"rel"} entries in its "items" list.
    """
    all_items = _mapping.get("all_items", [])
    done      = _mapping.get("done", {})
    result    = []
    group_idx: dict    = {}  # ac_name → index in result
    group_child_ctr: dict = {}  # ac_name → global child counter
    group_sg_idx: dict    = {}  # ac_name → dict of (sub_ac_name, type_name) → idx in grp["items"]

    for item in all_items:
        entity, side, label = item[0], item[1], item[2]
        tok     = _item_token(item)
        mapped  = tok in done
        mapped_geom = done[tok][1] if mapped else ""

        if isinstance(entity, adsk.fusion.AssemblyConstraint):
            # item[7] = parent constraint-set name; entity.name = sub-constraint name
            ac_name       = item[7] if len(item) > 7 else entity.name
            sub_ac_name   = entity.name
            rel_type_name = item[5] if len(item) > 5 else "Reference"
            parts      = label.split("  →  ")
            other_name = parts[1] if len(parts) > 1 else ""
            if ac_name not in group_idx:
                group_idx[ac_name]      = len(result)
                group_child_ctr[ac_name] = 0
                group_sg_idx[ac_name]   = {}
                result.append({
                    "kind":  "constraint_group",
                    "name":  ac_name,
                    "items": [],
                })
            grp    = result[group_idx[ac_name]]
            sg_map = group_sg_idx[ac_name]
            sub_key = sub_ac_name
            if sub_key not in sg_map:
                sg_map[sub_key] = len(grp["items"])
                grp["items"].append({
                    "kind":  "sub_group",
                    "name":  sub_ac_name,
                    "items": [],
                })
            sg      = grp["items"][sg_map[sub_key]]
            group_child_ctr[ac_name] += 1
            child_n = group_child_ctr[ac_name]
            done_e  = done.get(tok, ())
            flip_ov = bool(done_e[6]) if len(done_e) > 6 and done_e[6] else False
            sg["items"].append({
                "kind":          "rel",
                "token":         tok,
                "name":          f"{child_n}. {rel_type_name}",
                "rel_type":      rel_type_name,
                "type":          "constrain",
                "other":         other_name,
                "mapped":        mapped,
                "mapped_geom":   mapped_geom,
                "flip_override": flip_ov,
            })
        else:
            geom      = entity.geometryOrOriginOne if side == "one" else entity.geometryOrOriginTwo
            gtype_str = "?"
            try:
                gtype = geom.geometryType
                JGT   = adsk.fusion.JointGeometryTypes
                if gtype == JGT.JointBRepEdgeGeometry:
                    gtype_str = "edge"
                elif gtype == JGT.JointPlanarBRepFaceGeometry:
                    gtype_str = "planar"
                elif gtype == JGT.JointNonPlanarBRepFaceGeometry:
                    gtype_str = "nonplanar"
            except Exception:
                pass
            parts      = label.split("  →  ")
            other_name = parts[1] if len(parts) > 1 else ""
            _jt_is_flipped   = False
            _jt_is_x_flipped = False
            try:
                _jt_is_flipped = entity.isFlipped
            except Exception:
                pass
            try:
                _jt_is_x_flipped = entity.isXAxisAlignmentFlipped
            except Exception:
                pass
            done_e_jt    = done.get(tok, ())
            _jt_flip_z_ov = bool(done_e_jt[6]) if len(done_e_jt) > 6 and done_e_jt[6] else False
            _jt_flip_x_ov = bool(done_e_jt[7]) if len(done_e_jt) > 7 and done_e_jt[7] else False
            result.append({
                "kind":          "joint",
                "token":         tok,
                "name":          entity.name,
                "type":          gtype_str,
                "other":         other_name,
                "mapped":        mapped,
                "mapped_geom":   mapped_geom,
                "is_flipped":    _jt_is_flipped,
                "is_x_flipped":  _jt_is_x_flipped,
                "flip_z_override": _jt_flip_z_ov,
                "flip_x_override": _jt_flip_x_ov,
            })

    # Post-process: add flip metadata to each sub_group.
    # Every sub_group gets one flip button covering all its child rows.
    for grp in result:
        if grp.get("kind") != "constraint_group":
            continue
        for sg in grp.get("items", []):
            if sg.get("kind") != "sub_group":
                continue
            flip_toks = [r["token"] for r in sg.get("items", [])]
            sg["flip_tokens"] = flip_toks
            sg["flip_active"] = any(
                bool(done[t][6]) if done.get(t) and len(done[t]) > 6 and done[t][6] else False
                for t in flip_toks
            )

    return result


# ---------------------------------------------------------------------------
# Palette helpers
# ---------------------------------------------------------------------------

def _send_to_palette(action: str, data: dict) -> None:
    global _palette
    # _palette can be None if the closed event fired during a page reload
    # (Fusion sometimes fires closed/open around an in-place reload on restart).
    # Recover by looking the palette up — it's still visible in the UI.
    if _palette is None:
        try:
            _palette = (adsk.core.Application.get()
                        .userInterface.palettes.itemById(PALETTE_ID))
        except Exception:
            pass
    if _palette is not None:
        try:
            _palette.sendInfoToHTML(action, json.dumps(data))
        except Exception:
            pass


def _highlight_active_joint(token: str) -> bool:
    """Highlight the face/edge on orig_occ for the given joint or constraint token."""
    app      = adsk.core.Application.get()
    ui       = app.userInterface
    orig_occ = _mapping.get("orig_occ")
    if orig_occ is None:
        return False
    all_items = _mapping.get("all_items", [])

    found_item = next((item for item in all_items if _item_token(item) == token), None)
    if found_item is None:
        return False
    item_entity, side = found_item[0], found_item[1]

    if isinstance(item_entity, adsk.fusion.AssemblyConstraint):
        # Use body-local centroid captured at init time — no rollTo needed
        local_ctr = found_item[3] if len(found_item) > 3 else None
        ctr_key   = found_item[4] if len(found_item) > 4 else "planar"
        if local_ctr is None:
            return False
        if ctr_key == "no_preview":
            ui.activeSelections.clear()
            return True

        try:
            world_ctr = adsk.core.Point3D.create(local_ctr.x, local_ctr.y, local_ctr.z)
            world_ctr.transformBy(orig_occ.transform)
            if ctr_key == "edge":
                entity = _nearest_edge_to_point(world_ctr, orig_occ)
            elif ctr_key == "construction_plane":
                # component.constructionPlanes objects are component-definition level;
                # activeSelections.add needs assembly-context. Extract it from the
                # relationship directly — its handle IS in assembly context.
                entity = None
                try:
                    ri_s, es = side.split("::", 1)
                    if es.endswith(":b"):
                        es = es[:-2]
                    rel_raw = item_entity.geometricRelationships.item(int(ri_s))
                    raw_cp = rel_raw.entityOne if es == "one" else rel_raw.entityTwo
                    if isinstance(raw_cp, adsk.fusion.ConstructionPlane):
                        entity = raw_cp
                except Exception:
                    pass
                if entity is None:
                    entity = _nearest_construction_plane_to_point(world_ctr, orig_occ)
            else:
                entity, _ = _nearest_face_to_point(world_ctr, orig_occ)
            ui.activeSelections.clear()
            if entity is not None:
                ui.activeSelections.add(entity)
            return True
        except Exception:
            pass
        return False

    # It's a Joint
    geom = item_entity.geometryOrOriginOne if side == "one" else item_entity.geometryOrOriginTwo
    if isinstance(geom, adsk.fusion.JointOrigin):
        try:
            geom = geom.geometry
        except Exception:
            pass
    origin = _geom_origin(geom)
    JGT    = adsk.fusion.JointGeometryTypes
    try:
        gtype = geom.geometryType
    except Exception:
        gtype = None
    entity = None
    if gtype == JGT.JointBRepEdgeGeometry:
        entity = _nearest_edge_to_point(origin, orig_occ)
    elif origin:
        entity, _ = _nearest_face_to_point(origin, orig_occ)
    try:
        ui.activeSelections.clear()
        if entity is not None:
            ui.activeSelections.add(entity)
            return True
    except Exception:
        pass
    return False


def _push_data_to_palette() -> None:
    """Send the current mapping data to the palette (idempotent)."""
    orig_name = repl_name = ""
    try:
        orig_name = _mapping.get("orig_occ").name
        repl_name = _mapping.get("repl_occ").name
    except Exception:
        pass
    refs = _mapping.get("refs", {})
    auto = (len(refs.get("as_built_joints", [])) +
            len(refs.get("rigid_groups",    [])) +
            len(refs.get("contact_sets",    [])))
    try:
        joints = _build_joint_data()
    except Exception:
        joints = []
    others, nested = 0, 0
    try:
        _des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
        _o, nested = _other_instances(_mapping.get("orig_occ"), _des)
        others = len(_o)
    except Exception:
        pass
    data = {
        "orig":   orig_name,
        "repl":   repl_name,
        "auto":   auto,
        "joints": joints,
        "others": others,
        "nested": nested,
    }
    # Write sidecar JSON so JS can fetch it on page load (belt-and-suspenders
    # for cases where sendInfoToHTML doesn't reach JS after Fusion restart).
    try:
        sidecar = os.path.join(os.path.dirname(__file__),
                               "resources", "supplant", "supplant_data.json")
        with open(sidecar, "w", encoding="utf-8") as _f:
            json.dump(data, _f)
    except Exception:
        pass
    _send_to_palette("data", data)


def _open_palette() -> None:
    global _palette, _ph
    app      = adsk.core.Application.get()
    ui       = app.userInterface
    palettes = ui.palettes
    _palette = palettes.itemById(PALETTE_ID)
    if _palette is None:
        html_path = os.path.join(
            os.path.dirname(__file__), "resources", "Supplant", "index.html")
        html_url  = pathlib.Path(html_path).as_uri()  # file:///C:/... or file:///Users/... (spaces encoded)
        _palette  = palettes.add(
            PALETTE_ID, PALETTE_TITLE, html_url,
            True, True, True, 320, 440, True)
        _ph = _PaletteHTMLHandler()
        _palette.incomingFromHTML.add(_ph)
        _retained.append(_ph)
        pc = _PaletteClosedHandler()
        _palette.closed.add(pc)
        _retained.append(pc)
    else:
        _palette.isVisible = True
        # Palette was restored by Fusion across a restart: the page reloads but
        # the previous session's Python handler is gone. Re-attach so we receive
        # the JS 'ready' event and can re-send data once the page finishes loading.
        if _ph is None:
            _ph = _PaletteHTMLHandler()
            _palette.incomingFromHTML.add(_ph)
            _retained.append(_ph)
            pc = _PaletteClosedHandler()      # closing must still roll the preview back
            _palette.closed.add(pc)
            _retained.append(pc)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def _read_version() -> str:
    try:
        with open(os.path.join(os.path.dirname(__file__), "Supplant.manifest")) as f:
            return json.load(f).get("version", "?")
    except Exception:
        return "?"


def _res_folder() -> str:
    return os.path.join(os.path.dirname(__file__), "resources", "Supplant")


def register(ui, panel, handlers: list) -> None:
    ver = _read_version()

    # Setup command (button in Assemble panel)
    cmd_def = ui.commandDefinitions.itemById(COMMAND_SETUP_ID)
    if cmd_def is None:
        cmd_def = ui.commandDefinitions.addButtonDefinition(
            COMMAND_SETUP_ID, "Supplant",
            "Replace a component while manually redirecting all joint references.",
            _res_folder())
    h = _SetupCreatedHandler()
    cmd_def.commandCreated.add(h)
    handlers.append(h)
    _retained.append(h)
    ctrl = panel.controls.itemById(COMMAND_SETUP_ID)
    if ctrl is None:
        bi   = panel.controls.itemById(BATCHINSERT_ID)
        ctrl = panel.controls.addCommand(cmd_def, BATCHINSERT_ID, False) if bi \
               else panel.controls.addCommand(cmd_def)
    ctrl.isVisible = True


def unregister(ui, panel) -> None:
    global _palette, _ph, _run_handler
    _ph  = None
    _run_handler = None
    try:
        rd = ui.commandDefinitions.itemById(COMMAND_RUN_ID)
        if rd:
            rd.deleteMe()
    except Exception:
        pass
    ctrl = panel.controls.itemById(COMMAND_SETUP_ID)
    if ctrl:
        ctrl.deleteMe()
    cd = ui.commandDefinitions.itemById(COMMAND_SETUP_ID)
    if cd:
        cd.deleteMe()
    if _palette is not None:
        try:
            _palette.deleteMe()
        except Exception:
            pass
        _palette = None
    _retained.clear()


# ---------------------------------------------------------------------------
# Setup command handlers
# ---------------------------------------------------------------------------

class _SetupCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            cmd    = args.command
            inputs = cmd.commandInputs

            orig_sel = inputs.addSelectionInput(
                INPUT_ORIGINAL, "Original", "Component to replace")
            orig_sel.addSelectionFilter(adsk.core.SelectionFilters.Occurrences)
            orig_sel.setSelectionLimits(1, 1)

            repl_sel = inputs.addSelectionInput(
                INPUT_REPLACEMENT, "Replacement",
                "Replacement (must already be in the assembly)")
            repl_sel.addSelectionFilter(adsk.core.SelectionFilters.Occurrences)
            repl_sel.setSelectionLimits(1, 1)

            vh = _SetupValidateHandler()
            cmd.validateInputs.add(vh)
            _retained.append(vh)

            xh = _SetupExecuteHandler()
            cmd.execute.add(xh)
            _retained.append(xh)
        except Exception:
            adsk.core.Application.get().userInterface.messageBox(
                traceback.format_exc(), "Supplant startup error")


class _SetupValidateHandler(adsk.core.ValidateInputsEventHandler):
    def notify(self, args):
        try:
            inputs  = args.inputs
            orig_in = inputs.itemById(INPUT_ORIGINAL)
            repl_in = inputs.itemById(INPUT_REPLACEMENT)
            if orig_in.selectionCount == 0 or repl_in.selectionCount == 0:
                args.areInputsValid = False
                return
            args.areInputsValid = not _same_occurrence(
                orig_in.selection(0).entity, repl_in.selection(0).entity)
        except Exception:
            args.areInputsValid = False


class _SetupExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            inputs   = args.command.commandInputs
            orig_occ = inputs.itemById(INPUT_ORIGINAL).selection(0).entity
            repl_occ = inputs.itemById(INPUT_REPLACEMENT).selection(0).entity
            design   = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
            # A previous session left open without executing: undo its preview first.
            if _mapping.get("repl_occ") is not None and not _mapping.get("executed"):
                _reset_preview()
            refs     = _collect_references(orig_occ, design)
            _init_mapping(orig_occ, repl_occ, refs)
            _open_palette()
            # Proactively push data in case the palette was already open
            # and its 'ready' event won't fire again.
            _push_data_to_palette()
        except Exception:
            adsk.core.Application.get().userInterface.messageBox(
                traceback.format_exc(), "Supplant execute error")


# ---------------------------------------------------------------------------
# Palette event handlers
# ---------------------------------------------------------------------------

class _PaletteHTMLHandler(adsk.core.HTMLEventHandler):
    def notify(self, args):
        try:
            action = args.action
            data   = {}
            try:
                data = json.loads(args.data or "{}")
            except Exception:
                pass

            if action == "ready":
                _push_data_to_palette()

            elif _mapping.get("selecting"):
                return  # a viewport pick is in progress; Esc ends it

            elif action == "set_active_joint":
                if not _highlight_active_joint(data.get("token", "")):
                    _send_to_palette("highlight_error", {})

            elif action == "start_pick":
                _run_pick(data.get("token", ""))

            elif action == "toggle_flip":
                token     = data.get("token", "")
                old_entry = _mapping.get("done", {}).get(token)
                if old_entry is not None:
                    entry_list = list(old_entry)
                    while len(entry_list) < 7:
                        entry_list.append(None)
                    entry_list[6] = not bool(entry_list[6])
                    _mapping["done"][token] = tuple(entry_list)
                    flipped = bool(entry_list[6])
                    _build_preview()
                    _send_to_palette("flip_toggled", {"token": token, "flipped": flipped})

            elif action == "toggle_flip_x":
                token     = data.get("token", "")
                old_entry = _mapping.get("done", {}).get(token)
                if old_entry is not None:
                    entry_list = list(old_entry)
                    while len(entry_list) < 8:
                        entry_list.append(None)
                    entry_list[7] = not bool(entry_list[7])
                    _mapping["done"][token] = tuple(entry_list)
                    flipped_x = bool(entry_list[7])
                    _send_to_palette("flip_x_toggled", {"token": token, "flipped": flipped_x})

            elif action == "toggle_midplane_flip":
                tokens   = data.get("tokens", [])
                done_map = _mapping.get("done", {})
                # Determine new state from first available token
                first_e  = next((done_map[t] for t in tokens if t in done_map), None)
                if first_e is not None:
                    new_flip = not bool(first_e[6] if len(first_e) > 6 else False)
                    for tok in tokens:
                        entry = done_map.get(tok)
                        if entry is None:
                            continue
                        el = list(entry)
                        while len(el) < 7:
                            el.append(None)
                        el[6] = new_flip
                        done_map[tok] = tuple(el)
                    # Preview only once all midplane picks are done
                    all_items = _mapping.get("all_items", [])
                    group_toks = set()
                    # Collect all tokens belonging to the same constraint group
                    ac_toks_in_flip = set()
                    for tok in tokens:
                        parts = tok.rsplit("::", 2)
                        if len(parts) >= 2:
                            ac_toks_in_flip.add(parts[0])
                    for item in all_items:
                        if not isinstance(item[0], adsk.fusion.AssemblyConstraint):
                            continue
                        t = _item_token(item)
                        if any(t.startswith(a + "::") for a in ac_toks_in_flip):
                            group_toks.add(t)
                    if group_toks and all(t in done_map for t in group_toks):
                        _build_preview()
                    _send_to_palette("midplane_flip_toggled",
                                     {"tokens": tokens, "flipped": new_flip})

            elif action == "set_preview":
                enabled = bool(data.get("enabled", True))
                _mapping["preview_enabled"] = enabled
                if not enabled:
                    try:
                        _app  = adsk.core.Application.get()
                        _des  = adsk.fusion.Design.cast(_app.activeProduct)
                        _comp = _des.rootComponent
                        _delete_preview_constraints(_comp)
                        _repl   = _mapping.get("repl_occ")
                        _orig_t = _mapping.get("repl_occ_original_transform")
                        if _repl is not None and _orig_t is not None:
                            _repl.transform = _orig_t.copy()
                        _app.activeViewport.refresh()
                    except Exception:
                        pass
                else:
                    _build_preview()
                _send_to_palette("preview_toggled", {"enabled": enabled})

            elif action in ("clear_pick", "clear_all"):
                done = _mapping.get("done", {})
                if action == "clear_all":
                    done.clear()
                else:
                    done.pop(data.get("token", ""), None)
                _reset_preview()
                _build_preview()
                _push_data_to_palette()

            elif action == "execute":
                _mapping["all_instances"] = bool(data.get("all"))
                # Preview constraints go first, outside the undo step, so Undo can't bring them back.
                try:
                    _delete_preview_constraints()
                except Exception:
                    pass
                _run_as_command(_execute_supplant)

        except Exception:
            pass


def _execute_supplant() -> None:
    try:
        app      = adsk.core.Application.get()
        design   = adsk.fusion.Design.cast(app.activeProduct)
        orig_occ = _mapping.get("orig_occ")
        repl_occ = _mapping.get("repl_occ")
        do_all   = bool(_mapping.get("all_instances"))
        names    = relation_names(design.rootComponent)
        others, template, t_orig1 = [], [], None
        if do_all:
            others = [o.entityToken for o in _other_instances(orig_occ, design)[0]]
            template = _template(orig_occ)
            t_orig1 = orig_occ.transform2.copy()
        report   = _do_supplant(orig_occ, repl_occ, design)
        _mapping["executed"] = True     # closing the window must not roll this back
        if do_all and others:
            n, notes = _swap_others(design, others, template, t_orig1, repl_occ)
            _mapping["executed"] = True
            report += f"\n\nOther instances: {n} of {len(others)} swapped."
            if notes:
                report += "\n" + "\n".join("  " + x for x in notes)
        restore_names(design.rootComponent, names)
        app.userInterface.messageBox(report, "Supplant")
        _send_to_palette("execute_result", {"report": report})
    except Exception as exc:
        msg = traceback.format_exc()
        adsk.core.Application.get().userInterface.messageBox(msg, "Supplant error")
        _send_to_palette("execute_result", {"report": f"Error: {exc}"})


# The replacement runs inside a dialog-less command: Fusion groups everything done in a
# command's execute into ONE undo step.
COMMAND_RUN_ID = "SupplantRunCmd"
_run_pending: dict = {}
_run_handler = None


class _RunCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            h = _RunExecuteHandler()
            args.command.execute.add(h)
            _retained.append(h)
        except Exception:
            adsk.core.Application.get().userInterface.messageBox(traceback.format_exc(), "Supplant error")


class _RunExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        fn = _run_pending.pop("fn", None)
        if fn is not None:
            fn()


def _run_as_command(fn) -> None:
    global _run_handler
    ui = adsk.core.Application.get().userInterface
    cd = ui.commandDefinitions.itemById(COMMAND_RUN_ID)
    if cd is not None and _run_handler is None:     # left over from before a reload
        try:
            cd.deleteMe()
        except Exception:
            pass
        cd = None
    if cd is None:
        cd = ui.commandDefinitions.addButtonDefinition(COMMAND_RUN_ID, "Supplant", "Supplant replacement")
        _run_handler = _RunCreatedHandler()
        cd.commandCreated.add(_run_handler)
        _retained.append(_run_handler)
    _run_pending["fn"] = fn
    cd.execute()


def _reset_preview() -> None:
    """Remove the preview constraints and put the replacement back where it was."""
    try:
        _delete_preview_constraints()
    except Exception:
        pass
    try:
        repl   = _mapping.get("repl_occ")
        orig_t = _mapping.get("repl_occ_original_transform")
        if repl is not None and orig_t is not None:
            repl.transform = orig_t.copy()
    except Exception:
        pass
    try:
        adsk.core.Application.get().activeViewport.refresh()
    except Exception:
        pass


class _PaletteClosedHandler(adsk.core.UserInterfaceGeneralEventHandler):
    def notify(self, args):
        global _palette
        _palette = None
        try:
            adsk.core.Application.get().userInterface.activeSelections.clear()
        except Exception:
            pass
        # Closed without executing: undo everything the preview did.
        if _mapping.get("repl_occ") is not None and not _mapping.get("executed"):
            _reset_preview()
        _mapping.clear()


# ---------------------------------------------------------------------------
# Viewport picking
# ---------------------------------------------------------------------------
# ui.selectEntity prompts at the cursor with no command dialog. Esc raises, which ends the pick.

_PICK_FILTER = ("Faces,Edges,Vertices,SketchPoints,ConstructionPlanes,"
                "ConstructionLines,ConstructionPoints,JointOrigins")


def _run_pick(token: str) -> None:
    ui       = adsk.core.Application.get().userInterface
    repl_occ = _mapping.get("repl_occ")
    hint     = repl_occ.name if repl_occ else "the replacement"
    _mapping["picking_token"] = token
    _mapping["selecting"]     = True
    try:
        while True:
            try:
                ui.activeSelections.clear()
            except Exception:
                pass
            try:
                sel = ui.selectEntity(f"Pick the matching face or edge on '{hint}'  (Esc to cancel)",
                                      _PICK_FILTER)
            except Exception:
                sel = None
            entity = sel.entity if sel is not None else None
            if entity is None:
                _mapping["picking_token"] = None
                _send_to_palette("pick_cancel", {})
                return
            if _entity_in_occurrence(entity, repl_occ):
                _store_pick(token, entity)
                return
    finally:
        _mapping["selecting"] = False
        try:
            ui.activeSelections.clear()
        except Exception:
            pass


def _store_pick(token: str, entity) -> None:
    try:
        ent, key = _entity_key(entity)
        if ent is None:
            _send_to_palette("pick_error", {"message": "Unsupported geometry type."})
            return

        # Store a stable Point3D rather than the entity object itself —
        # entity references are invalidated when the design is regenerated
        # (e.g. after addExistingComponent in _do_supplant step 1).
        source_pt = _entity_ref_point(ent, key)
        if source_pt is None:
            _send_to_palette("pick_error", {"message": "Could not get geometry reference point."})
            return

        all_items = _mapping.get("all_items", [])
        entry = next((item for item in all_items if _item_token(item) == token), None)
        if entry is None:
            _send_to_palette("pick_error", {"message": "Joint not found."})
            return

        joint, side, label = entry[0], entry[1], entry[2]
        # Also capture the supplanter's world transform at pick time so that
        # _do_supplant can convert source_pt through local space when the
        # supplanter moves in the timeline (changing its world position).
        pick_transform = None
        try:
            repl_occ = _mapping.get("repl_occ")
            if repl_occ is not None:
                pick_transform = repl_occ.transform.copy()
        except Exception:
            pass
        # Capture face normal in world space at pick time for later flip correction.
        pick_normal = None
        try:
            if key != "edge" and pick_transform is not None:
                g = ent.geometry
                if isinstance(g, adsk.core.Plane):
                    pick_normal = _rotate_by_transform(g.normal, pick_transform)
        except Exception:
            pass
        _mapping["done"][token]   = (source_pt, key, side, label, pick_transform, pick_normal)
        _mapping["picking_token"] = None
        _build_preview()

        _send_to_palette("pick_result", {"token": token, "geom": key})
        _push_data_to_palette()
    except Exception as exc:
        _mapping["picking_token"] = None
        _send_to_palette("pick_error", {"message": str(exc)})


# ---------------------------------------------------------------------------
# Utility / geometry helpers
# ---------------------------------------------------------------------------

def _tl_index_of(tl, obj) -> int:
    """Find timeline index of obj by iterating (occ.timelineObject.index fails for external occs)."""
    if obj is None:
        return -1
    try:
        tok = obj.entityToken
    except Exception:
        return -1
    for i in range(tl.count):
        try:
            ent = tl.item(i).entity
            if ent is not None and ent.entityToken == tok:
                return i
        except Exception:
            pass
    # A nested occurrence (e.g. "WINtec08:1+WINtec0808-2:1") has no item in the
    # design timeline; it arrives with its top-level parent, so use that one's index.
    top = _top_level_occurrence(obj)
    if top is not None and top is not obj:
        try:
            if top.entityToken != tok:
                return _tl_index_of(tl, top)
        except Exception:
            pass
    return -1


def _top_level_occurrence(occ):
    """The root-level occurrence that contains occ (occ itself if already top-level)."""
    try:
        if occ is None or "+" not in occ.fullPathName:
            return occ
        first = occ.fullPathName.split("+")[0]
        root = adsk.fusion.Design.cast(
            adsk.core.Application.get().activeProduct).rootComponent
        for t in root.occurrences:
            if t.fullPathName == first:
                return t
    except Exception:
        pass
    return occ


def _pt_via_local(source_pt, pick_transform, current_transform):
    """Convert source_pt (world at pick time) through local space to current world space.

    When the supplanter moves in the timeline its world position changes, making
    the original pick-time world coordinates useless for face lookup.  Reversing
    to local space and re-projecting with the current transform gives coordinates
    that match the face centroids that _nearest_face_to_point iterates over.
    Falls back to the raw source_pt when transforms are unavailable.
    """
    if source_pt is None:
        return None
    if pick_transform is None or current_transform is None:
        return source_pt
    try:
        inv = pick_transform.copy()
        inv.invert()
        local_pt = adsk.core.Point3D.create(source_pt.x, source_pt.y, source_pt.z)
        local_pt.transformBy(inv)
        world_pt = adsk.core.Point3D.create(local_pt.x, local_pt.y, local_pt.z)
        world_pt.transformBy(current_transform)
        return world_pt
    except Exception:
        return source_pt


def _same_occurrence(a, b) -> bool:
    try:
        return a is not None and b is not None and a.entityToken == b.entityToken
    except Exception:
        return False


def _occ_within(a, occ) -> bool:
    """True if occurrence a is occ itself or nested anywhere inside it."""
    if _same_occurrence(a, occ):
        return True
    try:
        return a is not None and occ is not None and \
            a.fullPathName.startswith(occ.fullPathName + "+")
    except Exception:
        return False


def _entity_in_occurrence(entity, occ) -> bool:
    """True if entity belongs to occ or to a sub-component nested inside it."""
    try:
        body = entity.body
        for i in range(occ.bRepBodies.count):
            if occ.bRepBodies.item(i).entityToken == body.entityToken:
                return True
    except Exception:
        pass
    # Faces/edges of nested bodies, construction planes, axes, points, joint
    # origins, sketch entities: assemblyContext returns the containing occurrence.
    try:
        if _occ_within(entity.assemblyContext, occ):
            return True
    except Exception:
        pass
    try:
        if _occ_within(entity.body.assemblyContext, occ):
            return True
    except Exception:
        pass
    return False


def _entity_key(entity) -> tuple:
    try:
        if isinstance(entity, adsk.fusion.BRepFace):
            cls = type(entity.geometry).__name__
            return entity, ("planar" if cls == "Plane"
                            else "cylinder" if cls == "Cylinder"
                            else "nonplanar")
        if isinstance(entity, adsk.fusion.BRepEdge):
            return entity, "edge"
        if isinstance(entity, adsk.fusion.ConstructionPlane):
            return entity, "construction_plane"
        if isinstance(entity, adsk.fusion.ConstructionAxis):
            return entity, "construction_axis"
        if isinstance(entity, adsk.fusion.ConstructionPoint):
            return entity, "construction_point"
        if isinstance(entity, adsk.fusion.JointOrigin):
            return entity, "joint_origin"
        if isinstance(entity, adsk.fusion.SketchPoint):
            return entity, "sketch_point"
        if isinstance(entity, adsk.fusion.BRepVertex):
            return entity, "vertex"
    except Exception:
        pass
    return None, None


def _entity_ref_point(entity, geom_key: str) -> Optional[adsk.core.Point3D]:
    """Return a stable world-space reference point for any supported entity type."""
    try:
        if geom_key == "edge":
            return _edge_ref_point(entity)
        if geom_key == "construction_plane":
            # Use origin+normal so co-origined planes are distinguishable.
            _cpg = entity.geometry
            _n   = _cpg.normal
            _o   = _cpg.origin
            return adsk.core.Point3D.create(_o.x + _n.x, _o.y + _n.y, _o.z + _n.z)
        if geom_key in ("construction_axis", "construction_point", "joint_origin"):
            return entity.geometry.origin
        if geom_key == "sketch_point":
            g = entity.geometry
            return adsk.core.Point3D.create(g.x, g.y, g.z)
        if geom_key == "vertex":
            return entity.geometry
        return _face_centroid(entity)
    except Exception:
        return None


def _nearest_construction_plane_to_point(
        pt: adsk.core.Point3D, occ
) -> Optional[adsk.fusion.ConstructionPlane]:
    """Return the CP on occ whose representative point (origin+normal) is closest to pt.

    Using origin+normal rather than origin alone ensures the three XY/XZ/YZ origin
    planes — which all share the same origin (0,0,0) in component space — are
    distinguishable from each other.
    """
    best, best_d = None, 1e18
    try:
        planes = occ.component.constructionPlanes
        tf = occ.transform
        for i in range(planes.count):
            cp = planes.item(i)
            try:
                g = cp.geometry
                o = g.origin
                n = g.normal
                rep_local = adsk.core.Point3D.create(o.x + n.x, o.y + n.y, o.z + n.z)
                rep_world = adsk.core.Point3D.create(rep_local.x, rep_local.y, rep_local.z)
                rep_world.transformBy(tf)
                d = pt.distanceTo(rep_world)
                if d < best_d:
                    best_d = d
                    best = cp
            except Exception:
                pass
        # Also check origin planes — not in constructionPlanes collection but selectable
        for _attr in ("xYConstructionPlane", "xZConstructionPlane", "yZConstructionPlane"):
            try:
                cp = getattr(occ.component, _attr)
                g = cp.geometry
                o = g.origin
                n = g.normal
                rep_local = adsk.core.Point3D.create(o.x + n.x, o.y + n.y, o.z + n.z)
                rep_world = adsk.core.Point3D.create(rep_local.x, rep_local.y, rep_local.z)
                rep_world.transformBy(tf)
                d = pt.distanceTo(rep_world)
                if d < best_d:
                    best_d = d
                    best = cp
            except Exception:
                pass
    except Exception:
        pass
    if best is not None and occ is not None:
        try:
            return best.createForAssemblyContext(occ)
        except Exception:
            pass
    return best


def _primary_body(occ):
    try:
        if occ.bRepBodies.count > 0:
            return occ.bRepBodies.item(0)
    except Exception:
        pass
    return None


def _occ_bodies(occ) -> list:
    """Visible solid bodies of occ, including those in nested sub-components."""
    out = []
    try:
        for b in occ.bRepBodies:
            if b.isVisible:
                out.append(b)
        for child in occ.childOccurrences:
            out.extend(_occ_bodies(child))
    except Exception:
        pass
    if not out:
        try:
            out = [b for b in occ.bRepBodies]
        except Exception:
            pass
    return out


def _rotate_by_transform(vec, t) -> Optional[adsk.core.Vector3D]:
    """Return vec rotated by the rotation component of transform matrix t."""
    try:
        p0 = adsk.core.Point3D.create(0, 0, 0)
        p1 = adsk.core.Point3D.create(vec.x, vec.y, vec.z)
        p0.transformBy(t)
        p1.transformBy(t)
        return adsk.core.Vector3D.create(p1.x - p0.x, p1.y - p0.y, p1.z - p0.z)
    except Exception:
        return None


def _face_world_normal(face, occ) -> Optional[adsk.core.Vector3D]:
    """Return the world-space normal of a planar BRepFace given its occurrence."""
    try:
        g = face.geometry
        if not isinstance(g, adsk.core.Plane):
            return None
        t = occ.transform
        return _rotate_by_transform(g.normal, t)
    except Exception:
        return None


def _face_centroid(face) -> Optional[adsk.core.Point3D]:
    try:
        # ConstructionPlane: use its geometry origin.
        if isinstance(face, adsk.fusion.ConstructionPlane):
            geom = face.geometry
            if geom is not None:
                orig = geom.origin
                if isinstance(orig, adsk.core.Point3D):
                    return orig
        bb = face.boundingBox
        return adsk.core.Point3D.create(
            (bb.minPoint.x + bb.maxPoint.x) / 2,
            (bb.minPoint.y + bb.maxPoint.y) / 2,
            (bb.minPoint.z + bb.maxPoint.z) / 2)
    except Exception:
        return None


def _edge_ref_point(edge) -> Optional[adsk.core.Point3D]:
    try:
        g = edge.geometry
        if type(g).__name__ == "Circle3D":
            return g.center
        sv = edge.startVertex.geometry
        ev = edge.endVertex.geometry
        return adsk.core.Point3D.create(
            (sv.x + ev.x) / 2, (sv.y + ev.y) / 2, (sv.z + ev.z) / 2)
    except Exception:
        return None


def _geom_origin(geom) -> Optional[adsk.core.Point3D]:
    try:
        if isinstance(geom, adsk.fusion.JointOrigin):
            return geom.geometry.origin
        pt = geom.origin
        if isinstance(pt, adsk.core.Vector3D):
            return adsk.core.Point3D.create(pt.x, pt.y, pt.z)
        return pt
    except Exception:
        return None


def _nearest_face_to_point(pt, occ, geom_filter=None) -> tuple:
    """Find the face on occ whose centroid is nearest to pt.
    geom_filter: if "Plane" or "Cylinder", only consider faces of that geometry type.
    Falls back to any face when no match is found with the filter active.
    """
    bodies = _occ_bodies(occ)
    if not bodies or pt is None:
        return None, None
    best, best_d = None, 1e9
    for face in (f for b in bodies for f in b.faces):
        if geom_filter is not None:
            try:
                if type(face.geometry).__name__ != geom_filter:
                    continue
            except Exception:
                continue
        ctr = _face_centroid(face)
        if ctr is None:
            continue
        d = pt.distanceTo(ctr)
        if d < best_d:
            best_d = d
            best   = face
    if best is None:
        return None, None
    cls = type(best.geometry).__name__
    return best, ("planar" if cls == "Plane" else "cylinder" if cls == "Cylinder" else "nonplanar")


def _nearest_edge_to_point(pt, occ):
    bodies = _occ_bodies(occ)
    if not bodies or pt is None:
        return None
    best, best_d = None, 1e9
    for edge in (e for b in bodies for e in b.edges):
        rp   = _edge_ref_point(edge)
        if rp is None:
            continue
        d = pt.distanceTo(rp)
        if d < best_d:
            best_d = d
            best   = edge
    return best


def _capture_rel_cache(rel, entity_side: str, orig_raw) -> Optional[dict]:
    """Capture other-side + property data from a relationship for preview use.

    Called at _init_mapping time (while rolled to the constraint) so we can
    build preview constraints later without a second rollTo.
    """
    try:
        other_raw = rel.entityTwo if entity_side == "one" else rel.entityOne
        other_occ_v = None
        other_pt_v  = None
        other_key_v = "planar"
        if other_raw is not None:
            try:
                other_occ_v = other_raw.assemblyContext
            except Exception:
                pass
            if isinstance(other_raw, adsk.fusion.BRepFace):
                other_pt_v  = _face_centroid(other_raw)
                cls         = type(other_raw.geometry).__name__
                other_key_v = ("planar" if cls == "Plane"
                               else "cylinder" if cls == "Cylinder"
                               else "nonplanar")
            elif isinstance(other_raw, adsk.fusion.BRepEdge):
                other_pt_v  = _edge_ref_point(other_raw)
                other_key_v = "edge"
            elif isinstance(other_raw, adsk.fusion.ConstructionPlane):
                try:
                    _cpg2 = other_raw.geometry
                    _n2   = _cpg2.normal
                    _o2   = _cpg2.origin
                    other_pt_v = adsk.core.Point3D.create(
                        _o2.x + _n2.x, _o2.y + _n2.y, _o2.z + _n2.z)
                except Exception:
                    other_pt_v = None
                other_key_v = "construction_plane"

        is_mate_v, offset_val_v, is_flipped_v = True, 0.0, False
        offset_threw_v = False
        try:
            is_mate_v = rel.isMate
        except Exception:
            pass
        try:
            p = rel.offsetOrAngle
            if p is not None:
                offset_val_v = p.value
        except Exception:
            offset_threw_v = True
        try:
            is_flipped_v = rel.isFlipped
        except Exception:
            pass

        # Flag relationships that need special API handling.
        skip_api_v = not is_mate_v and offset_threw_v
        # Routing key for preview and execute: "centered", "tangent", or "mate".
        if skip_api_v:
            if (isinstance(other_raw, adsk.fusion.BRepEdge) or
                    isinstance(orig_raw, adsk.fusion.BRepEdge)):
                constraint_kind_v = "tangent"
            else:
                constraint_kind_v = "centered"
        else:
            constraint_kind_v = "mate"

        # Capture orig-side world normal for auto-flip comparison at execute time.
        orig_world_n = None
        if isinstance(orig_raw, adsk.fusion.BRepFace):
            try:
                orig_ctx = orig_raw.assemblyContext
                if orig_ctx is not None:
                    orig_world_n = _face_world_normal(orig_raw, orig_ctx)
            except Exception:
                pass
        elif isinstance(orig_raw, adsk.fusion.ConstructionPlane):
            try:
                orig_ctx = orig_raw.assemblyContext
                n_local  = orig_raw.geometry.normal
                tf       = orig_ctx.transform if orig_ctx is not None else None
                orig_world_n = (_rotate_by_transform(n_local, tf) if tf is not None
                                else adsk.core.Vector3D.create(n_local.x, n_local.y, n_local.z))
            except Exception:
                pass

        return {
            "other_occ":        other_occ_v,
            "other_pt":         other_pt_v,
            "other_key":        other_key_v,
            "is_mate":          is_mate_v,
            "offset_val":       offset_val_v,
            "is_flipped":       is_flipped_v,
            "skip_api":         skip_api_v,
            "constraint_kind":  constraint_kind_v,
            "orig_world_normal": orig_world_n,
        }
    except Exception:
        return None


def _delete_preview_constraints(comp=None) -> None:
    """Remove all SUPPLANT_PREVIEW_* constraints and their temporary CPs."""
    if comp is None:
        try:
            app  = adsk.core.Application.get()
            des  = adsk.fusion.Design.cast(app.activeProduct)
            comp = des.rootComponent
        except Exception:
            return
    to_delete = []
    try:
        _acs_col = comp.assemblyConstraintSets
        for _i in range(_acs_col.count):
            try:
                _acs = _acs_col.item(_i)
                if _acs.name.startswith("SUPPLANT_PREVIEW_"):
                    to_delete.append(_acs)
            except Exception:
                pass
    except Exception:
        pass
    # Dec 2026 API: TimelineObject has no deleteMe(); call deleteMe() on the set directly.
    for ac in to_delete:
        try:
            ac.deleteMe()
        except Exception:
            pass
    for cp in _mapping.pop("preview_cps", []):
        try:
            cp.deleteMe()
        except Exception:
            pass


def _equiv_on_occ(entity, src_occ, dst_occ):
    """The entity on dst_occ at the same local position as `entity` on src_occ."""
    try:
        key = _entity_key(entity)[1]
        pt  = _entity_ref_point(entity, key)
        if pt is None:
            return None
        inv = src_occ.transform.copy()
        inv.invert()
        lp = adsk.core.Point3D.create(pt.x, pt.y, pt.z)
        lp.transformBy(inv)
        lp.transformBy(dst_occ.transform)
        if key == "edge":
            return _nearest_edge_to_point(lp, dst_occ)
        if key == "construction_plane":
            return _nearest_construction_plane_to_point(lp, dst_occ)
        face, _ = _nearest_face_to_point(lp, dst_occ)
        return face
    except Exception:
        return None


def _defn_other_entity(rel_cache) -> tuple:
    """For entityOne/entityTwo definitions (Align, Angle, Tangent): (other_entity, ours_is_entity_one)."""
    attr = rel_cache.get("face_attr_name")
    sac  = rel_cache.get("sub_ac")
    if sac is None or attr not in ("entityOne", "entityTwo"):
        return None, True
    try:
        other = getattr(sac.definition, "entityTwo" if attr == "entityOne" else "entityOne", None)
    except Exception:
        other = None
    return other, attr == "entityOne"


def _add_angle_def(rcol, e1, e2, rel_cache, flip_override, orig_occ=None, target_occ=None):
    """addAngle with the original angle, reference entity and flip state."""
    gr = rcol.addAngle(e1, e2, adsk.core.ValueInput.createByReal(float(rel_cache.get("angle_val") or 0.0)))
    if gr is None:
        return None
    ref = rel_cache.get("angle_ref")
    if ref is not None:
        try:
            if orig_occ is not None and target_occ is not None and _entity_in_occurrence(ref, orig_occ):
                ref = _equiv_on_occ(ref, orig_occ, target_occ)
            if ref is not None:
                gr.angleReferenceEntity = ref    # must precede isFlipped: setting it resets the flip
        except Exception:
            pass
    flipped = bool(rel_cache.get("is_flipped", False)) != bool(flip_override)
    try:
        gr.isFlipped = flipped
    except Exception:
        pass
    return gr


def _build_preview() -> None:
    """Build temporary preview constraints so the user sees the live result of their picks.

    Creates one SUPPLANT_PREVIEW_<name> constraint per constraint group that has
    at least one mapped pick.  Deleted/rebuilt on each pick and flip-toggle so the
    viewport always reflects the current mapping + flip state.
    """
    try:
        app        = adsk.core.Application.get()
        des        = adsk.fusion.Design.cast(app.activeProduct)
        comp       = des.rootComponent
        target_occ = _mapping.get("repl_occ")
        all_items  = _mapping.get("all_items", [])
        done       = _mapping.get("done", {})

        _delete_preview_constraints(comp)

        if not _mapping.get("preview_enabled", True):
            return

        if target_occ is None or not all_items or not done:
            return

        # Build set of all required pick tokens per constraint group (inc. :b partner picks).
        # :b rows have rel_cache=None so we must NOT skip on rel_cache is None here.
        # Only skip tangent Face-Edge items (non-pickable, have explicit skip_reason).
        all_toks_per_group: dict = {}
        for item in all_items:
            entity = item[0]
            if not isinstance(entity, adsk.fusion.AssemblyConstraint):
                continue
            rel_cache = item[6] if len(item) > 6 else None
            if rel_cache is not None and rel_cache.get("skip_reason") == "tangent (Face–Edge)":
                continue
            ac_name = entity.name
            if ac_name not in all_toks_per_group:
                all_toks_per_group[ac_name] = set()
            all_toks_per_group[ac_name].add(_item_token(item))

        # Group picked items by constraint name (regular AND midplane).
        groups: dict = {}
        for item in all_items:
            entity = item[0]
            if not isinstance(entity, adsk.fusion.AssemblyConstraint):
                continue
            if item[1].endswith(":b"):
                continue  # :b partner picks handled via their primary rel
            rel_cache = item[6] if len(item) > 6 else None
            if rel_cache is None:
                continue
            tok = _item_token(item)
            if tok not in done:
                continue
            is_mp = rel_cache.get("constraint_kind", "mate") in ("centered", "tangent")
            if is_mp:
                # Only handle planar midplane; skip tangent Face-Edge
                _gk = done[tok][1] if len(done[tok]) > 1 else None
                if _gk == "edge":
                    continue
            ac_name = entity.name
            if ac_name not in groups:
                groups[ac_name] = []
            groups[ac_name].append((item, done[tok], rel_cache, is_mp))

        _GEOM_CLS   = {"planar": "Plane", "cylinder": "Cylinder"}
        preview_cps = []
        _mapping["preview_cps"] = preview_cps

        for ac_name, entries in groups.items():
            try:
                ci          = comp.assemblyConstraintSets.createInput()
                rcol        = ci.assemblyConstraintDefinitions
                created_any = False
                _grp_toks   = all_toks_per_group.get(ac_name, set())
                # 2F-2F centered face picks, per sub-constraint: id(sub_ac) → (sub_ac, our_nm, {attr: face})
                _c2f_by_sac: dict = {}
                for item, done_entry, rel_cache, is_mp in entries:
                    if is_mp:
                        # Centered / tangent: use addCentered or addTangent directly.
                        try:
                            constraint_kind = rel_cache.get("constraint_kind", "centered")
                            geom_key        = done_entry[1] if len(done_entry) > 1 else "planar"
                            source_pt       = done_entry[0]
                            pick_transform  = done_entry[4] if len(done_entry) > 4 else None

                            _mp_lp = _pt_via_local(source_pt, pick_transform, target_occ.transform)
                            if geom_key == "edge":
                                _mp_equiv = _nearest_edge_to_point(_mp_lp, target_occ)
                            elif geom_key == "cylinder":
                                _mp_equiv, _ = _nearest_face_to_point(_mp_lp, target_occ, "Cylinder")
                                if _mp_equiv is None:
                                    _mp_equiv, _ = _nearest_face_to_point(_mp_lp, target_occ)
                            elif geom_key == "construction_plane":
                                _mp_equiv = _nearest_construction_plane_to_point(_mp_lp, target_occ)
                                if _mp_equiv is None:
                                    _mp_equiv, _ = _nearest_face_to_point(_mp_lp, target_occ, "Plane")
                                    if _mp_equiv is None:
                                        _mp_equiv, _ = _nearest_face_to_point(_mp_lp, target_occ)
                            else:
                                _mp_equiv, _ = _nearest_face_to_point(_mp_lp, target_occ, "Plane")
                                if _mp_equiv is None:
                                    _mp_equiv, _ = _nearest_face_to_point(_mp_lp, target_occ)
                            if _mp_equiv is None:
                                continue

                            # Get original sub-constraint defn for the other side.
                            _sac_mp = item[0]
                            _sdef_mp = None
                            try: _sdef_mp = _sac_mp.definition
                            except Exception: pass
                            _our_nm_mp  = rel_cache.get("our_geom_name", "componentOneGeometry")
                            _oth_nm_mp  = ("componentTwoGeometry"
                                           if _our_nm_mp == "componentOneGeometry"
                                           else "componentOneGeometry")

                            if constraint_kind == "tangent":
                                # Prefer the original other-side entity; fall back to proximity.
                                _tg_e2, _tg_one = _defn_other_entity(rel_cache)
                                if _tg_e2 is None and _sdef_mp is not None:
                                    try: _tg_e2 = getattr(_sdef_mp, "entityTwo", None)
                                    except Exception: pass
                                if _tg_e2 is None:
                                    _oth_occ_tg = rel_cache.get("other_occ")
                                    _oth_pt_tg  = rel_cache.get("other_pt")
                                    _oth_key_tg = rel_cache.get("other_key", "planar")
                                    if _oth_occ_tg is None or _oth_pt_tg is None:
                                        continue
                                    _tg_adj = adsk.core.Point3D.create(
                                        _oth_pt_tg.x, _oth_pt_tg.y, _oth_pt_tg.z)
                                    _tg_adj.transformBy(_oth_occ_tg.transform)
                                    if _oth_key_tg == "edge":
                                        _tg_e2 = _nearest_edge_to_point(_tg_adj, _oth_occ_tg)
                                    elif _oth_key_tg == "construction_plane":
                                        _tg_e2 = _nearest_construction_plane_to_point(
                                            _tg_adj, _oth_occ_tg)
                                    else:
                                        _tg_e2, _ = _nearest_face_to_point(
                                            _tg_adj, _oth_occ_tg, "Plane")
                                        if _tg_e2 is None:
                                            _tg_e2, _ = _nearest_face_to_point(_tg_adj, _oth_occ_tg)
                                if _tg_e2 is None:
                                    continue
                                _mp_gr = (rcol.addTangent(_mp_equiv, _tg_e2) if _tg_one
                                          else rcol.addTangent(_tg_e2, _mp_equiv))
                                if _mp_gr is not None:
                                    _prev_is_fl = rel_cache.get('is_flipped', False)
                                    _prev_de = done.get(_item_token(item), ())
                                    _prev_fo = bool(_prev_de[6]) if len(_prev_de) > 6 and _prev_de[6] else False
                                    if _prev_fo:
                                        _prev_is_fl = not _prev_is_fl
                                    try:
                                        _mp_gr.isFlipped = _prev_is_fl
                                    except Exception:
                                        pass
                                    created_any = True
                            elif geom_key == "construction_plane":
                                # Plane-2Faces: other side is a CenteredPlaneDefinition from defn.
                                _pm_cpd = None
                                if _sdef_mp is not None:
                                    try: _pm_cpd = getattr(_sdef_mp, _oth_nm_mp, None)
                                    except Exception: pass
                                if _pm_cpd is None:
                                    continue
                                _mp_gr = rcol.addCentered(_mp_equiv, _pm_cpd)
                                if _mp_gr is not None:
                                    created_any = True
                            else:
                                # 2F-2F centered: collect face, process after the loop.
                                _c2f_e = _c2f_by_sac.setdefault(id(item[0]), [item[0], _our_nm_mp, {}, False])
                                _c2f_e[2][rel_cache.get("face_attr_name", f"f{len(_c2f_e[2])}")] = _mp_equiv
                                if len(done_entry) > 6 and done_entry[6]:
                                    _c2f_e[3] = True
                        except Exception:
                            pass
                    else:
                        # Regular (non-midplane) relationship.
                        source_pt      = done_entry[0]
                        geom_key       = done_entry[1]
                        pick_transform = done_entry[4] if len(done_entry) > 4 else None
                        pick_normal    = done_entry[5] if len(done_entry) > 5 else None
                        flip_override  = bool(done_entry[6]) if len(done_entry) > 6 and done_entry[6] else False

                        offset_val        = rel_cache.get("offset_val", 0.0)
                        is_flipped        = rel_cache.get("is_flipped", False)
                        orig_world_normal = rel_cache.get("orig_world_normal")

                        # Apply auto-flip.
                        if geom_key == "planar" and pick_normal is not None and orig_world_normal is not None:
                            try:
                                if pick_normal.dotProduct(orig_world_normal) < 0:
                                    is_flipped = not is_flipped
                            except Exception:
                                pass
                        if flip_override:
                            is_flipped = not is_flipped

                        # Find our face on target_occ by proximity.
                        lookup_pt = _pt_via_local(source_pt, pick_transform, target_occ.transform)
                        if geom_key == "edge":
                            equiv = _nearest_edge_to_point(lookup_pt, target_occ)
                        else:
                            _gf   = _GEOM_CLS.get(geom_key)
                            equiv, _ = _nearest_face_to_point(lookup_pt, target_occ, _gf)
                            if equiv is None and _gf is not None:
                                equiv, _ = _nearest_face_to_point(lookup_pt, target_occ)
                        if equiv is None:
                            continue

                        # Other side: use original sub-constraint defn; fall back to proximity.
                        _sac_r  = item[0]
                        _sdef_r = None
                        try: _sdef_r = _sac_r.definition
                        except Exception: pass
                        _our_nm_r = rel_cache.get("our_geom_name", "componentOneGeometry")
                        _oth_nm_r = ("componentTwoGeometry"
                                     if _our_nm_r == "componentOneGeometry"
                                     else "componentOneGeometry")

                        e1 = e2 = None
                        if _our_nm_r == "defn":
                            _d_oth, _d_one = _defn_other_entity(rel_cache)
                            if _d_oth is not None:
                                e1, e2 = (equiv, _d_oth) if _d_one else (_d_oth, equiv)
                        if e2 is None and _sdef_r is not None:
                            try:
                                _orig_oth = getattr(_sdef_r, _oth_nm_r, None)
                                if _orig_oth is not None:
                                    if _our_nm_r == "componentOneGeometry":
                                        e1, e2 = equiv, _orig_oth
                                    else:
                                        e1, e2 = _orig_oth, equiv
                            except Exception:
                                pass
                            for _off_a in ("distance", "offset"):
                                try:
                                    _ov = getattr(_sdef_r, _off_a, None)
                                    if _ov is not None:
                                        offset_val = _ov.value if hasattr(_ov, "value") else float(_ov)
                                        break
                                except Exception:
                                    pass

                        if e2 is None:
                            # Proximity fallback for other side.
                            other_occ = rel_cache.get("other_occ")
                            other_pt  = rel_cache.get("other_pt")
                            other_key = rel_cache.get("other_key", "planar")
                            if other_occ is None or other_pt is None:
                                continue
                            adj_ctr = adsk.core.Point3D.create(other_pt.x, other_pt.y, other_pt.z)
                            adj_ctr.transformBy(other_occ.transform)
                            if other_key == "edge":
                                other_equiv = _nearest_edge_to_point(adj_ctr, other_occ)
                            else:
                                _ogf = _GEOM_CLS.get(other_key)
                                other_equiv, _ = _nearest_face_to_point(adj_ctr, other_occ, _ogf)
                                if other_equiv is None and _ogf is not None:
                                    other_equiv, _ = _nearest_face_to_point(adj_ctr, other_occ)
                            if other_equiv is None:
                                continue
                            if _our_nm_r == "componentOneGeometry":
                                e1, e2 = equiv, other_equiv
                            else:
                                e1, e2 = other_equiv, equiv

                        if rel_cache.get("constraint_kind") == "angle":
                            try:
                                if _add_angle_def(rcol, e1, e2, rel_cache, flip_override,
                                                  _mapping.get("orig_occ"), target_occ) is not None:
                                    created_any = True
                            except Exception:
                                pass
                            continue

                        offset_vi = adsk.core.ValueInput.createByReal(offset_val)
                        try:
                            gr = rcol.addAlign(e1, e2, offset_vi)
                            if gr is not None:
                                try:
                                    gr.isFlipped = is_flipped
                                except Exception:
                                    pass
                                created_any = True
                        except Exception:
                            pass

                # 2F-2F centered: combine each sub-constraint's two faces into one addCentered call.
                for _c2f_sac, _c2f_our_nm, _c2f_faces, _c2f_fo in _c2f_by_sac.values():
                    if len(_c2f_faces) < 2:
                        continue
                    try:
                        _sdef_2f = None
                        try: _sdef_2f = _c2f_sac.definition
                        except Exception: pass
                        _oth_nm_2f = ("componentTwoGeometry"
                                      if _c2f_our_nm == "componentOneGeometry"
                                      else "componentOneGeometry")
                        _cpd_o = None
                        if _sdef_2f is not None:
                            try: _cpd_o = getattr(_sdef_2f, _oth_nm_2f, None)
                            except Exception: pass
                        if _cpd_o is not None:
                            _f_sorted = [f for _, f in sorted(_c2f_faces.items())]
                            _cpd_t = adsk.fusion.AssemblyConstraintCenteredPlaneDefinition.create(
                                _f_sorted[0], _f_sorted[1])
                            _cn_gr = (rcol.addCentered(_cpd_t, _cpd_o)
                                      if _c2f_our_nm == "componentOneGeometry"
                                      else rcol.addCentered(_cpd_o, _cpd_t))
                            if _cn_gr is not None:
                                try: _cn_gr.isFlipped = bool(_sdef_2f.isFlipped) != _c2f_fo
                                except Exception: pass
                                created_any = True
                    except Exception:
                        pass

                if created_any:
                    new_ac = comp.assemblyConstraintSets.add(ci)
                    if new_ac is not None:
                        try:
                            new_ac.name = f"SUPPLANT_PREVIEW_{ac_name}"
                        except Exception:
                            pass
                        preview_cps.append(new_ac)
            except Exception:
                pass

    except Exception:
        pass

    try:
        _app2 = adsk.core.Application.get()
        _des2 = adsk.fusion.Design.cast(_app2.activeProduct)
        _mp   = _des2.timeline.markerPosition
        _des2.timeline.markerPosition = _mp
        _app2.activeViewport.refresh()
    except Exception:
        pass


def _find_partner_plane_face(face, body):
    """Return the slot-partner antiparallel plane face on the same body.

    Scores candidates by area similarity first, then perpendicular distance as a
    tiebreaker: score = area_ratio * 1000 + perp.  This prevents tiny chamfer
    faces (same perp distance, far smaller area) from beating the true slot wall.
    """
    try:
        g1 = face.geometry
        if not isinstance(g1, adsk.core.Plane):
            return None
        n1       = g1.normal
        o1       = g1.origin
        tok1     = face.entityToken
        ref_area = max(face.area, 1e-12)
        best, best_score = None, 1e18
        for i in range(body.faces.count):
            f = body.faces.item(i)
            try:
                if f.entityToken == tok1:
                    continue
                if not isinstance(f.geometry, adsk.core.Plane):
                    continue
                n2 = f.geometry.normal
                dot = n1.x * n2.x + n1.y * n2.y + n1.z * n2.z
                if dot > -0.95:
                    continue
                o2 = f.geometry.origin
                dx, dy, dz = o2.x - o1.x, o2.y - o1.y, o2.z - o1.z
                perp = abs(dx * n1.x + dy * n1.y + dz * n1.z)
                fa   = max(f.area, 1e-12)
                area_ratio = max(fa, ref_area) / min(fa, ref_area)
                score = area_ratio * 1000.0 + perp
                if score < best_score:
                    best_score = score
                    best = f
            except Exception:
                pass
        return best
    except Exception:
        return None


def _has_good_partner(face, body, ratio_threshold: float = 5.0) -> bool:
    """Return True when face has an antiparallel partner with area ratio < threshold.

    Used to decide whether the orig_occ side of a 2F-2F constraint truly has two
    slot walls (→ ask for two picks) or just one tab face (→ ask for one pick).
    """
    try:
        g1 = face.geometry
        if not isinstance(g1, adsk.core.Plane):
            return False
        n1       = g1.normal
        o1       = g1.origin
        tok1     = face.entityToken
        ref_area = max(face.area, 1e-12)
        for i in range(body.faces.count):
            f = body.faces.item(i)
            try:
                if f.entityToken == tok1:
                    continue
                if not isinstance(f.geometry, adsk.core.Plane):
                    continue
                n2  = f.geometry.normal
                dot = n1.x * n2.x + n1.y * n2.y + n1.z * n2.z
                if dot > -0.95:
                    continue
                fa = max(f.area, 1e-12)
                area_ratio = max(fa, ref_area) / min(fa, ref_area)
                if area_ratio < ratio_threshold:
                    return True
            except Exception:
                pass
        return False
    except Exception:
        return False


def _build_joint_geometry(entity, geom_key: str):
    """Raises on failure so callers can surface the real Fusion error."""
    JG  = adsk.fusion.JointGeometry
    KPT = adsk.fusion.JointKeyPointTypes
    JQA = adsk.fusion.JointQuadrantAngleTypes
    if geom_key == "planar":
        return JG.createByPlanarFace(entity, None, KPT.CenterKeyPoint)
    if geom_key == "cylinder":
        return JG.createByCylinderOrConeFace(
            entity, JQA.StartJointQuadrantAngleType, KPT.CenterKeyPoint)
    if geom_key == "nonplanar":
        return JG.createByNonPlanarFace(entity, KPT.CenterKeyPoint)
    if geom_key == "edge":
        # Try createByCurve directly on the BRepEdge
        try:
            return JG.createByCurve(entity, KPT.CenterKeyPoint)
        except Exception:
            pass
        # Fallback: adjacent cylindrical face → planar → any face
        for face in entity.faces:
            if type(face.geometry).__name__ in ("Cylinder", "Cone"):
                return JG.createByCylinderOrConeFace(
                    face, JQA.StartJointQuadrantAngleType, KPT.CenterKeyPoint)
        for face in entity.faces:
            if type(face.geometry).__name__ == "Plane":
                return JG.createByPlanarFace(face, None, KPT.CenterKeyPoint)
        for face in entity.faces:
            return JG.createByNonPlanarFace(face, KPT.CenterKeyPoint)
    return None


def _equivalent_face_on_occ(source_face, target_occ) -> tuple:
    ctr = _face_centroid(source_face)
    return _nearest_face_to_point(ctr, target_occ)


def _equivalent_edge_on_occ(source_edge, target_occ):
    rp = _edge_ref_point(source_edge)
    return _nearest_edge_to_point(rp, target_occ)


# ---------------------------------------------------------------------------
# Reference collection
# ---------------------------------------------------------------------------

def _pt_in_bbox(pt, bbox, tol: float = 0.1) -> bool:
    return (bbox.minPoint.x - tol <= pt.x <= bbox.maxPoint.x + tol and
            bbox.minPoint.y - tol <= pt.y <= bbox.maxPoint.y + tol and
            bbox.minPoint.z - tol <= pt.z <= bbox.maxPoint.z + tol)


def _joint_referencing_side(joint, orig_occ) -> Optional[str]:
    try:
        # The joint may attach to a sub-component nested inside the original.
        if _occ_within(joint.occurrenceOne, orig_occ):
            return "one"
        if _occ_within(joint.occurrenceTwo, orig_occ):
            return "two"
    except AttributeError:
        pass
    # Fallback by position, only for a side with no occurrence (root-level geometry). A side that names another
    # occurrence belongs to that occurrence, even when it sits inside orig's box (a nut on a screw).
    try:
        free1 = joint.occurrenceOne is None
        free2 = joint.occurrenceTwo is None
    except Exception:
        free1 = free2 = True
    if not (free1 or free2):
        return None
    try:
        bbox = orig_occ.boundingBox
        pt1  = _geom_origin(joint.geometryOrOriginOne) if free1 else None
        pt2  = _geom_origin(joint.geometryOrOriginTwo) if free2 else None
        in1  = pt1 is not None and _pt_in_bbox(pt1, bbox)
        in2  = pt2 is not None and _pt_in_bbox(pt2, bbox)
        if in1 and not in2:
            return "one"
        if in2 and not in1:
            return "two"
    except Exception:
        pass
    return None


def _orig_entity_for_item(item, orig_occ):
    """The face/edge/plane on orig_occ that a joint or constraint row refers to (same lookup as the highlight)."""
    item_entity, side = item[0], item[1]
    if isinstance(item_entity, adsk.fusion.AssemblyConstraint):
        local_ctr = item[3] if len(item) > 3 else None
        ctr_key = item[4] if len(item) > 4 else "planar"
        if local_ctr is None or ctr_key == "no_preview":
            return None
        world_ctr = adsk.core.Point3D.create(local_ctr.x, local_ctr.y, local_ctr.z)
        world_ctr.transformBy(orig_occ.transform)
        if ctr_key == "edge":
            return _nearest_edge_to_point(world_ctr, orig_occ)
        if ctr_key == "construction_plane":
            return _nearest_construction_plane_to_point(world_ctr, orig_occ)
        return _nearest_face_to_point(world_ctr, orig_occ)[0]
    geom = item_entity.geometryOrOriginOne if side == "one" else item_entity.geometryOrOriginTwo
    if isinstance(geom, adsk.fusion.JointOrigin):
        try:
            geom = geom.geometry
        except Exception:
            pass
    origin = _geom_origin(geom)
    try:
        gtype = geom.geometryType
    except Exception:
        gtype = None
    if gtype == adsk.fusion.JointGeometryTypes.JointBRepEdgeGeometry:
        return _nearest_edge_to_point(origin, orig_occ)
    if origin:
        return _nearest_face_to_point(origin, orig_occ)[0]
    return None


# ---------------------------------------------------------------------------
# Position check and automatic flips (shared with Raise As Fastener)
# ---------------------------------------------------------------------------
# A rebuilt joint or constraint can come out flipped because its new geometry faces the other way. When we know
# where everything has to end up, compare positions and try the rebuilt flips until they match.

POS_TOL = 1e-3          # sum of |differences| over the 4x4 transform (translation in cm)


def _items(coll) -> list:
    """Joints are a collection; assemblyConstraints is a plain vector in current Fusion. Both as a list."""
    try:
        return [coll.item(i) for i in range(coll.count)]
    except Exception:
        try:
            return list(coll)
        except Exception:
            return []


def snapshot(design) -> dict:
    """entityToken -> world transform (as a 16-array) of every occurrence."""
    snap = {}
    for o in design.rootComponent.allOccurrences:
        try:
            snap[o.entityToken] = o.transform2.asArray()
        except Exception:
            pass
    return snap


def relation_tokens(root) -> set:
    out = set()
    for x in _items(root.joints) + _items(root.assemblyConstraints):
        try:
            out.add(x.entityToken)
        except Exception:
            pass
    return out


def _arr_diff(a, b) -> float:
    return sum(abs(x - y) for x, y in zip(a, b))


def _position_error(design, expected: dict, repl, repl_expected) -> float:
    err = 0.0
    try:
        err += _arr_diff(repl.transform2.asArray(), repl_expected)
    except Exception:
        err += 1e6
    for t, arr in expected.items():
        found = design.findEntityByToken(t)
        if found:
            try:
                err += _arr_diff(found[0].transform2.asArray(), arr)
            except Exception:
                pass
    return err


def _flip_candidates(root, old_tokens) -> list:
    """(label, toggle) for every flip on the joints and constraints rebuilt since old_tokens was taken."""
    tl = root.parentDesign.timeline

    def at_end():
        try:
            tl.markerPosition = tl.count
        except Exception:
            pass

    def rolled(obj, fn):
        try:
            obj.timelineObject.rollTo(True)   # flips can only be edited with the marker at the feature
            fn()
        finally:
            at_end()

    cands = []
    for j in _items(root.joints):
        try:
            if j.entityToken in old_tokens:
                continue
        except Exception:
            continue

        def z(j=j):
            rolled(j, lambda: setattr(j, 'isFlipped', not j.isFlipped))

        def x(j=j):
            rolled(j, lambda: setattr(j, 'isXAxisAlignmentFlipped', not j.isXAxisAlignmentFlipped))
        cands.append((f'{j.name} (Z flip)', z))
        cands.append((f'{j.name} (X flip)', x))
    for c in _items(root.assemblyConstraints):
        try:
            if c.entityToken in old_tokens:
                continue
            c.definition.isFlipped
        except Exception:
            continue

        def f(c=c):
            rolled(c, lambda: setattr(c.definition, 'isFlipped', not c.definition.isFlipped))
        cands.append((f'{c.name} (flip)', f))
    return cands


def _bbox_centre(occ):
    bb = occ.boundingBox
    return adsk.core.Point3D.create((bb.minPoint.x + bb.maxPoint.x) / 2, (bb.minPoint.y + bb.maxPoint.y) / 2,
                                    (bb.minPoint.z + bb.maxPoint.z) / 2)


def landed_same(design, expected: dict, repl, centre_before) -> bool:
    """Identical part: everything else unmoved and repl's box centred where the old one was. Accepts a part that only
    spun about its own free axis (e.g. a screw held by a single Align), which the transform check counts as moved."""
    try:
        others = _position_error(design, expected, repl, repl.transform2.asArray())
        return others <= POS_TOL and _bbox_centre(repl).distanceTo(centre_before) <= POS_TOL
    except Exception:
        return False


def fix_flips(design, expected: dict, repl, repl_expected, old_tokens) -> str:
    """Toggle the rebuilt flips until every occurrence in `expected`, and repl, is where it should be.

    expected: token -> transform array for occurrences that must not move; repl_expected: repl's target array.
    Returns '' when everything matches, else a note.
    """
    def err():
        return _position_error(design, expected, repl, repl_expected)

    best = err()
    if best <= POS_TOL:
        return ''
    cands = _flip_candidates(design.rootComponent, old_tokens)

    def toggle(fn):
        try:
            fn()
            return True
        except Exception:
            return False

    for _ in range(2):                         # single flips, kept when they help
        for _lbl, fn in cands:
            if not toggle(fn):
                continue
            e = err()
            if e < best - 1e-9:
                best = e
                if best <= POS_TOL:
                    return ''
            else:
                toggle(fn)
    if len(cands) <= 12:                       # flips that only help together
        for a in range(len(cands)):
            for b in range(a + 1, len(cands)):
                if not toggle(cands[a][1]):
                    continue
                if not toggle(cands[b][1]):
                    toggle(cands[a][1])
                    continue
                e = err()
                if e < best - 1e-9:
                    best = e
                    if best <= POS_TOL:
                        return ''
                else:
                    toggle(cands[b][1])
                    toggle(cands[a][1])
    return f"{repl.name} or the parts joined to it did not land where expected (check its joints' flips)"


# ---------------------------------------------------------------------------
# All instances: repeat the first instance's mapping on the others
# ---------------------------------------------------------------------------

MATCH_TOL = 1e-3        # cm: the same spot on the same component


def _relation_colls(root) -> list:
    colls = [root.joints, root.assemblyConstraints]
    try:
        colls.append(root.assemblyConstraintSets)
    except Exception:
        pass
    return colls


def relation_names(root) -> set:
    return {x.name for c in _relation_colls(root) for x in _items(c)}


def restore_names(root, names) -> None:
    """Joints are rebuilt while the old ones still exist, so they come back as 'Rigid 1 (1)'. Undo that."""
    import re
    for coll in _relation_colls(root):
        items = _items(coll)
        taken = {x.name for x in items}
        for x in items:
            m = re.match(r'^(.*) \(\d+\)$', x.name)
            if m and m.group(1) in names and m.group(1) not in taken:
                try:
                    x.name = m.group(1)
                    taken.add(m.group(1))
                except Exception:
                    pass


def _other_instances(orig_occ, design) -> tuple:
    """(root-level occurrences of orig's component other than orig, count of nested ones that can't be done)."""
    others, nested = [], 0
    try:
        comp = orig_occ.component
        for o in design.rootComponent.allOccurrences:
            if o.component != comp or _same_occurrence(o, orig_occ):
                continue
            if o.assemblyContext is None:
                others.append(o)
            else:
                nested += 1
    except Exception:
        pass
    return others, nested


def _local(pt, transform):
    inv = transform.copy()
    inv.invert()
    p = adsk.core.Point3D.create(pt.x, pt.y, pt.z)
    p.transformBy(inv)
    return p


def _row_kind(item) -> tuple:
    if isinstance(item[0], adsk.fusion.AssemblyConstraint):
        return ("ac", item[1], item[5] if len(item) > 5 else "")
    return ("joint", item[1], "")


def _template(orig_occ) -> list:
    """The current mapping, expressed on the original component's own frame, so it can be reused on another
    instance: (row kind, orig-side point local to orig, done entry with its pick point local to the replacement)."""
    out = []
    done = _mapping.get("done", {})
    t_orig = orig_occ.transform2
    for item in _mapping.get("all_items", []):
        tok = _item_token(item)
        if tok not in done:
            continue
        ent = _orig_entity_for_item(item, orig_occ)
        ent, key = _entity_key(ent) if ent is not None else (None, None)
        pt = _entity_ref_point(ent, key) if ent is not None else None
        if pt is None:
            continue
        de = list(done[tok])
        while len(de) < 8:
            de.append(None)
        pick_t = de[4] if de[4] is not None else _mapping["repl_occ"].transform2
        out.append((_row_kind(item), _local(pt, t_orig), _local(de[0], pick_t), de))
    return out


def _map_from_template(template, orig_occ, repl_occ) -> list:
    """Fill _mapping['done'] for this instance from the template. Returns the labels of rows with no match."""
    unmatched = []
    t_orig = orig_occ.transform2
    t_repl = repl_occ.transform2
    used = set()
    for item in _mapping.get("all_items", []):
        ent = _orig_entity_for_item(item, orig_occ)
        ent, key = _entity_key(ent) if ent is not None else (None, None)
        pt = _entity_ref_point(ent, key) if ent is not None else None
        hit = None
        if pt is not None:
            lp = _local(pt, t_orig)
            kind = _row_kind(item)
            best = MATCH_TOL
            for i, (k, olp, _rlp, _de) in enumerate(template):
                if i in used or k != kind:
                    continue
                d = olp.distanceTo(lp)
                if d <= best:
                    best, hit = d, i
        if hit is None:
            unmatched.append(item[2])
            continue
        used.add(hit)
        _k, _olp, rlp, de = template[hit]
        wp = adsk.core.Point3D.create(rlp.x, rlp.y, rlp.z)
        wp.transformBy(t_repl)
        _mapping["done"][_item_token(item)] = (wp, de[1], item[1], item[2], t_repl.copy(), None, de[6], de[7])
    return unmatched


def _swap_others(design, others_tokens, template, t_orig1, repl1) -> tuple:
    """After the first instance is done: swap every other instance the same way. Returns (done, notes)."""
    root = design.rootComponent
    # Where the replacement ended up relative to the original it replaced.
    rel = repl1.transform2.copy()
    inv = t_orig1.copy()
    inv.invert()
    rel.transformBy(inv)
    done_n, notes = 0, []
    for tok in others_tokens:
        found = design.findEntityByToken(tok)
        orig = found[0] if found else None
        if orig is None:
            continue
        name = orig.name
        t_target = rel.copy()
        t_target.transformBy(orig.transform2)
        before = snapshot(design)
        old_tokens = relation_tokens(root)
        repl = root.occurrences.addExistingComponent(repl1.component, t_target)
        try:
            refs = _collect_references(orig, design)
            _init_mapping(orig, repl, refs)
            _mapping["preview_enabled"] = False
            missing = _map_from_template(template, orig, repl)
            if missing:
                repl.deleteMe()
                notes.append(f"{name}: not swapped, its joints differ from the first one "
                             f"({'; '.join(missing[:3])}{'…' if len(missing) > 3 else ''})")
                continue
            orig_token = orig.entityToken
            report = _do_supplant(orig, repl, design)
            expected = {t: a for t, a in before.items() if t != orig_token and t != repl.entityToken}
            note = fix_flips(design, expected, repl, t_target.asArray(), old_tokens)
            if note:
                notes.append(note)
            for line in (report or "").splitlines():
                if any(w in line.lower() for w in ("skip", "fail", "not mapped", "could not", "error")):
                    notes.append(f"{name}: {line.strip()}")
            done_n += 1
        except Exception as exc:
            notes.append(f"{name}: {exc}")
    return done_n, notes


def swap_identical(orig_occ, repl_occ, design) -> str:
    """Supplant with no picking, for a replacement with the same geometry in the same place (Raise As Fastener).

    repl_occ must sit exactly where orig_occ is. Every joint and constraint row is mapped to the geometry
    at the same spot, then the normal Supplant rebuild runs and removes orig_occ. Returns Supplant's report.
    """
    refs = _collect_references(orig_occ, design)
    _init_mapping(orig_occ, repl_occ, refs)
    _mapping["preview_enabled"] = False
    for item in _mapping.get("all_items", []):
        try:
            ent = _orig_entity_for_item(item, orig_occ)
            ent, key = _entity_key(ent) if ent is not None else (None, None)
            if ent is None:
                continue
            pt = _entity_ref_point(ent, key)
            if pt is None:
                continue
            # No pick normal: same geometry, so the original flip state is already right (no auto-flip).
            _mapping["done"][_item_token(item)] = (pt, key, item[1], item[2], repl_occ.transform.copy(), None)
        except Exception:
            pass
    try:
        return _do_supplant(orig_occ, repl_occ, design)
    finally:
        _mapping["executed"] = True
        _mapping.clear()


def _collect_references(orig_occ, design) -> dict:
    refs: dict = {"joints": [], "as_built_joints": [], "rigid_groups": [], "contact_sets": [],
                  "assembly_constraints": []}
    comp = design.rootComponent

    for i in range(comp.joints.count):
        j    = comp.joints.item(i)
        side = _joint_referencing_side(j, orig_occ)
        if side:
            refs["joints"].append((j, side))

    for i in range(comp.asBuiltJoints.count):
        j = comp.asBuiltJoints.item(i)
        if _occ_within(j.occurrenceOne, orig_occ):
            refs["as_built_joints"].append((j, "one"))
        elif _occ_within(j.occurrenceTwo, orig_occ):
            refs["as_built_joints"].append((j, "two"))

    for i in range(comp.rigidGroups.count):
        rg = comp.rigidGroups.item(i)
        for k in range(rg.occurrences.count):
            if _same_occurrence(rg.occurrences.item(k), orig_occ):
                refs["rigid_groups"].append(rg)
                break

    try:
        for i in range(comp.contactSets.count):
            cs = comp.contactSets.item(i)
            ob = cs.occurencesAndBodies
            for k in range(ob.count):
                try:
                    if _same_occurrence(ob.item(k), orig_occ):
                        refs["contact_sets"].append(cs)
                        break
                except Exception:
                    pass
    except AttributeError:
        pass

    try:
        # Build a deduplicated list of ALL sub-constraints across all sets.
        # comp.assemblyConstraints only returns the primary sub-constraint of each
        # set; secondary ones (Tangent, Plane-2Faces, etc.) are only reachable via
        # each set's own .assemblyConstraints collection.
        all_ac_list = []
        try:
            for acs in comp.assemblyConstraintSets:
                try:
                    for ac in acs.assemblyConstraints:
                        all_ac_list.append(ac)
                except Exception:
                    pass
        except Exception:
            pass

        _face_types = (adsk.fusion.BRepFace, adsk.fusion.BRepEdge,
                       adsk.fusion.ConstructionPlane, adsk.fusion.ConstructionAxis,
                       adsk.fusion.ConstructionPoint)
        seen_ac_slots = set()
        for ac in all_ac_list:
            try:
                defn = ac.definition
                # Strategy 1: componentOneGeometry / componentTwoGeometry
                for our_geom_name, our_side in [("componentOneGeometry", "one"),
                                                ("componentTwoGeometry", "two")]:
                    our_geom = getattr(defn, our_geom_name, None)
                    if our_geom is None:
                        continue
                    if isinstance(our_geom, _face_types):
                        # Geometry container IS the face entity (e.g. ConstructionPlane
                        # for Plane-2Faces). Check it directly — do NOT drill into its
                        # attributes, as nativeObject strips the assembly context.
                        try:
                            if _entity_in_occurrence(our_geom, orig_occ):
                                key = (id(ac), our_side, "self")
                                if key not in seen_ac_slots:
                                    seen_ac_slots.add(key)
                                    refs["assembly_constraints"].append(
                                        (ac, our_side, f"{our_geom_name}::self"))
                        except Exception:
                            pass
                        continue
                    # Geometry container is a wrapper — extract individual face slots.
                    for face_attr, face in _extract_face_slots(our_geom):
                        try:
                            if not _entity_in_occurrence(face, orig_occ):
                                continue
                        except Exception:
                            continue
                        key = (id(ac), our_side, face_attr)
                        if key in seen_ac_slots:
                            continue
                        seen_ac_slots.add(key)
                        refs["assembly_constraints"].append(
                            (ac, our_side, f"{our_geom_name}::{face_attr}"))
                # Strategy 2: direct entity properties on the definition.
                # Used when componentOneGeometry / componentTwoGeometry are both None
                # (e.g. TangentAssemblyConstraintDefinition).
                _ac_has_refs = any(k[0] == id(ac) for k in seen_ac_slots)
                if not _ac_has_refs:
                    for _da, _side in [("entityOne", "one"), ("entityTwo", "two")]:
                        try:
                            _dv = getattr(defn, _da, None)
                            if _dv is None or not isinstance(_dv, _face_types):
                                continue
                            if not _entity_in_occurrence(_dv, orig_occ):
                                continue
                            key = (id(ac), _side, _da)
                            if key in seen_ac_slots:
                                continue
                            seen_ac_slots.add(key)
                            refs["assembly_constraints"].append(
                                (ac, _side, f"defn::{_da}"))
                        except Exception:
                            pass
            except Exception:
                pass
    except AttributeError:
        pass

    return refs


# ---------------------------------------------------------------------------
# Redirect helpers
# ---------------------------------------------------------------------------


def _copy_joint_motion(src_joint, dst_input) -> None:
    """Copy motion type, Z-offset, Z-angle, and Z-flip to dst_input (JointInput).

    Multi-axis values (angleX/Y, offsetX/Y, isXAxisAlignmentFlipped) must be
    applied to the created Joint after joints.add() — see Phase B in _do_supplant.
    """
    JT = adsk.fusion.JointTypes
    try:
        jtype  = src_joint.jointType
        motion = src_joint.jointMotion
        if jtype == JT.RigidJointType:
            dst_input.setAsRigidJointMotion()
        elif jtype == JT.RevoluteJointType:
            dst_input.setAsRevoluteJointMotion(motion.rotationAxis)
        elif jtype == JT.SliderJointType:
            dst_input.setAsSliderJointMotion(motion.slideDirection)
        elif jtype == JT.CylindricalJointType:
            dst_input.setAsCylindricalJointMotion(motion.rotationAxis)
        elif jtype == JT.PinSlotJointType:
            dst_input.setAsPinSlotJointMotion(motion.rotationAxis, motion.slideDirection)
        elif jtype == JT.PlanarJointType:
            dst_input.setAsPlanarJointMotion(motion.normalDirection)
        elif jtype == JT.BallJointType:
            dst_input.setAsBallJointMotion()
        else:
            dst_input.setAsRigidJointMotion()
    except Exception:
        dst_input.setAsRigidJointMotion()
    # Copy geometric alignment offset and angle (readable without rollTo)
    try:
        param = src_joint.offset
        if param is not None:
            dst_input.offset = adsk.core.ValueInput.createByReal(param.value)
    except Exception:
        pass
    try:
        param = src_joint.angle
        if param is not None:
            dst_input.angle = adsk.core.ValueInput.createByReal(param.value)
    except Exception:
        pass
    try:
        dst_input.isFlipped = src_joint.isFlipped
    except Exception:
        pass


def _redirect_as_built_joint(joint, side: str, repl_occ) -> tuple:
    try:
        if side == "one":
            joint.occurrenceOne = repl_occ
        else:
            joint.occurrenceTwo = repl_occ
        return True, joint.name
    except Exception as exc:
        return False, f"As-built '{joint.name}': {exc}"


def _redirect_rigid_group(rg, orig_occ, repl_occ) -> tuple:
    try:
        new_list = [repl_occ if _same_occurrence(rg.occurrences.item(i), orig_occ)
                    else rg.occurrences.item(i)
                    for i in range(rg.occurrences.count)]
        rg.setOccurrences(new_list)
        return True, rg.name
    except Exception as exc:
        return False, f"Rigid group '{rg.name}': {exc}"


def _redirect_contact_set(cs, orig_occ, repl_occ) -> tuple:
    try:
        ob       = cs.occurencesAndBodies
        new_list = []
        for i in range(ob.count):
            try:
                item = ob.item(i)
                new_list.append(repl_occ if _same_occurrence(item, orig_occ) else item)
            except Exception:
                pass
        cs.occurencesAndBodies = new_list
        return True, cs.name
    except Exception as exc:
        return False, f"Contact set '{cs.name}': {exc}"


# ---------------------------------------------------------------------------
# Main swap
# ---------------------------------------------------------------------------

def _do_supplant(orig_occ, repl_occ, design) -> str:
    _delete_preview_constraints()
    refs      = _mapping.get("refs") or _collect_references(orig_occ, design)
    all_items = _mapping.get("all_items", [])
    done      = _mapping.get("done", {})
    redirected: list = []
    skipped:    list = []
    mp_workaround_names: list = []  # constraints where midplane workaround was applied

    # Snapshot stable identifiers BEFORE any design changes.
    joint_snapshot:    dict = {}  # name → (token, side, tl_index)
    constraint_groups: dict = {}  # ac_name → {"ac", "tl_idx", "picks": {rel_key → done_entry}}
    for item in all_items:
        entity, side = item[0], item[1]
        try:
            if isinstance(entity, adsk.fusion.AssemblyConstraint):
                # Group by parent constraint-set name (item[7]) so the whole set is rebuilt together.
                ac_name = item[7] if len(item) > 7 else entity.name
                if ac_name not in constraint_groups:
                    tl_idx = -1
                    try:
                        tl_idx = entity.parentAssemblyConstraintSet.timelineObject.index
                    except Exception:
                        try:
                            tl_idx = entity.timelineObject.index
                        except Exception:
                            pass
                    constraint_groups[ac_name] = {"ac": entity, "tl_idx": tl_idx, "picks": {},
                                                   "rel_caches": {}}
                item_tok = _item_token(item)
                # Key by the unique item token, not the slot key: several sub-constraints in one
                # set share slot keys like "defn::entityOne" and would overwrite each other.
                rel_key  = item_tok
                if item_tok in done:
                    constraint_groups[ac_name]["picks"][rel_key] = done[item_tok]
                    if len(item) > 6 and item[6]:
                        constraint_groups[ac_name]["rel_caches"][rel_key] = item[6]
            else:
                snap = (entity.entityToken, side, entity.timelineObject.index)
                joint_snapshot[entity.name] = snap
        except Exception:
            pass

    orig_was_grounded = False
    try:
        orig_was_grounded = orig_occ.isGrounded
    except Exception:
        pass

    # === 1. Move supplanter to right before suplantee in the timeline ===
    tl = design.timeline
    try:
        orig_tl_idx = _tl_index_of(tl, orig_occ)
        repl_tl_idx = _tl_index_of(tl, repl_occ)
        if orig_tl_idx >= 0 and repl_tl_idx >= 0 and repl_tl_idx > orig_tl_idx:
            tl.item(repl_tl_idx).reorder(orig_tl_idx)
        # else: supplanter is already before suplantee or positions not found
    except Exception as e:
        skipped.append(f"Move supplanter: {e}")

    target_occ = repl_occ

    # Roll to end so target_occ geometry is accessible.
    try:
        design.timeline.markerPosition = tl.count
    except Exception:
        pass

    # === 2. Redirect joints ===
    comp_root = design.rootComponent
    sorted_joints = sorted(joint_snapshot.items(), key=lambda kv: kv[1][2], reverse=True)

    # Phase A: build all replacement joint geometries at end of timeline.
    geom_map: dict = {}  # jname → (new_geom, stored_side)
    for jname, (token, _side, _tl_idx) in sorted_joints:
        if token not in done:
            skipped.append(f"'{jname}': not mapped")
            continue
        done_entry = done[token]
        source_pt, geom_key, stored_side = done_entry[0], done_entry[1], done_entry[2]
        pick_transform = done_entry[4] if len(done_entry) > 4 else None
        lookup_pt = _pt_via_local(source_pt, pick_transform, target_occ.transform)
        if geom_key == "edge":
            equiv     = _nearest_edge_to_point(lookup_pt, target_occ)
            equiv_key = "edge"
        else:
            equiv, equiv_key = _nearest_face_to_point(lookup_pt, target_occ)
        if equiv is None:
            skipped.append(f"'{jname}': no equivalent geometry on target")
            continue
        try:
            new_geom = _build_joint_geometry(equiv, equiv_key)
        except Exception as exc:
            skipped.append(f"'{jname}': build_geom failed: {exc}")
            continue
        if new_geom is None:
            skipped.append(f"'{jname}': build_geom returned None")
            continue
        geom_map[jname] = (new_geom, stored_side)

    # Phase B: create new joint, copy motion + offset/angle/flip, delete old joint.
    phase_b_redirected: list = []
    for jname, (new_geom, stored_side) in geom_map.items():
        joint = next((comp_root.joints.item(i)
                      for i in range(comp_root.joints.count)
                      if comp_root.joints.item(i).name == jname), None)
        if joint is None:
            skipped.append(f"'{jname}': not found")
            continue
        try:
            # Capture multi-axis alignment values before delete.
            _jt_ax = None; _jt_ay = None; _jt_ox = None; _jt_oy = None
            _jt_xf = False
            try:
                p = joint.angleX
                if p is not None: _jt_ax = p.value
            except Exception: pass
            try:
                p = joint.angleY
                if p is not None: _jt_ay = p.value
            except Exception: pass
            try:
                p = joint.offsetX
                if p is not None: _jt_ox = p.value
            except Exception: pass
            try:
                p = joint.offsetY
                if p is not None: _jt_oy = p.value
            except Exception: pass
            try:
                _jt_xf = joint.isXAxisAlignmentFlipped
            except Exception: pass
            # Flip overrides from the user's palette toggle.
            _jt_token     = joint_snapshot[jname][0]
            _jt_de        = done.get(_jt_token, ())
            _jt_flip_z_ov = bool(_jt_de[6]) if len(_jt_de) > 6 and _jt_de[6] else False
            _jt_flip_x_ov = bool(_jt_de[7]) if len(_jt_de) > 7 and _jt_de[7] else False
            if stored_side == "one":
                other_geom = joint.geometryOrOriginTwo
                ji = comp_root.joints.createInput(new_geom, other_geom)
            else:
                other_geom = joint.geometryOrOriginOne
                ji = comp_root.joints.createInput(other_geom, new_geom)
            _copy_joint_motion(joint, ji)
            if _jt_flip_z_ov:
                ji.isFlipped = not ji.isFlipped
            new_joint = comp_root.joints.add(ji)
            try:
                new_joint.name = jname
            except Exception:
                pass
            joint.deleteMe()
            # Apply multi-axis rotation/offset values and X-axis flip.
            # isXAxisAlignmentFlipped requires rollTo; parameters can be set directly.
            try:
                new_joint.timelineObject.rollTo(True)
                if _jt_ax is not None:
                    try:
                        p = new_joint.angleX
                        if p is not None: p.value = _jt_ax
                    except Exception: pass
                if _jt_ay is not None:
                    try:
                        p = new_joint.angleY
                        if p is not None: p.value = _jt_ay
                    except Exception: pass
                if _jt_ox is not None:
                    try:
                        p = new_joint.offsetX
                        if p is not None: p.value = _jt_ox
                    except Exception: pass
                if _jt_oy is not None:
                    try:
                        p = new_joint.offsetY
                        if p is not None: p.value = _jt_oy
                    except Exception: pass
                _final_x_flip = _jt_xf
                if _jt_flip_x_ov:
                    _final_x_flip = not _final_x_flip
                try:
                    new_joint.isXAxisAlignmentFlipped = _final_x_flip
                except Exception: pass
            except Exception: pass
            finally:
                try:
                    design.timeline.markerPosition = tl.count
                except Exception: pass
            redirected.append(jname)
            phase_b_redirected.append((new_joint, jname))
        except Exception as exc:
            skipped.append(f"'{jname}': {exc}")

    # === 2b. Redirect assembly constraints ===
    # Each constraint feature is rebuilt relationship-by-relationship using the
    # individual picks stored per rel_key in constraint_groups[cname]["picks"].
    phase_b2_redirected: list = []
    sorted_constraints = sorted(constraint_groups.items(),
                                key=lambda kv: kv[1]["tl_idx"], reverse=True)
    for cname, cgrp in sorted_constraints:
        ac    = cgrp["ac"]
        picks = cgrp["picks"]  # rel_key → done_entry
        if not picks:
            skipped.append(f"Constraint '{cname}': not mapped")
            continue

        # Roll to to read relationships and their other-side entity data.
        # rel_rows: (k, entity_side, source_pt, geom_key, pick_transform,
        #            other_occ, other_ctr, other_key, is_mate, offset_val, is_flipped)
        rel_rows: list = []
        angle_rows: list = []
        midplane_rows: list = []  # 2F-2F midplane cases handled via workaround
        # partner_rows: data for ":b" (2nd-face) picks in 2F-2F constraints
        # (entity_side, done_entry, is_mate, offset_val, other_ctr, other_key, other_occ)
        partner_rows: list = []
        had_midplane_skip = False
        rolled = False
        try:
            ac.parentAssemblyConstraintSet.timelineObject.rollTo(True)
            rolled = True
            try:
                rels = ac.geometricRelationships
            except AttributeError:
                # Dec 2026 API: geometricRelationships moved; use rel_caches fallback below.
                rels = type('_FakeRels', (), {'count': 0, 'item': lambda self, i: None})()
            for k in range(rels.count):
                rel = rels.item(k)
                for entity_side in ("one", "two"):
                    rel_key = f"{k}::{entity_side}"
                    if rel_key not in picks:
                        continue
                    done_entry = picks[rel_key]
                    source_pt      = done_entry[0]
                    geom_key       = done_entry[1]
                    pick_transform = done_entry[4] if len(done_entry) > 4 else None
                    # Read other-side entity
                    other_raw = rel.entityTwo if entity_side == "one" else rel.entityOne
                    other_occ = None
                    other_ctr = None
                    other_key = "planar"
                    if other_raw is not None:
                        try:
                            other_occ = other_raw.assemblyContext
                        except Exception:
                            pass
                        if isinstance(other_raw, adsk.fusion.BRepFace):
                            other_ctr = _face_centroid(other_raw)
                            cls       = type(other_raw.geometry).__name__
                            other_key = ("planar" if cls == "Plane"
                                         else "cylinder" if cls == "Cylinder"
                                         else "nonplanar")
                        elif isinstance(other_raw, adsk.fusion.BRepEdge):
                            other_ctr = _edge_ref_point(other_raw)
                            other_key = "edge"
                        elif isinstance(other_raw, adsk.fusion.ConstructionPlane):
                            try:
                                _cpg3 = other_raw.geometry
                                _n3   = _cpg3.normal
                                _o3   = _cpg3.origin
                                other_ctr = adsk.core.Point3D.create(
                                    _o3.x + _n3.x, _o3.y + _n3.y, _o3.z + _n3.z)
                            except Exception:
                                other_ctr = None
                            other_key = "construction_plane"
                    is_mate     = True
                    offset_val  = 0.0
                    is_flipped  = False
                    is_midplane = False
                    try:
                        is_mate = rel.isMate
                    except Exception:
                        pass
                    _offset_threw = False
                    try:
                        param = rel.offsetOrAngle
                        if param is not None:
                            offset_val = param.value
                    except Exception:
                        _offset_threw = True
                    # isMate=False + offsetOrAngle throws → relationship type the API cannot create:
                    #   both sides planar  → 2F-2F midplane  (rcol.add creates Angle instead)
                    #   one side is edge   → tangent Face-Edge (rcol.add creates Angle instead)
                    _no_offset_unmate = not is_mate and _offset_threw
                    _skip_reason = None
                    if _no_offset_unmate and geom_key == "planar" and other_key == "planar":
                        _skip_reason = "midplane (2 Faces–2 Faces)"
                    elif _no_offset_unmate and (
                            (geom_key == "construction_plane" and other_key == "planar") or
                            (geom_key == "planar" and other_key == "construction_plane")):
                        _skip_reason = "midplane (Plane-2Faces)"
                    elif _no_offset_unmate and (geom_key == "edge" or other_key == "edge"):
                        _skip_reason = "tangent (Face–Edge)"
                    if _skip_reason:
                        is_midplane = True
                    try:
                        is_flipped = rel.isFlipped
                    except Exception:
                        pass
                    if is_midplane:
                        if _skip_reason == "tangent (Face–Edge)":
                            had_midplane_skip = True
                            midplane_rows.append({
                                'k': k,
                                'skip_reason': _skip_reason,
                                'entity_side': entity_side,
                                'source_pt': source_pt,
                                'geom_key': geom_key,
                                'pick_transform': pick_transform,
                                'other_occ': other_occ,
                                'other_ctr': other_ctr,
                                'other_key': other_key,
                                'is_flipped': is_flipped,
                            })
                            continue
                        # Plane-2 Faces and 2F-2F midplane: cannot be created via
                        # rcol.add(e1, e2, False, 0) — that creates Angle instead.
                        # Use setByTwoPlanes in a separate feature with original isFlipped.
                        _mp_world_normal = None
                        try:
                            _orig_raw = rel.entityOne if entity_side == "one" else rel.entityTwo
                            if isinstance(_orig_raw, adsk.fusion.BRepFace):
                                _orig_ctx = _orig_raw.assemblyContext
                                if _orig_ctx is not None:
                                    _mp_world_normal = _face_world_normal(_orig_raw, _orig_ctx)
                            elif isinstance(_orig_raw, adsk.fusion.ConstructionPlane):
                                _orig_ctx = _orig_raw.assemblyContext
                                _n_loc    = _orig_raw.geometry.normal
                                _tf       = _orig_ctx.transform if _orig_ctx is not None else None
                                _mp_world_normal = (
                                    _rotate_by_transform(_n_loc, _tf) if _tf is not None
                                    else adsk.core.Vector3D.create(_n_loc.x, _n_loc.y, _n_loc.z))
                        except Exception:
                            pass
                        midplane_rows.append({
                            'k': k,
                            'skip_reason': _skip_reason,
                            'entity_side': entity_side,
                            'source_pt': source_pt,
                            'geom_key': geom_key,
                            'pick_transform': pick_transform,
                            'other_occ': other_occ,
                            'other_ctr': other_ctr,
                            'other_key': other_key,
                            'is_flipped': is_flipped,
                            'orig_world_normal': _mp_world_normal,
                        })
                        continue
                    # Capture world-space normal of the orig_occ side entity so execution
                    # can auto-correct isFlipped when the equivalent has opposite orientation.
                    orig_world_normal = None
                    try:
                        orig_raw = rel.entityOne if entity_side == "one" else rel.entityTwo
                        if isinstance(orig_raw, adsk.fusion.BRepFace):
                            orig_ctx = orig_raw.assemblyContext
                            if orig_ctx is not None:
                                orig_world_normal = _face_world_normal(orig_raw, orig_ctx)
                        elif isinstance(orig_raw, adsk.fusion.ConstructionPlane):
                            orig_ctx = orig_raw.assemblyContext
                            n_loc    = orig_raw.geometry.normal
                            tf       = orig_ctx.transform if orig_ctx is not None else None
                            orig_world_normal = (
                                _rotate_by_transform(n_loc, tf) if tf is not None
                                else adsk.core.Vector3D.create(n_loc.x, n_loc.y, n_loc.z))
                    except Exception:
                        pass
                    rel_rows.append((k, entity_side, source_pt, geom_key, pick_transform,
                                     other_occ, other_ctr, other_key,
                                     is_mate, offset_val, is_flipped, orig_world_normal))
            # Collect data for ":b" partner picks (2nd face of 2F-2F)
            for rb_key in list(picks.keys()):
                if not rb_key.endswith(":b"):
                    continue
                base_key = rb_key[:-2]
                b_parts = base_key.split("::")
                if len(b_parts) != 2:
                    continue
                try:
                    k_b = int(b_parts[0])
                except ValueError:
                    continue
                entity_side_b = b_parts[1]
                done_entry_b = picks[rb_key]
                rel_b = rels.item(k_b)
                is_mate_b = False
                offset_val_b = 0.0
                try:
                    is_mate_b = rel_b.isMate
                except Exception:
                    pass
                _offset_threw_b = False
                try:
                    param_b = rel_b.offsetOrAngle
                    if param_b is not None:
                        offset_val_b = param_b.value
                except Exception:
                    _offset_threw_b = True
                # Skip partner entry if the base relationship is a 2F-2F midplane
                if not is_mate_b and _offset_threw_b:
                    continue
                other_raw_b = rel_b.entityTwo if entity_side_b == "one" else rel_b.entityOne
                other_occ_b = None
                try:
                    other_occ_b = other_raw_b.assemblyContext
                except Exception:
                    pass
                other_ctr_b = None
                try:
                    partner_other = _find_partner_plane_face(other_raw_b, other_raw_b.body)
                    if partner_other is not None:
                        other_ctr_b = _face_centroid(partner_other)
                    else:
                        other_ctr_b = _face_centroid(other_raw_b)
                except Exception:
                    try:
                        other_ctr_b = _face_centroid(other_raw_b)
                    except Exception:
                        pass
                partner_rows.append((entity_side_b, done_entry_b, is_mate_b, offset_val_b,
                                     other_ctr_b, "planar", other_occ_b))
            # --- New-API fallback: when rels.count == 0, build from rel_caches ---
            # Covers all constraint types (Tangent, Centered, Mate, Plane-2Faces).
            if rels.count == 0:
                for _na_rel_key, _na_de in picks.items():
                    _na_rc        = cgrp["rel_caches"].get(_na_rel_key, {})
                    _na_src_pt    = _na_de[0] if len(_na_de) > 0 else None
                    _na_geom_key  = _na_de[1] if len(_na_de) > 1 else "planar"
                    _na_pick_tf   = _na_de[4] if len(_na_de) > 4 else None
                    _na_other_occ = _na_rc.get("other_occ")
                    _na_other_pt  = _na_rc.get("other_pt") or _na_rc.get("other_ctr")
                    _na_other_key = _na_rc.get("other_key", "planar")
                    _na_is_mate   = _na_rc.get("is_mate", True)
                    _na_offset    = _na_rc.get("offset_val", 0.0)
                    _na_is_fl     = _na_rc.get("is_flipped", False)
                    _na_kind      = _na_rc.get("constraint_kind", "mate")
                    _na_wn        = _na_rc.get("orig_world_normal")
                    if _na_src_pt is None:
                        continue
                    _na_geom_nm = _na_rc.get("our_geom_name", "")
                    _na_attr_nm = _na_rc.get("face_attr_name", "")
                    if _na_geom_nm == "componentTwoGeometry" or _na_attr_nm == "entityTwo":
                        _na_es = "two"
                    else:
                        _na_es = "one"
                    if _na_kind == "angle":
                        angle_rows.append({
                            'k':              _na_rel_key,
                            'geom_key':       _na_geom_key,
                            'source_pt':      _na_src_pt,
                            'pick_transform': _na_pick_tf,
                            'rc':             _na_rc,
                            'done_entry':     _na_de,
                        })
                        continue
                    if _na_kind == "tangent":
                        # Tangent → addTangent via midplane_rows
                        if _na_other_occ is None or _na_other_pt is None:
                            skipped.append(
                                f"Constraint '{cname}' tangent {_na_rel_key}: "
                                f"missing other-side data")
                            continue
                        had_midplane_skip = True
                        midplane_rows.append({
                            'k':              _na_rel_key,
                            'skip_reason':    "tangent (Face–Edge)",
                            'entity_side':    _na_es,
                            'source_pt':      _na_src_pt,
                            'geom_key':       _na_geom_key,
                            'pick_transform': _na_pick_tf,
                            'other_occ':      _na_other_occ,
                            'other_ctr':      _na_other_pt,
                            'other_key':      _na_other_key,
                            'is_flipped':     _na_is_fl,
                            'done_entry':     _na_de,
                            'rc':             _na_rc,
                        })
                    elif _na_kind == "centered":
                        # Centered / Plane-2Faces → addCentered via midplane_rows
                        _na_skip_rsn = ("midplane (Plane-2Faces)"
                                        if _na_rel_key.endswith("::self")
                                        else "midplane (2 Faces–2 Faces)")
                        midplane_rows.append({
                            'k':                 _na_rel_key,
                            'skip_reason':       _na_skip_rsn,
                            'entity_side':       _na_es,
                            'source_pt':         _na_src_pt,
                            'geom_key':          _na_geom_key,
                            'pick_transform':    _na_pick_tf,
                            'other_occ':         _na_other_occ,
                            'other_ctr':         _na_other_pt,
                            'other_key':         _na_other_key,
                            'is_flipped':        _na_is_fl,
                            'orig_world_normal': _na_wn,
                            'done_entry':        _na_de,
                            'rc':                _na_rc,
                        })
                    else:
                        # Mate → standard face-to-face via rel_rows
                        if _na_other_occ is None:
                            skipped.append(
                                f"Constraint '{cname}' mate {_na_rel_key}: "
                                f"missing other-side data")
                            continue
                        rel_rows.append((_na_rel_key, _na_es, _na_src_pt, _na_geom_key,
                                         _na_pick_tf, _na_other_occ, _na_other_pt,
                                         _na_other_key, _na_is_mate, _na_offset,
                                         _na_is_fl, _na_wn, _na_de, _na_rc))
        except Exception as exc:
            skipped.append(f"Constraint '{cname}': rollTo failed: {exc}")
        finally:
            if rolled:
                try:
                    design.timeline.markerPosition = tl.count
                except Exception:
                    pass

        if not rel_rows and not midplane_rows and not angle_rows:
            skipped.append(f"Constraint '{cname}': no pickable relationships found")
            continue

        # Build new constraint input at end of timeline.
        try:
            any_redirected = False
            _GEOM_CLS = {"planar": "Plane", "cylinder": "Cylinder"}

            # --- Stage regular + partner rels before deciding how to batch them ---
            # Each entry: (e1, e2, is_mate, offset_vi, is_flipped, other_occ)
            staged_rels: list = []

            for _row in rel_rows:
                (k, entity_side, source_pt, geom_key, pick_transform,
                 other_occ, other_ctr, other_key,
                 is_mate, offset_val, is_flipped) = _row[:11]
                orig_world_normal = _row[11] if len(_row) > 11 else None
                done_entry    = _row[12] if len(_row) > 12 else picks.get(f"{k}::{entity_side}", ())
                row_rc        = _row[13] if len(_row) > 13 else None
                pick_normal   = done_entry[5] if len(done_entry) > 5 else None
                flip_override = bool(done_entry[6]) if len(done_entry) > 6 and done_entry[6] else False
                lookup_pt = _pt_via_local(source_pt, pick_transform, target_occ.transform)
                if geom_key == "edge":
                    equiv = _nearest_edge_to_point(lookup_pt, target_occ)
                elif geom_key == "construction_plane":
                    equiv = _nearest_construction_plane_to_point(lookup_pt, target_occ)
                else:
                    _gf = _GEOM_CLS.get(geom_key)
                    equiv, _ = _nearest_face_to_point(lookup_pt, target_occ, _gf)
                    if equiv is None and _gf is not None:
                        equiv, _ = _nearest_face_to_point(lookup_pt, target_occ)
                if equiv is None:
                    skipped.append(f"Constraint '{cname}' rel {k}: no equiv on target")
                    continue
                if geom_key in ("planar", "construction_plane") and pick_normal is not None and orig_world_normal is not None:
                    try:
                        if pick_normal.dotProduct(orig_world_normal) < 0:
                            is_flipped = not is_flipped
                    except Exception:
                        pass
                if flip_override:
                    is_flipped = not is_flipped
                other_equiv = None
                if other_occ is not None and other_ctr is not None:
                    adj_ctr = adsk.core.Point3D.create(other_ctr.x, other_ctr.y, other_ctr.z)
                    adj_ctr.transformBy(other_occ.transform)
                    if other_key == "edge":
                        other_equiv = _nearest_edge_to_point(adj_ctr, other_occ)
                    elif other_key == "construction_plane":
                        other_equiv = _nearest_construction_plane_to_point(adj_ctr, other_occ)
                    else:
                        _ogf = _GEOM_CLS.get(other_key)
                        other_equiv, _ = _nearest_face_to_point(adj_ctr, other_occ, _ogf)
                        if other_equiv is None and _ogf is not None:
                            other_equiv, _ = _nearest_face_to_point(adj_ctr, other_occ)
                if other_equiv is None and not (row_rc and row_rc.get("sub_ac") is not None):
                    skipped.append(f"Constraint '{cname}' rel {k}: no equiv on other")
                    continue
                e1 = equiv      if entity_side == "one" else other_equiv
                e2 = other_equiv if entity_side == "one" else equiv
                staged_rels.append((e1, e2, is_mate,
                                     adsk.core.ValueInput.createByReal(offset_val),
                                     is_flipped, other_occ, row_rc))

            # Process 2nd-face picks for 2F-2F constraints
            for (entity_side_b, done_entry_b, is_mate_b, offset_val_b,
                 other_ctr_b, other_key_b, other_occ_b) in partner_rows:
                source_pt_b   = done_entry_b[0]
                pick_tf_b     = done_entry_b[4] if len(done_entry_b) > 4 else None
                lookup_pt_b   = _pt_via_local(source_pt_b, pick_tf_b, target_occ.transform)
                equiv_b, _    = _nearest_face_to_point(lookup_pt_b, target_occ)
                if equiv_b is None:
                    skipped.append(f"Constraint '{cname}' partner: no equiv on target")
                    continue
                other_equiv_b = None
                if other_occ_b is not None and other_ctr_b is not None:
                    adj_ctr_b = adsk.core.Point3D.create(other_ctr_b.x, other_ctr_b.y, other_ctr_b.z)
                    adj_ctr_b.transformBy(other_occ_b.transform)
                    other_equiv_b, _ = _nearest_face_to_point(adj_ctr_b, other_occ_b)
                if other_equiv_b is None:
                    skipped.append(f"Constraint '{cname}' partner: no equiv on other")
                    continue
                e1_b = equiv_b       if entity_side_b == "one" else other_equiv_b
                e2_b = other_equiv_b if entity_side_b == "one" else equiv_b
                staged_rels.append((e1_b, e2_b, is_mate_b,
                                     adsk.core.ValueInput.createByReal(offset_val_b),
                                     False, other_occ_b))

            # Capture the original constraint set's timeline object NOW, before add() changes state.
            _del_pset = None
            _del_tlo  = None
            try:
                _del_pset = ac.parentAssemblyConstraintSet
                _del_tlo  = _del_pset.timelineObject
            except Exception:
                pass

            # --- Flush staged_rels: all go into one AssemblyConstraint feature.
            ci_shared   = comp_root.assemblyConstraintSets.createInput()
            rcol_shared = ci_shared.assemblyConstraintDefinitions
            shared_occs: list = []
            shared_cps:  list = []
            shared_count = 0

            # Determine which geometry name is "ours" (the replaced component).
            # The other side is read directly from the original sub-constraint definition.
            _rc_our_geom_nm  = "componentOneGeometry"
            _rc_face_attr_nm = None
            for _rc_v in cgrp["rel_caches"].values():
                if _rc_v.get("our_geom_name"):
                    _rc_our_geom_nm  = _rc_v["our_geom_name"]
                    _rc_face_attr_nm = _rc_v.get("face_attr_name")
                    break
            _rc_other_geom_nm = (
                "componentTwoGeometry" if _rc_our_geom_nm == "componentOneGeometry"
                else "componentOneGeometry"
            )
            # For defn-based Align/Mate, the other entity is entityTwo/entityOne.
            if _rc_our_geom_nm == "defn" and _rc_face_attr_nm is not None:
                _rc_other_entity_nm = (
                    "entityTwo" if _rc_face_attr_nm == "entityOne" else "entityOne"
                )
            else:
                _rc_other_entity_nm = None

            # Cache sub-ac definitions keyed by their other-side geometry type.
            _sub_defs_by_kind = {"tangent": [], "centered_cpd": [], "centered_cp": [], "mate": []}
            try:
                _parent_set = ac.parentAssemblyConstraintSet
                _psac_col = _parent_set.assemblyConstraints
                for _psac_i in range(_psac_col.count):
                    _sac = _psac_col.item(_psac_i)
                    _sdef = _sac.definition
                    _sdef_cls = type(_sdef).__name__
                    if "Tangent" in _sdef_cls:
                        _sub_defs_by_kind["tangent"].append(_sdef)
                    elif "Angle" in _sdef_cls:
                        pass
                    else:
                        _our_g = getattr(_sdef, _rc_our_geom_nm, None)
                        _ogt   = type(_our_g).__name__ if _our_g else ""
                        if "CenteredPlaneDefinition" in _ogt:
                            _sub_defs_by_kind["centered_cpd"].append(_sdef)
                        elif "ConstructionPlane" in _ogt:
                            _sub_defs_by_kind["centered_cp"].append(_sdef)
                        else:
                            _sub_defs_by_kind["mate"].append(_sdef)
            except Exception:
                pass

            for _idx, _st in enumerate(staged_rels):
                (_e1, _e2, _im, _ovi, _ifl, _oocc) = _st[:6]
                _st_rc = _st[6] if len(_st) > 6 else None
                try:
                    # This row's own sub-constraint: other-side entity and offset from its definition.
                    _own_sdef = None
                    if _st_rc is not None and _st_rc.get("sub_ac") is not None:
                        try: _own_sdef = _st_rc["sub_ac"].definition
                        except Exception: pass
                    if _own_sdef is not None and _st_rc.get("face_attr_name") in ("entityOne", "entityTwo"):
                        _own_oth, _own_one = _defn_other_entity(_st_rc)
                        if _own_oth is not None:
                            if _own_one:
                                _e2 = _own_oth
                            else:
                                _e1 = _own_oth
                        try:
                            _ovi = adsk.core.ValueInput.createByReal(_own_sdef.offset.value)
                        except Exception:
                            pass
                        _mate_sdef = None
                    else:
                        _mate_sdef = (_sub_defs_by_kind["mate"][_idx]
                                      if _idx < len(_sub_defs_by_kind["mate"]) else None)
                    if _e1 is None or _e2 is None:
                        skipped.append(f"Constraint '{cname}' rel {_idx}: other-side geometry not found")
                        continue
                    if _mate_sdef is not None:
                        _e2_orig = getattr(_mate_sdef, _rc_other_geom_nm, None)
                        if _e2_orig is None and _rc_other_entity_nm is not None:
                            # AlignAssemblyConstraintDefinition uses entityOne/entityTwo.
                            _e2_orig = getattr(_mate_sdef, _rc_other_entity_nm, None)
                            if _e2_orig is not None and _rc_face_attr_nm != "entityOne":
                                # Our face is entityTwo → other face goes in e1 slot.
                                _e1 = _e2_orig
                                _e2_orig = None
                        if _e2_orig is not None:
                            _e2 = _e2_orig
                        # Read offset from original definition (try common attribute names).
                        for _off_attr in ("distance", "offset"):
                            try:
                                _off_obj = getattr(_mate_sdef, _off_attr, None)
                                if _off_obj is not None:
                                    _off_val = (_off_obj.value
                                                if hasattr(_off_obj, "value")
                                                else float(_off_obj))
                                    _ovi = adsk.core.ValueInput.createByReal(_off_val)
                                    break
                            except Exception:
                                pass
                    _gr = rcol_shared.addAlign(_e1, _e2, _ovi)
                    if _gr is not None:
                        try: _gr.isFlipped = _ifl
                        except Exception: pass
                        shared_count += 1
                        if _oocc is not None:
                            shared_occs.append(_oocc)
                except Exception as _exc:
                    skipped.append(f"Constraint '{cname}' rel {_idx}: {_exc}")

            # Angle rows: our side found on the target by position; other side and angle from the original.
            for arow in angle_rows:
                try:
                    _a_lp = _pt_via_local(arow['source_pt'], arow.get('pick_transform'), target_occ.transform)
                    _a_gk = arow.get('geom_key', 'planar')
                    if _a_gk == 'edge':
                        _a_eq = _nearest_edge_to_point(_a_lp, target_occ)
                    elif _a_gk == 'construction_plane':
                        _a_eq = _nearest_construction_plane_to_point(_a_lp, target_occ)
                    else:
                        _a_gf = _GEOM_CLS.get(_a_gk)
                        _a_eq, _ = _nearest_face_to_point(_a_lp, target_occ, _a_gf)
                        if _a_eq is None and _a_gf is not None:
                            _a_eq, _ = _nearest_face_to_point(_a_lp, target_occ)
                    _a_oth, _a_one = _defn_other_entity(arow['rc'])
                    if _a_eq is None or _a_oth is None:
                        skipped.append(f"Constraint '{cname}' angle {arow['k']}: geometry not found")
                        continue
                    _a_de = arow.get('done_entry') or ()
                    _a_fo = bool(_a_de[6]) if len(_a_de) > 6 and _a_de[6] else False
                    _a_e1, _a_e2 = (_a_eq, _a_oth) if _a_one else (_a_oth, _a_eq)
                    if _add_angle_def(rcol_shared, _a_e1, _a_e2, arow['rc'], _a_fo,
                                      orig_occ, target_occ) is None:
                        skipped.append(f"Constraint '{cname}' angle {arow['k']}: addAngle returned None")
                        continue
                    shared_count += 1
                    try:
                        shared_occs.append(_a_oth.assemblyContext)
                    except Exception:
                        pass
                except Exception as _ae:
                    skipped.append(f"Constraint '{cname}' angle {arow['k']}: {_ae}")

            # Midplane rows (centered and tangent): use addCentered / addTangent API.
            _centered_pending = []
            for mrow in midplane_rows:
                _mrow_k = mrow['k']
                if mrow.get('skip_reason') == "tangent (Face–Edge)":
                    # Tangent: use addTangent with the user's pick.
                    try:
                        _tg_src  = mrow.get('source_pt')
                        _tg_gk   = mrow.get('geom_key', 'planar')
                        _tg_ptf  = mrow.get('pick_transform')
                        _tg_oocc = mrow.get('other_occ')
                        _tg_octr = mrow.get('other_ctr')
                        _tg_ok   = mrow.get('other_key', 'planar')
                        if _tg_src is None or _tg_octr is None or _tg_oocc is None:
                            skipped.append(
                                f"Constraint '{cname}' tangent rel {_mrow_k}: missing pick data")
                            continue
                        _lp_t = _pt_via_local(_tg_src, _tg_ptf, target_occ.transform)
                        if _tg_gk == 'edge':
                            _tg_equiv = _nearest_edge_to_point(_lp_t, target_occ)
                        elif _tg_gk == 'cylinder':
                            _tg_equiv, _ = _nearest_face_to_point(_lp_t, target_occ, "Cylinder")
                            if _tg_equiv is None:
                                _tg_equiv, _ = _nearest_face_to_point(_lp_t, target_occ)
                        else:
                            _tg_equiv, _ = _nearest_face_to_point(_lp_t, target_occ, "Plane")
                            if _tg_equiv is None:
                                _tg_equiv, _ = _nearest_face_to_point(_lp_t, target_occ)
                        # Use other-side entity from this row's own constraint definition.
                        _tg_oequiv, _tg_one = _defn_other_entity(mrow.get('rc') or {})
                        if _tg_oequiv is None:
                            _tg_one  = True
                            _tg_sdef = (_sub_defs_by_kind["tangent"][0]
                                        if _sub_defs_by_kind["tangent"] else None)
                            _tg_oequiv = (getattr(_tg_sdef, "entityTwo", None)
                                          if _tg_sdef is not None else None)
                        if _tg_oequiv is None:
                            # Fallback to proximity matching if defn unavailable.
                            _tg_adj = adsk.core.Point3D.create(
                                _tg_octr.x, _tg_octr.y, _tg_octr.z)
                            _tg_adj.transformBy(_tg_oocc.transform)
                            if _tg_ok == 'edge':
                                _tg_oequiv = _nearest_edge_to_point(_tg_adj, _tg_oocc)
                            elif _tg_ok == 'cylinder':
                                _tg_oequiv, _ = _nearest_face_to_point(
                                    _tg_adj, _tg_oocc, "Cylinder")
                                if _tg_oequiv is None:
                                    _tg_oequiv, _ = _nearest_face_to_point(_tg_adj, _tg_oocc)
                            else:
                                _tg_oequiv, _ = _nearest_face_to_point(_tg_adj, _tg_oocc)
                        if _tg_equiv is None or _tg_oequiv is None:
                            skipped.append(
                                f"Constraint '{cname}' tangent rel {_mrow_k}: "
                                f"could not find equivalent faces/edges")
                            continue
                        _tg_gr = (rcol_shared.addTangent(_tg_equiv, _tg_oequiv) if _tg_one
                                  else rcol_shared.addTangent(_tg_oequiv, _tg_equiv))
                        if _tg_gr is not None:
                            _tg_is_fl = mrow.get('is_flipped', False)
                            _tg_es    = mrow.get('entity_side', 'one')
                            _tg_de    = mrow.get('done_entry') or picks.get(f"{_mrow_k}::{_tg_es}", ())
                            _tg_fo    = bool(_tg_de[6]) if len(_tg_de) > 6 and _tg_de[6] else False
                            if _tg_fo:
                                _tg_is_fl = not _tg_is_fl
                            try:
                                _tg_gr.isFlipped = _tg_is_fl
                            except Exception:
                                pass
                            shared_count += 1
                            shared_occs.append(_tg_oocc)
                        else:
                            skipped.append(
                                f"Constraint '{cname}' tangent rel {_mrow_k}: addTangent returned None")
                    except Exception as _te:
                        skipped.append(f"Constraint '{cname}' tangent rel {_mrow_k}: {_te}")
                    continue
                # Centered: defer for grouped CenteredPlaneDefinition processing below.
                _centered_pending.append(mrow)
                continue

            # --- 2F-2F centered: group planeOne+planeTwo into CenteredPlaneDefinitions ---
            _2f2f_by_occ = {}
            _plane2f_pending = []
            for _cmr in _centered_pending:
                _occ_c = _cmr.get('other_occ')
                if 'Plane-2Faces' in _cmr.get('skip_reason', ''):
                    _plane2f_pending.append(_cmr)
                else:
                    # Group the two face picks of each 2F-2F sub-constraint together. all_items holds
                    # the sub_ac objects, so id() is stable; fall back to the other occurrence's name.
                    _cmr_sac = (_cmr.get('rc') or {}).get('sub_ac')
                    if _cmr_sac is not None:
                        _ok_c = f"sac_{id(_cmr_sac)}"
                    else:
                        try:
                            _ok_c = _occ_c.name if _occ_c is not None else "__none__"
                        except Exception:
                            _ok_c = id(_occ_c) if _occ_c is not None else 0
                    if _ok_c not in _2f2f_by_occ:
                        _2f2f_by_occ[_ok_c] = (_occ_c, [])
                    _2f2f_by_occ[_ok_c][1].append(_cmr)

            for _, (_2f_occ, _2f_pair) in _2f2f_by_occ.items():
                try:
                    if len(_2f_pair) < 2:
                        skipped.append(
                            f"Constraint '{cname}' 2F-2F: only {len(_2f_pair)} face(s), need 2")
                        continue
                    _2f_pair.sort(key=lambda r: (r.get('rc') or {}).get('face_attr_name', ''))
                    _mr1, _mr2 = _2f_pair[0], _2f_pair[1]
                    _lp1 = _pt_via_local(_mr1['source_pt'], _mr1.get('pick_transform'), target_occ.transform)
                    _lp2 = _pt_via_local(_mr2['source_pt'], _mr2.get('pick_transform'), target_occ.transform)
                    _f1t, _ = _nearest_face_to_point(_lp1, target_occ, "Plane")
                    if _f1t is None: _f1t, _ = _nearest_face_to_point(_lp1, target_occ)
                    _f2t, _ = _nearest_face_to_point(_lp2, target_occ, "Plane")
                    if _f2t is None: _f2t, _ = _nearest_face_to_point(_lp2, target_occ)
                    if None in (_f1t, _f2t):
                        skipped.append(
                            f"Constraint '{cname}' 2F-2F: target faces not found "
                            f"(t:{_f1t is not None},{_f2t is not None})")
                        continue
                    # Our side: new CenteredPlaneDefinition from equiv faces on target_occ.
                    _cpd_t = adsk.fusion.AssemblyConstraintCenteredPlaneDefinition.create(
                        _f1t, _f2t)
                    # Other side: take the original CenteredPlaneDefinition from this sub-constraint.
                    _2f_rc   = _mr1.get('rc') or {}
                    _2f_sdef = None
                    if _2f_rc.get('sub_ac') is not None:
                        try: _2f_sdef = _2f_rc['sub_ac'].definition
                        except Exception: pass
                    if _2f_sdef is None and _sub_defs_by_kind["centered_cpd"]:
                        _2f_sdef = _sub_defs_by_kind["centered_cpd"][0]
                    _2f_our_nm = _2f_rc.get('our_geom_name', _rc_our_geom_nm)
                    _2f_oth_nm = ("componentTwoGeometry" if _2f_our_nm == "componentOneGeometry"
                                  else "componentOneGeometry")
                    _cpd_o = (getattr(_2f_sdef, _2f_oth_nm, None)
                              if _2f_sdef is not None else None)
                    if _cpd_o is None:
                        skipped.append(f"Constraint '{cname}' 2F-2F: original other-side defn not found")
                        continue
                    _2f_occ = _mr1.get('other_occ')
                    _cn_gr = (rcol_shared.addCentered(_cpd_t, _cpd_o)
                              if _2f_our_nm == "componentOneGeometry"
                              else rcol_shared.addCentered(_cpd_o, _cpd_t))
                    if _cn_gr is not None:
                        _2f_fo = any(len(r.get('done_entry') or ()) > 6 and r['done_entry'][6]
                                     for r in (_mr1, _mr2))
                        try: _cn_gr.isFlipped = bool(_2f_sdef.isFlipped) != _2f_fo
                        except Exception: pass
                        shared_count += 1
                        shared_occs.append(_2f_occ)
                    else:
                        skipped.append(f"Constraint '{cname}' 2F-2F: addCentered returned None")
                except Exception as _2fe:
                    skipped.append(f"Constraint '{cname}' 2F-2F: {_2fe}")

            # --- Plane-2Faces: addCentered(CP, CenteredPlaneDefinition(wall1, wall2)) ---
            for _pmr in _plane2f_pending:
                try:
                    _pm_src = _pmr.get('source_pt')
                    _pm_ptf = _pmr.get('pick_transform')
                    _pm_occ = _pmr.get('other_occ')
                    _pm_ctr = _pmr.get('other_ctr')
                    if _pm_src is None or _pm_occ is None or _pm_ctr is None:
                        skipped.append(f"Constraint '{cname}' Plane-2Faces: missing data")
                        continue
                    _pm_lp = _pt_via_local(_pm_src, _pm_ptf, target_occ.transform)
                    _pm_cp = _nearest_construction_plane_to_point(_pm_lp, target_occ)
                    if _pm_cp is None:
                        _pm_cp, _ = _nearest_face_to_point(_pm_lp, target_occ, "Plane")
                    if _pm_cp is None:
                        _pm_cp, _ = _nearest_face_to_point(_pm_lp, target_occ)
                    if _pm_cp is None:
                        skipped.append(f"Constraint '{cname}' Plane-2Faces: no CP/face on target")
                        continue
                    # Other side: take the original CenteredPlaneDefinition (both walls) from this sub-constraint.
                    _pm_rc   = _pmr.get('rc') or {}
                    _pm_sdef = None
                    if _pm_rc.get('sub_ac') is not None:
                        try: _pm_sdef = _pm_rc['sub_ac'].definition
                        except Exception: pass
                    if _pm_sdef is None and _sub_defs_by_kind["centered_cp"]:
                        _pm_sdef = _sub_defs_by_kind["centered_cp"][0]
                    _pm_our_nm = _pm_rc.get('our_geom_name', _rc_our_geom_nm)
                    _pm_oth_nm = ("componentTwoGeometry" if _pm_our_nm == "componentOneGeometry"
                                  else "componentOneGeometry")
                    _pm_cpd = (getattr(_pm_sdef, _pm_oth_nm, None)
                               if _pm_sdef is not None else None)
                    if _pm_cpd is None:
                        skipped.append(
                            f"Constraint '{cname}' Plane-2Faces: original other-side defn not found")
                        continue
                    _cn_gr = (rcol_shared.addCentered(_pm_cp, _pm_cpd)
                              if _pm_our_nm == "componentOneGeometry"
                              else rcol_shared.addCentered(_pm_cpd, _pm_cp))
                    if _cn_gr is not None:
                        _pm_de = _pmr.get('done_entry') or ()
                        _pm_fo = len(_pm_de) > 6 and bool(_pm_de[6])
                        try: _cn_gr.isFlipped = bool(_pm_sdef.isFlipped) != _pm_fo
                        except Exception: pass
                        shared_count += 1
                        shared_occs.append(_pm_occ)
                    else:
                        skipped.append(
                            f"Constraint '{cname}' Plane-2Faces: addCentered returned None")
                except Exception as _pme:
                    skipped.append(f"Constraint '{cname}' Plane-2Faces: {_pme}")

            if shared_count > 0:
                _ac_sh = comp_root.assemblyConstraintSets.add(ci_shared)
                if _ac_sh is None:
                    skipped.append(f"Constraint '{cname}': add() returned None for main rels")
                else:
                    try: _ac_sh.name = cname
                    except Exception: pass
                    any_redirected = True
                    phase_b2_redirected.append((_ac_sh, cname, shared_occs, shared_cps))

            if not any_redirected:
                skipped.append(f"Constraint '{cname}': could not build any relationships")
                continue

            # Dec 2026 API: TimelineObject has no deleteMe(); call it on the set directly.
            if _del_pset is not None:
                try: _del_pset.deleteMe()
                except Exception:
                    try: ac.deleteMe()
                    except Exception: pass
            else:
                try: ac.deleteMe()
                except Exception: pass
            redirected.append(cname)
        except Exception as exc:
            skipped.append(f"Constraint '{cname}': {exc}")

    # === Phase C: move new joints/constraints near their last dependency ===
    for new_j, jname in phase_b_redirected:
        if new_j is None:
            skipped.append(f"PhaseC '{jname}': joint not found")
            continue
        max_dep = -1
        for attr in ("occurrenceOne", "occurrenceTwo"):
            try:
                occ = getattr(new_j, attr)
                if occ is not None:
                    idx = _tl_index_of(tl, occ)
                    if idx > max_dep:
                        max_dep = idx
            except Exception:
                pass
        if max_dep < 0:
            skipped.append(f"PhaseC '{jname}': could not find occurrence positions")
            continue
        target_before = max_dep + 1
        try:
            new_j_idx = new_j.timelineObject.index
            if new_j_idx > target_before and target_before < tl.count:
                tl.item(new_j_idx).reorder(target_before)
        except Exception as exc:
            skipped.append(f"PhaseC '{jname}': reorder failed: {exc}")

    for new_ac, cname, other_occs, cps in phase_b2_redirected:
        if new_ac is None:
            skipped.append(f"PhaseC constraint '{cname}': not found")
            continue
        max_dep = -1
        # Use the occurrences we tracked during Phase B: target_occ + other_occs
        for dep_occ in [target_occ] + other_occs:
            try:
                idx = _tl_index_of(tl, dep_occ)
                if idx > max_dep:
                    max_dep = idx
            except Exception:
                pass
        if max_dep < 0:
            continue
        target_before = max_dep + 1
        try:
            # If CPs were created for the midplane workaround, reorder them first.
            # The constraint depends on the CPs, so moving the constraint past the CP fails.
            cp_offset = 0
            for cp in cps:
                try:
                    cp_idx = cp.timelineObject.index
                    dest = target_before + cp_offset
                    if cp_idx > dest and dest < tl.count:
                        tl.item(cp_idx).reorder(dest)
                        cp_offset += 1
                except Exception:
                    pass
            new_ac_idx = new_ac.timelineObject.index
            ac_target = target_before + cp_offset
            if new_ac_idx > ac_target and ac_target < tl.count:
                tl.item(new_ac_idx).reorder(ac_target)
        except Exception as exc:
            skipped.append(f"PhaseC constraint '{cname}': reorder failed: {exc}")

    # === 3. Auto-redirect non-joint references ===
    for joint, side in refs["as_built_joints"]:
        ok, detail = _redirect_as_built_joint(joint, side, target_occ)
        (redirected if ok else skipped).append(detail)

    for rg in refs["rigid_groups"]:
        ok, detail = _redirect_rigid_group(rg, orig_occ, target_occ)
        (redirected if ok else skipped).append(detail)

    for cs in refs["contact_sets"]:
        ok, detail = _redirect_contact_set(cs, orig_occ, target_occ)
        (redirected if ok else skipped).append(detail)

    # === 4. Delete original ===
    try:
        orig_occ.deleteMe()
    except Exception as e:
        skipped.append(f"Delete original: {e}")

    # Ground the replacement after the original is gone to avoid grounding conflicts.
    if orig_was_grounded:
        try:
            target_occ.isGrounded = True
            redirected.append("Grounded replacement")
        except Exception as e:
            skipped.append(f"Ground: {e}")

    lines = ["Supplant complete.", f"  Redirected: {len(redirected)}"]
    if mp_workaround_names:
        lines.append(f"  Midplane workarounds ({len(mp_workaround_names)}): "
                     f"{', '.join(mp_workaround_names)}")
    if skipped:
        lines.append(f"  Needs manual fix ({len(skipped)}):")
        for s in skipped:
            lines.append(f"    • {s}")
    return "\n".join(lines)
