"""Groma: construction planes, axes and points the way Creo makes them.

Named after the Roman surveyor's staff used to set out lines and right angles.

Pick up to three references; each gets a constraint (Through, Offset, Parallel, Normal, Angle, Tangent, Midplane,
Center, On). When the references fully define the datum it is previewed, and Create builds it as ordinary parametric
Fusion construction features. Where no single Fusion feature can express the combination, hidden helper planes and
axes are built first and grouped with the result in the timeline, so it still follows the model when it changes.

Python owns all the rules (what each reference may do, defaults, what is fully defined, how it is built). The palette
only shows what it is sent and reports clicks back.
"""

import json
import math
import os
import pathlib
import traceback
from itertools import permutations

import adsk.core
import adsk.fusion

COMMAND_ID = 'ConFusionGromaCmd'          # never rename: Fusion keys toolbar customisations by command id
COMMAND_RUN_ID = 'ConFusionGromaRunCmd'
PALETTE_ID = 'ConFusionGromaPalette'
PALETTE_TITLE = 'Groma'
PANEL_ID = 'ConstructionPanel'
MAX_REFS = 3

_retained = []
_palette = None
_ph = None
_run_handler = None
_run_pending = {}
_cg = {'group': None}

_state = {
    'datum': 'plane',          # plane | axis | point
    'refs': [],                # dicts: entity, kind, name, constraint, auto, value
    'name': '',
    'picking': False,
    'note': '',                # last result message, shown once
}

# --- reference kinds and constraints --------------------------------------------------------------------------------------

THROUGH, OFFSET, PARALLEL, NORMAL, ANGLE, MIDPLANE, TANGENT, CENTER, ON = (
    'Through', 'Offset', 'Parallel', 'Normal', 'Angle', 'Midplane', 'Tangent', 'Center', 'On')

KIND_LABEL = {'plane': 'Plane', 'line': 'Straight edge', 'point': 'Point', 'cyl': 'Cylinder', 'circle': 'Circular edge',
              'curve': 'Curve', 'sphere': 'Sphere', 'other': 'Unsupported'}
KIND_WORDS = {'plane': 'a plane or flat face', 'line': 'a straight edge or axis', 'point': 'a point or vertex',
              'cyl': 'a cylindrical face', 'circle': 'a circular edge', 'curve': 'an edge or curve', 'sphere': 'a sphere'}

# What each reference may do, per datum type. The first entry is the default.
ALLOWED = {
    'plane': {'plane': [OFFSET, THROUGH, PARALLEL, NORMAL, ANGLE, MIDPLANE], 'line': [THROUGH, PARALLEL, NORMAL],
              'point': [THROUGH], 'cyl': [THROUGH, TANGENT, PARALLEL, NORMAL], 'circle': [THROUGH, CENTER],
              'sphere': [CENTER], 'curve': [NORMAL]},
    'axis': {'line': [THROUGH, PARALLEL, NORMAL], 'plane': [NORMAL, THROUGH, PARALLEL], 'point': [THROUGH],
             'cyl': [THROUGH, PARALLEL, NORMAL], 'circle': [CENTER, NORMAL, TANGENT], 'sphere': [CENTER], 'curve': [TANGENT]},
    'point': {'point': [ON], 'line': [ON], 'curve': [ON], 'plane': [ON], 'circle': [CENTER], 'sphere': [CENTER],
              'cyl': [THROUGH]},
}

CONSTRAINT_HELP = {
    THROUGH: 'passes through it', OFFSET: 'parallel, at a distance', PARALLEL: 'parallel to it',
    NORMAL: 'at right angles to it', ANGLE: 'at an angle to it', MIDPLANE: 'halfway between two planes',
    TANGENT: 'touches it', CENTER: 'at its centre', ON: 'lies on it',
}


# Wording that depends on what the reference is (the palette shows "The <datum> <help>.")
HELP_OVERRIDE = {
    ('axis', 'circle', CENTER): 'passes through its centre',
    ('axis', 'circle', NORMAL): "square to it, through its centre (the circle's own axis)",
    ('axis', 'sphere', CENTER): 'passes through its centre',
    ('plane', 'circle', CENTER): 'passes through its centre',
    ('plane', 'sphere', CENTER): 'passes through its centre',
}


def _help(datum, kind, c):
    return HELP_OVERRIDE.get((datum, kind, c), CONSTRAINT_HELP[c])


def _units():
    try:
        des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
        return des.unitsManager.defaultLengthUnits or 'mm'
    except Exception:
        return 'mm'


def _default_value(value_kind):
    return {'length': f'10 {_units()}', 'angle': '30 deg', 'ratio': '0.5'}.get(value_kind, '')


# --- geometry: what a picked entity is, in world space ---------------------------------------------------------------------

def _v(p):
    return adsk.core.Vector3D.create(p.x, p.y, p.z)


def _vec(a, b):
    return adsk.core.Vector3D.create(b.x - a.x, b.y - a.y, b.z - a.z)


def _add(p, v, s=1.0):
    return adsk.core.Point3D.create(p.x + v.x * s, p.y + v.y * s, p.z + v.z * s)


def _unit(v):
    v = v.copy()
    if v.length < 1e-12:
        return None
    v.normalize()
    return v


def _cross(a, b):
    return a.crossProduct(b)


def _dot(a, b):
    return a.dotProduct(b)


def _perp_part(v, u):
    """v without its component along unit u."""
    w = v.copy()
    k = _dot(v, u)
    return adsk.core.Vector3D.create(w.x - u.x * k, w.y - u.y * k, w.z - u.z * k)


def _rotate(v, u, ang):
    """Rotate v about unit axis u by ang radians (Rodrigues)."""
    c, s = math.cos(ang), math.sin(ang)
    uxv = _cross(u, v)
    k = _dot(u, v) * (1 - c)
    return adsk.core.Vector3D.create(v.x * c + uxv.x * s + u.x * k, v.y * c + uxv.y * s + u.y * k,
                                     v.z * c + uxv.z * s + u.z * k)


def _parallel(a, b, tol=1e-6):
    return _cross(a, b).length < tol


def _point_line_dist(p, o, u):
    return _perp_part(_vec(o, p), u).length


def _geom_of(entity):
    """(kind, geometry dict) for a picked entity, world coordinates. Proxies already report assembly-context geometry."""
    try:
        if isinstance(entity, adsk.fusion.BRepFace):
            g = entity.geometry
            st = g.surfaceType
            if st == adsk.core.SurfaceTypes.PlaneSurfaceType:
                n = _unit(g.normal)
                if entity.isParamReversed:
                    n.scaleBy(-1)
                return 'plane', {'o': entity.pointOnFace, 'n': n}
            if st in (adsk.core.SurfaceTypes.CylinderSurfaceType, adsk.core.SurfaceTypes.ConeSurfaceType):
                return 'cyl', {'o': g.origin, 'u': _unit(g.axis), 'r': getattr(g, 'radius', 0.0)}
            if st == adsk.core.SurfaceTypes.SphereSurfaceType:
                return 'sphere', {'c': g.origin, 'r': g.radius}
            return 'other', {}
        if isinstance(entity, adsk.fusion.ConstructionPlane):
            g = entity.geometry
            return 'plane', {'o': g.origin, 'n': _unit(g.normal)}
        if isinstance(entity, adsk.fusion.ConstructionAxis):
            g = entity.geometry
            return 'line', {'o': g.origin, 'u': _unit(g.direction), 'a': g.origin, 'b': None}
        if isinstance(entity, (adsk.fusion.BRepVertex, adsk.fusion.ConstructionPoint)):
            return 'point', {'p': entity.geometry}
        if isinstance(entity, adsk.fusion.SketchPoint):
            return 'point', {'p': entity.worldGeometry}
        if isinstance(entity, adsk.fusion.BRepEdge):
            g = entity.geometry
            ct = g.curveType
            if ct == adsk.core.Curve3DTypes.Line3DCurveType:
                a, b = g.startPoint, g.endPoint
                return 'line', {'o': a, 'u': _unit(_vec(a, b)), 'a': a, 'b': b}
            if ct in (adsk.core.Curve3DTypes.Circle3DCurveType, adsk.core.Curve3DTypes.Arc3DCurveType):
                return 'circle', {'c': g.center, 'n': _unit(g.normal), 'r': g.radius}
            return 'curve', {'ev': entity.evaluator}
        if isinstance(entity, adsk.fusion.SketchLine):
            g = entity.worldGeometry
            a, b = g.startPoint, g.endPoint
            return 'line', {'o': a, 'u': _unit(_vec(a, b)), 'a': a, 'b': b}
        if isinstance(entity, (adsk.fusion.SketchArc, adsk.fusion.SketchCircle)):
            g = entity.worldGeometry
            return 'circle', {'c': g.center, 'n': _unit(g.normal), 'r': g.radius}
        if isinstance(entity, adsk.fusion.SketchCurve):
            return 'curve', {'ev': entity.worldGeometry.evaluator}
    except Exception:
        pass
    return 'other', {}


def _name_of(entity):
    """Short label: what it is and whose it is."""
    try:
        if hasattr(entity, 'name') and isinstance(entity, (adsk.fusion.ConstructionPlane, adsk.fusion.ConstructionAxis,
                                                           adsk.fusion.ConstructionPoint)):
            return entity.name
        owner = ''
        body = getattr(entity, 'body', None)
        if body is not None:
            owner = body.name
        sk = getattr(entity, 'parentSketch', None)
        if sk is not None:
            owner = sk.name
        occ = getattr(entity, 'assemblyContext', None)
        if occ is not None:
            owner = f'{owner} ({occ.name})' if owner else occ.name
        return owner
    except Exception:
        return ''


# --- rules: which combinations define a datum, and how ---------------------------------------------------------------------
# Each rule: (datum, pattern of (kind, constraint), name). The solver matches the references against the patterns in
# any order; a strict subset of a pattern means "needs more".

RULES = [
    # planes
    ('plane', (('plane', OFFSET),), 'offset'),
    ('plane', (('plane', THROUGH),), 'coincident'),
    ('plane', (('plane', PARALLEL), ('point', THROUGH)), 'parallel_point'),
    ('plane', (('plane', PARALLEL), ('line', THROUGH)), 'parallel_line'),
    ('plane', (('line', THROUGH), ('plane', ANGLE)), 'line_angle'),
    ('plane', (('line', THROUGH), ('plane', NORMAL)), 'line_normal'),
    ('plane', (('line', THROUGH), ('point', THROUGH)), 'line_point'),
    ('plane', (('line', THROUGH), ('line', THROUGH)), 'two_lines'),
    ('plane', (('point', THROUGH), ('point', THROUGH), ('point', THROUGH)), 'three_points'),
    ('plane', (('plane', NORMAL), ('point', THROUGH), ('point', THROUGH)), 'normal_two_points'),
    ('plane', (('plane', MIDPLANE), ('plane', MIDPLANE)), 'midplane'),
    ('plane', (('cyl', TANGENT), ('plane', ANGLE)), 'tangent_angle'),
    ('plane', (('cyl', TANGENT), ('plane', PARALLEL)), 'tangent_angle'),
    ('plane', (('cyl', TANGENT), ('plane', NORMAL)), 'tangent_angle'),
    ('plane', (('cyl', TANGENT), ('point', THROUGH)), 'tangent_point'),
    ('plane', (('cyl', THROUGH), ('plane', ANGLE)), 'cyl_angle'),
    ('plane', (('cyl', THROUGH), ('plane', PARALLEL)), 'cyl_angle'),
    ('plane', (('cyl', THROUGH), ('plane', NORMAL)), 'cyl_angle'),
    ('plane', (('cyl', THROUGH), ('point', THROUGH)), 'cyl_point'),
    ('plane', (('cyl', THROUGH), ('line', THROUGH)), 'cyl_line'),
    ('plane', (('cyl', THROUGH), ('cyl', THROUGH)), 'two_cyls'),
    ('plane', (('curve', NORMAL), ('point', THROUGH)), 'normal_curve_point'),
    ('plane', (('line', NORMAL), ('point', THROUGH)), 'normal_curve_point'),
    ('plane', (('curve', NORMAL),), 'normal_curve_ratio'),
    ('plane', (('line', NORMAL),), 'normal_curve_ratio'),
    ('plane', (('circle', THROUGH),), 'circle_plane'),
    ('plane', (('point', THROUGH), ('point', THROUGH), ('plane', ANGLE)), 'points_angle'),
    # axes
    ('axis', (('line', THROUGH),), 'ax_line'),
    ('axis', (('cyl', THROUGH),), 'ax_cyl'),
    ('axis', (('circle', NORMAL),), 'ax_circle'),
    ('axis', (('plane', THROUGH), ('plane', THROUGH)), 'ax_two_planes'),
    ('axis', (('point', THROUGH), ('point', THROUGH)), 'ax_two_points'),
    ('axis', (('plane', NORMAL), ('point', THROUGH)), 'ax_normal_point'),
    ('axis', (('line', PARALLEL), ('point', THROUGH)), 'ax_parallel_point'),
    ('axis', (('line', NORMAL), ('point', THROUGH)), 'ax_normal_line_point'),
    ('axis', (('curve', TANGENT), ('point', THROUGH)), 'ax_tangent_point'),
    ('axis', (('circle', TANGENT), ('point', THROUGH)), 'ax_tangent_point'),
    # points
    ('point', (('point', ON),), 'pt_point'),
    ('point', (('circle', CENTER),), 'pt_center'),
    ('point', (('sphere', CENTER),), 'pt_center'),
    ('point', (('line', ON), ('plane', ON)), 'pt_line_plane'),
    ('point', (('line', ON), ('line', ON)), 'pt_two_lines'),
    ('point', (('plane', ON), ('plane', ON), ('plane', ON)), 'pt_three_planes'),
    ('point', (('line', ON),), 'pt_ratio'),
    ('point', (('curve', ON),), 'pt_ratio'),
    ('point', (('cyl', THROUGH), ('plane', ON)), 'pt_cyl_plane'),
    ('point', (('cyl', THROUGH), ('line', ON)), 'pt_cyl_line'),
    ('point', (('cyl', THROUGH), ('cyl', THROUGH)), 'pt_two_cyls'),
]

# Rules whose single reference also makes sense as the start of a bigger combination: alone they still count as defined.
# (A line Normal alone = plane along it at a ratio; a line On alone = point along it.)


def _value_kind(datum, ref, refs):
    k, c = ref['kind'], ref['constraint']
    if datum == 'plane':
        if c == OFFSET:
            return 'length'
        if c == ANGLE:
            return 'angle'
        if c == NORMAL and k in ('curve', 'line') and len(refs) == 1:
            return 'along'
    if datum == 'point' and c == ON and k in ('line', 'curve') and len(refs) == 1:
        return 'along'
    return None


def _edge_len(ref):
    """Length of an edge, sketch line or curve (cm), or None for a construction axis."""
    g = ref['g']
    if ref['kind'] == 'line':
        return g['a'].distanceTo(g['b']) if g.get('b') is not None else None
    ev = g['ev']
    ok, p0, p1 = ev.getParameterExtents()
    ok, total = ev.getLengthAtParameter(p0, p1)
    return total


def _fmt_len(cm):
    """A length in the model's units, rounded for reading: '23.16 mm'."""
    try:
        um = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct).unitsManager
        units = um.defaultLengthUnits
        return f'{round(um.convert(cm, "cm", units), 2):g} {units}'
    except Exception:
        return f'{round(cm * 10, 2):g} mm'


def _along(ref):
    """(point, tangent) at the reference's distance along its edge, from the start or the end, or a message."""
    total = _edge_len(ref)
    if total is None:
        return 'Pick an edge or sketch line: an axis has no ends to measure from.'
    d = _val(ref, 'cm')
    if d is None:
        return 'The distance is not a valid expression.'
    if d < -1e-9 or d > total + 1e-9:
        return f'The distance must be between 0 and {_fmt_len(total)} (the length of the edge).'
    s_ = total - d if ref.get('from_end') else d
    g = ref['g']
    if ref['kind'] == 'line':
        return _add(g['a'], g['u'], s_), g['u']
    q, t = _curve_at(g['ev'], ratio=s_ / total if total > 0 else 0)
    return q, t


def _retune():
    """Creo-style defaults: references the user hasn't set themselves get the constraint that makes sense with the rest."""
    datum, refs = _state['datum'], _state['refs']
    kinds = [r['kind'] for r in refs]
    n = {k: kinds.count(k) for k in set(kinds)}
    # a circle or sphere used by its centre counts as a point for the defaults below
    for r in refs:
        if r['kind'] == 'sphere' or r['kind'] == 'circle' and (
                r['constraint'] == CENTER or (r['auto'] or not r['constraint']) and (datum == 'axis' or len(refs) > 1)):
            n['point'] = n.get('point', 0) + 1
    for r in refs:
        allowed = ALLOWED[datum].get(r['kind'], [])
        if not allowed:
            r['constraint'] = ''
            continue
        if not r['auto'] and r['constraint'] in allowed:
            continue
        c = allowed[0]
        k = r['kind']
        if datum == 'plane':
            if k == 'plane':
                if n.get('plane', 0) >= 2 and len(refs) == 2:
                    c = MIDPLANE
                elif n.get('plane', 0) >= 2 and n.get('point', 0):
                    c = NORMAL                       # through a point, square to both planes
                elif n.get('plane', 0) == 1 and n.get('point', 0) == 2:
                    c = NORMAL
                elif n.get('line', 0) or n.get('cyl', 0):
                    c = NORMAL if n.get('line', 0) else PARALLEL
                elif n.get('point', 0):
                    c = PARALLEL
            elif k == 'circle' and len(refs) > 1:
                c = CENTER                           # with other references the circle's centre is what's wanted
            elif k == 'line' and n.get('point', 0) and len(refs) == 3:
                c = PARALLEL                         # a point plus two more: the edges orient it, the point places it
        elif datum == 'axis':
            if k == 'plane':
                if n.get('plane', 0) >= 2:
                    c = PARALLEL if n.get('point', 0) else THROUGH
                else:
                    c = NORMAL
            elif k == 'line':
                c = PARALLEL if n.get('point', 0) else THROUGH
            elif k == 'cyl' and n.get('point', 0):
                c = PARALLEL
        r['constraint'] = c
    for r in refs:
        vk = _value_kind(datum, r, refs)
        if vk and (r.get('value_kind') != vk or not r.get('value')):
            r['value'] = _default_value(vk)
            if vk == 'along':                         # start halfway along, in the model's units
                total = _edge_len(r)
                r['value'] = _fmt_len(total / 2) if total else '0'
                r['from_end'] = False
        r['value_kind'] = vk


def _match():
    """('ok', rule, ordered refs) | ('need', [suggestions]) | ('bad', message) | ('empty', '')."""
    datum, refs = _state['datum'], _state['refs']
    if not refs:
        return 'empty', None, None
    bad = [r for r in refs if r['kind'] not in ALLOWED[datum]]
    if bad:
        return 'bad', f"{KIND_LABEL[bad[0]['kind']]} can't be used for a {datum}.", None
    sig = [(r['kind'], r['constraint']) for r in refs]
    for d, pattern, name in RULES:
        if d != datum or len(pattern) != len(sig):
            continue
        for perm in permutations(range(len(refs))):
            if all(sig[perm[i]] == pattern[i] for i in range(len(pattern))):
                return 'ok', name, [refs[perm[i]] for i in range(len(pattern))]
    gen = _general(datum, refs)
    if gen is not None and gen[0] == 'ok':
        return gen
    # A strict subset of some pattern: tell them what else would finish it.
    needs = []
    for d, pattern, name in RULES:
        if d != datum or len(pattern) <= len(sig):
            continue
        rest = list(pattern)
        ok = True
        for s in sig:
            if s in rest:
                rest.remove(s)
            else:
                ok = False
                break
        if ok:
            words = ' and '.join(f'{KIND_WORDS[k]} ({c})' for k, c in rest)
            if words not in needs:
                needs.append(words)
    if gen is not None and gen[0] == 'need':
        # the general hint already covers Through/Parallel/Normal; only add the special ones (Angle, Tangent...)
        special = ('(Angle)', '(Tangent)', '(Midplane)', '(Offset)', '(On)', '(Center)')
        needs = gen[1] + [w for w in needs if w not in gen[1] and any(t in w for t in special)]
    if needs:
        if datum == 'axis' and any(r['kind'] == 'circle' and r['constraint'] == CENTER for r in refs):
            needs = needs[:3] + ["or set the circular edge to Normal for the circle's own axis"]
        return 'need', needs[:4], None
    if gen is not None and gen[0] == 'bad':
        return gen
    article = 'an' if datum == 'axis' else 'a'
    for i, r in enumerate(refs):
        if any(d == datum and len(pat) == 1 and pat[0] == (r['kind'], r['constraint']) for d, pat, _ in RULES):
            return 'bad', (f'Reference {i + 1} ({r["constraint"]}) already defines the {datum} on its own. '
                           f'Remove the others or change its constraint.'), None
    return 'bad', f'These references and constraints do not define {article} {datum}. Change a constraint or remove a reference.', None


# --- general combinations --------------------------------------------------------------------------------------------------
# Anything the RULES table doesn't list but that is made only of Through / Parallel / Normal / Center references is solved
# here. A plane is its normal (two degrees of freedom) plus one point on it; an axis is its direction plus one point.
# Each reference says "the normal/direction IS this" (eq), "is square to this" (perp), or gives a point. Two independent
# perps or one eq fix the direction; a point fixes the position; every reference must agree with the result. The plan
# records the cheapest way to build it from Fusion features, with hidden helpers where needed.

_plan = {}
GTOL = 1e-5


def _ref_point(r):
    g = r['g']
    return g['p'] if r['kind'] == 'point' else g['c']


def _psrc(refs, i):
    return ('pt', i) if refs[i]['kind'] == 'point' else ('ctr', i)


def _is_line_ent(e):
    return isinstance(e, (adsk.fusion.BRepEdge, adsk.fusion.SketchLine))


def _facts(datum, refs):
    """(eqs, perps, points, lines-in-it, planes-it-lies-in), or None if a reference is outside the general scheme."""
    eqs, perps, pts, lines, onplanes = [], [], [], [], []
    for i, r in enumerate(refs):
        k, c, g = r['kind'], r['constraint'], r['g']
        if k in ('point',) and c == THROUGH or k in ('circle', 'sphere') and c == CENTER:
            pts.append(i)
        elif datum == 'plane':
            if k == 'plane' and c == PARALLEL:
                eqs.append((g['n'], ('plane', i)))
            elif k == 'plane' and c == NORMAL:
                perps.append((g['n'], ('plane', i)))
            elif k in ('line', 'cyl') and c in (THROUGH, PARALLEL):
                perps.append((g['u'], (k, i)))
                if c == THROUGH:
                    lines.append(i)
            elif k in ('line', 'cyl') and c == NORMAL:
                eqs.append((g['u'], (k, i)))
            else:
                return None
        else:
            if k == 'plane' and c == NORMAL:
                eqs.append((g['n'], ('plane', i)))
            elif k == 'plane' and c in (THROUGH, PARALLEL):
                perps.append((g['n'], ('plane', i)))
                if c == THROUGH:
                    onplanes.append(i)
            elif k in ('line', 'cyl') and c == PARALLEL:
                eqs.append((g['u'], (k, i)))
            elif k in ('line', 'cyl') and c == NORMAL:
                perps.append((g['u'], (k, i)))
            else:
                return None
    return eqs, perps, pts, lines, onplanes


# helper counts for each building block (see the _g* builders)
def _c_path(refs, i):
    return 0 if _is_line_ent(refs[i]['entity']) else 2           # construction axis: plane + sketch to project it


def _c_normal_plane(refs, s):
    t, i = s
    if t == 'plane':
        return 0
    if t == 'line':
        return 1 + _c_path(refs, i)
    return 1 if _circle_edges(refs[i]['entity']) else 4             # cylinder: plane of an end circle, else axis + projection


def _c_axis_through(refs, s, on_line):
    """Helpers for an axis through a point along s (the axis itself counted as a helper)."""
    t, i = s
    if t == 'plane':
        return 1 if isinstance(refs[i]['entity'], adsk.fusion.BRepFace) else 3
    return (1 if t == 'cyl' else 0) + (0 if on_line else 4)


def _c_plane_through(refs, s, onplane):
    t, i = s
    if t == 'plane':
        return 0 if onplane else 1
    return _c_normal_plane(refs, s) + 1


def _c_pt(ps):
    return 1 if ps[0] == 'ctr' else 0


def _on_line(p, refs, s):
    if s[0] not in ('line', 'cyl'):
        return False
    g = refs[s[1]]['g']
    return _point_line_dist(p, g['o'], g['u']) < GTOL


def _general(datum, refs):
    """('ok', 'gen', refs) with _plan filled in | ('need', [words]) | ('bad', message) | None when not applicable."""
    f = _facts(datum, refs)
    if f is None:
        return None
    try:
        return (_gen_plane if datum == 'plane' else _gen_axis)(refs, *f)
    except Exception as e:
        return 'bad', f'Cannot work this out: {e}', None


def _independent(cands):
    """First pair of directions that are not parallel: (i, j) into cands, or None."""
    for a in range(len(cands)):
        for b in range(a + 1, len(cands)):
            if not _parallel(_unit(cands[a][0]), _unit(cands[b][0]), 1e-6):
                return a, b
    return None


def _gen_plane(refs, eqs, perps, pts, lines, onplanes):
    P = [_ref_point(refs[i]) for i in pts]
    if eqs:
        n = _unit(eqs[0][0])
        for v, s in eqs[1:]:
            if not _parallel(n, _unit(v), GTOL):
                return 'bad', f'References {eqs[0][1][1] + 1} and {s[1] + 1} set two different directions for the plane.', None
    else:
        cands = list(perps)
        if P:
            cands += [(_vec(P[0], P[j]), ('pts', j)) for j in range(1, len(P)) if P[0].distanceTo(P[j]) > GTOL]
            for li in lines:
                g = refs[li]['g']
                if _point_line_dist(P[0], g['o'], g['u']) > GTOL:
                    cands.append((_vec(g['o'], P[0]), ('lp', li)))
        pair = _independent(cands)
        if pair is None:
            return 'need', ['an edge (Parallel), a plane (Normal) or another point to set its direction'], None
        n = _unit(_cross(_unit(cands[pair[0]][0]), _unit(cands[pair[1]][0])))
    for v, s in perps:
        if abs(_dot(n, _unit(v))) > GTOL:
            return 'bad', (f'Reference {s[1] + 1} does not agree with the others: the plane they define is not '
                           f'{"square to" if refs[s[1]]["kind"] == "plane" else "parallel to"} it.'), None
    if P:
        o = P[0]
    elif lines:
        o = refs[lines[0]]['g']['o']
    else:
        return 'need', ['a point for it to pass through'], None
    for j, p in enumerate(P):
        if abs(_dot(_vec(o, p), n)) > GTOL:
            return 'bad', f'Reference {pts[j] + 1} is not on the plane the other references define.', None
    for li in lines:
        if abs(_dot(_vec(o, refs[li]['g']['o']), n)) > GTOL:
            return 'bad', f'Reference {li + 1} is not in the plane the other references define.', None

    # how to build it
    if pts:
        anchor = _psrc(refs, pts[0])
    elif lines and _is_line_ent(refs[lines[0]]['entity']):
        anchor = ('lpt', lines[0])
    else:
        anchor = None
    best = None
    if eqs:
        s = eqs[0][1]
        if anchor is None:
            return 'bad', 'Add a point for the plane to pass through.', None
        best = (_c_pt(anchor) + _c_normal_plane(refs, s), {'how': 'offset_through', 'dir': s, 'pt': anchor})
    elif lines:
        L = lines[0]
        uL = _unit(refs[L]['g']['u'])
        cost_L = 1 if refs[L]['kind'] == 'cyl' else 0
        for v, s in perps:
            if s[1] != L and not _parallel(uL, _unit(v), 1e-6):
                c = cost_L + _c_normal_plane(refs, s)
                if best is None or c < best[0]:
                    best = (c, {'how': 'angle90', 'axis': ('ref', L), 'q': s})
        if best is None:
            gL = refs[L]['g']
            cands = [(_psrc(refs, i), _ref_point(refs[i])) for i in pts]
            cands += [(('lpt', j), refs[j]['g']['o']) for j in lines[1:] if _is_line_ent(refs[j]['entity'])]
            for ps, p in cands:
                if _point_line_dist(p, gL['o'], gL['u']) > GTOL:
                    best = (cost_L + _c_pt(ps), {'how': 'line_point', 'line': L, 'pt': ps})
                    break
    elif len(pts) >= 2:
        j = next((j for j in range(1, len(P)) if P[0].distanceTo(P[j]) > GTOL), None)
        if j is not None:
            u = _unit(_vec(P[0], P[j]))
            for v, s in perps:
                if not _parallel(u, _unit(v), 1e-6):
                    c = 1 + _c_pt(_psrc(refs, pts[0])) + _c_pt(_psrc(refs, pts[j])) + _c_normal_plane(refs, s)
                    if best is None or c < best[0]:
                        best = (c, {'how': 'angle90', 'axis': ('pts', _psrc(refs, pts[0]), _psrc(refs, pts[j])), 'q': s})
    else:
        for a, (va, sa) in enumerate(perps):
            for b, (vb, sb) in enumerate(perps):
                if a == b or _parallel(_unit(va), _unit(vb), 1e-6):
                    continue
                onl = _on_line(o, refs, sa)
                c = _c_pt(anchor) + _c_axis_through(refs, sa, onl) + _c_normal_plane(refs, sb)
                if best is None or c < best[0]:
                    best = (c, {'how': 'angle90', 'axis': ('thru', sa, anchor, onl), 'q': sb})
    if best is None and len(pts) >= 3:
        # three points (vertices, sketch/construction points, circle or sphere centres) not in one line
        for j in range(1, len(P)):
            for k in range(j + 1, len(P)):
                if _cross(_vec(P[0], P[j]), _vec(P[0], P[k])).length > 1e-9:
                    ps = [_psrc(refs, pts[0]), _psrc(refs, pts[j]), _psrc(refs, pts[k])]
                    best = (sum(_c_pt(x) for x in ps), {'how': 'three_points', 'pts': ps})
                    break
            if best:
                break
    if best is None:
        return 'bad', 'These references define a plane, but not one Groma knows how to build yet.', None
    _plan.clear()
    _plan.update(best[1], cost=best[0], pv=('plane', o, n))
    return 'ok', 'gen_plane', list(refs)


def _gen_axis(refs, eqs, perps, pts, lines, onplanes):
    P = [_ref_point(refs[i]) for i in pts]
    j2 = next((j for j in range(1, len(P)) if P[0].distanceTo(P[j]) > GTOL), None)
    if eqs:
        d = _unit(eqs[0][0])
        for v, s in eqs[1:]:
            if not _parallel(d, _unit(v), GTOL):
                return 'bad', f'References {eqs[0][1][1] + 1} and {s[1] + 1} set two different directions for the axis.', None
    elif j2 is not None:
        d = _unit(_vec(P[0], P[j2]))
    else:
        pair = _independent(perps)
        if pair is None:
            return 'need', ['an edge (Parallel), a plane (Normal) or another point to set its direction'], None
        d = _unit(_cross(_unit(perps[pair[0]][0]), _unit(perps[pair[1]][0])))
    for v, s in perps:
        if abs(_dot(d, _unit(v))) > GTOL:
            return 'bad', f'Reference {s[1] + 1} does not agree with the others.', None
    if P:
        o = P[0]
    elif len(onplanes) >= 2:
        g1, g2 = refs[onplanes[0]]['g'], refs[onplanes[1]]['g']
        w = _cross(d, g1['n'])
        o = _add(g1['o'], w, _dot(_vec(g1['o'], g2['o']), g2['n']) / _dot(w, g2['n']))
    else:
        return 'need', ['a point for it to pass through'], None
    for j, p in enumerate(P):
        if _point_line_dist(p, o, d) > GTOL:
            return 'bad', f'Reference {pts[j] + 1} is not on the axis the other references define.', None
    for i in onplanes:
        g = refs[i]['g']
        if abs(_dot(_vec(g['o'], o), g['n'])) > GTOL:
            return 'bad', f'The axis would not lie in reference {i + 1}.', None

    best = None
    if j2 is not None:
        a, b = _psrc(refs, pts[0]), _psrc(refs, pts[j2])
        best = (_c_pt(a) + _c_pt(b), {'how': 'two_points', 'a': a, 'b': b})
    elif not P:
        best = (0, {'how': 'two_planes', 'a': onplanes[0], 'b': onplanes[1]})
    elif eqs:
        s = eqs[0][1]
        onl = _on_line(o, refs, s)
        if onl:
            return 'bad', f'The point is on reference {s[1] + 1}: use Through on it instead.', None
        anchor = _psrc(refs, pts[0])
        best = (_c_pt(anchor) + _c_axis_through(refs, s, False) - 1, {'how': 'thru', 'dir': s, 'pt': anchor})
    else:
        anchor = _psrc(refs, pts[0])
        for a, (va, sa) in enumerate(perps):
            for b, (vb, sb) in enumerate(perps):
                if b <= a or _parallel(_unit(va), _unit(vb), 1e-6):
                    continue
                c = (_c_pt(anchor) + _c_plane_through(refs, sa, sa[1] in onplanes)
                     + _c_plane_through(refs, sb, sb[1] in onplanes))
                if best is None or c < best[0]:
                    best = (c, {'how': 'planes', 'a': sa, 'b': sb, 'pt': anchor,
                                'on': [sa[1] in onplanes and sa[0] == 'plane', sb[1] in onplanes and sb[0] == 'plane']})
    if best is None:
        return 'bad', 'These references define an axis, but not one Groma knows how to build yet.', None
    _plan.clear()
    _plan.update(best[1], cost=best[0], pv=('axis', o, d))
    return 'ok', 'gen_axis', list(refs)


# --- preview geometry (our own maths, only for display) --------------------------------------------------------------------

def _val(ref, units):
    """The value of a reference's expression in internal units (cm / rad / ratio)."""
    try:
        um = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct).unitsManager
        expr = ref.get('value') or '0'
        return um.evaluateExpression(expr, units)
    except Exception:
        return None


def _value_ok(ref):
    vk = ref.get('value_kind')
    if not vk:
        return True
    try:
        um = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct).unitsManager
        return um.isValidExpression(ref.get('value') or '', {'length': um.defaultLengthUnits, 'along': um.defaultLengthUnits, 'angle': 'deg', 'ratio': ''}[vk])
    except Exception:
        return False


def _m0(n, u):
    """Normal of the plane containing direction u that is closest to being parallel to a plane of normal n."""
    m = _unit(_perp_part(n, u))
    if m is None:
        return None
    return m


def _curve_at(ev, ratio=None, near=None):
    """(point, tangent) on a curve evaluator, at a length ratio or nearest to a point."""
    ok, p0, p1 = ev.getParameterExtents()
    if near is not None:
        ok, t = ev.getParameterAtPoint(near)
        if not ok:
            return None, None
    else:
        ok, total = ev.getLengthAtParameter(p0, p1)
        ok, t = ev.getParameterAtLength(p0, total * max(0.0, min(1.0, ratio)))
    ok, p = ev.getPointAtParameter(t)
    ok, d = ev.getFirstDerivative(t)
    return p, _unit(d)


def _preview(rule, R):
    """('plane', origin, normal) | ('axis', origin, dir) | ('point', p), or a string saying why it can't be made."""
    if rule in ('gen_plane', 'gen_axis'):
        return _plan['pv']
    G = [r['g'] for r in R]
    try:
        if rule == 'points_angle':
            a, b, n = G[0]['p'], G[1]['p'], G[2]['n']
            u = _unit(_vec(a, b))
            if u is None:
                return 'The two points are the same.'
            if _parallel(u, n):
                return 'The points are in line with the plane\'s normal, so the angle has nothing to turn from.'
            return 'plane', a, _rotate(_m0(n, u), u, _val(R[2], 'rad'))
        if rule == 'ax_tangent_point':
            p = G[1]['p']
            if R[0]['kind'] == 'circle':
                g = G[0]
                w = _unit(_perp_part(_vec(g['c'], p), g['n']))
                if w is None:
                    return 'The point is at the circle\'s centre.'
                q, t = _add(g['c'], w, g['r']), _unit(_cross(g['n'], w))
            else:
                q, t = _curve_at(G[0]['ev'], near=p)
            if q is None or q.distanceTo(p) > 1e-4:
                return 'The point must be on the curve (pick a vertex or point on it).'
            return 'axis', p, t
        if rule in ('pt_cyl_line', 'pt_two_cyls'):
            a, b = G[0], G[1]
            n = _cross(a['u'], b['u'])
            if n.length < 1e-9:
                return 'They are parallel; they never meet.'
            if abs(_dot(_vec(a['o'], b['o']), _unit(n))) > 1e-5:
                return "They don't meet (they pass each other)."
            t = _dot(_cross(_vec(a['o'], b['o']), b['u']), n) / (n.length ** 2)
            return 'point', _add(a['o'], a['u'], t)
        if rule == 'offset':
            d = _val(R[0], 'cm')
            return 'plane', _add(G[0]['o'], G[0]['n'], d), G[0]['n']
        if rule == 'coincident':
            return 'plane', G[0]['o'], G[0]['n']
        if rule == 'parallel_point':
            return 'plane', G[1]['p'], G[0]['n']
        if rule == 'parallel_line':
            if abs(_dot(G[0]['n'], G[1]['u'])) > 1e-6:
                return 'The edge is not parallel to the plane, so no plane through it can be parallel to that plane.'
            return 'plane', G[1]['o'], G[0]['n']
        if rule in ('line_angle', 'line_normal'):
            u, n = G[0]['u'], G[1]['n']
            if _parallel(u, n):
                return ('The edge is at right angles to the plane: every plane through it is. '
                        'Add a point instead, or pick another reference.')
            ang = math.pi / 2 if rule == 'line_normal' else _val(R[1], 'rad')
            m = _rotate(_m0(n, u), u, ang)
            return 'plane', G[0]['o'], m
        if rule == 'line_point':
            u, o, p = G[0]['u'], G[0]['o'], G[1]['p']
            if _point_line_dist(p, o, u) < 1e-6:
                return 'The point lies on the edge, so it does not fix the plane. Pick a point off the edge.'
            return 'plane', o, _unit(_cross(u, _vec(o, p)))
        if rule == 'two_lines':
            u1, u2, o1, o2 = G[0]['u'], G[1]['u'], G[0]['o'], G[1]['o']
            if _parallel(u1, u2):
                if _point_line_dist(o2, o1, u1) < 1e-6:
                    return 'The two edges are on one line; they do not fix a plane.'
                return 'plane', o1, _unit(_cross(u1, _vec(o1, o2)))
            n = _unit(_cross(u1, u2))
            if abs(_dot(_vec(o1, o2), n)) > 1e-5:
                return ("The two edges don't lie in one plane. Set one of them to Parallel to get the plane "
                        "through the other.")
            return 'plane', o1, n
        if rule == 'three_points':
            a, b, c = G[0]['p'], G[1]['p'], G[2]['p']
            n = _unit(_cross(_vec(a, b), _vec(a, c)))
            if n is None:
                return 'The three points are on one line.'
            return 'plane', a, n
        if rule == 'normal_two_points':
            n, a, b = G[0]['n'], G[1]['p'], G[2]['p']
            u = _unit(_vec(a, b))
            if u is None:
                return 'The two points are the same.'
            if _parallel(u, n):
                return 'The points are in line with the plane\'s normal: every plane through them is normal to it.'
            return 'plane', a, _rotate(_m0(n, u), u, math.pi / 2)
        if rule == 'midplane':
            n1, n2, o1, o2 = G[0]['n'], G[1]['n'], G[0]['o'], G[1]['o']
            if _parallel(n1, n2):
                return 'plane', _add(o1, n1, _dot(_vec(o1, o2), n1) / 2), n1
            if _dot(n1, n2) < 0:                     # Fusion turns one normal to agree with the other, then bisects
                n2 = n2.copy()
                n2.scaleBy(-1)
            dirl = _unit(_cross(n1, n2))
            nb = _unit(adsk.core.Vector3D.create(n1.x + n2.x, n1.y + n2.y, n1.z + n2.z))
            # a point on both planes: solve along the direction in plane 1 towards plane 2
            w = _cross(dirl, n1)
            denom = _dot(w, n2)
            t = _dot(_vec(o1, o2), n2) / denom if abs(denom) > 1e-12 else 0
            return 'plane', _add(o1, w, t), nb
        if rule in ('tangent_angle', 'cyl_angle'):
            cyl = G[0]
            ang = {PARALLEL: 0.0, NORMAL: math.pi / 2}.get(R[1]['constraint'])
            if ang is None:
                ang = _val(R[1], 'rad')
            m0 = _m0(G[1]['n'], cyl['u'])
            if m0 is None:
                return 'The cylinder\'s axis is at right angles to the plane, so the angle has nothing to turn from.'
            m = _rotate(m0, cyl['u'], ang)
            if rule == 'cyl_angle':
                return 'plane', cyl['o'], m
            return 'plane', _add(cyl['o'], m, cyl['r']), m
        if rule == 'tangent_point':
            cyl, p = G[0], G[1]['p']
            w = _unit(_perp_part(_vec(cyl['o'], p), cyl['u']))
            if w is None:
                return 'The point is on the cylinder\'s axis.'
            return 'plane', _add(cyl['o'], w, cyl['r']), w
        if rule == 'cyl_point':
            cyl, p = G[0], G[1]['p']
            if _point_line_dist(p, cyl['o'], cyl['u']) < 1e-6:
                return 'The point is on the cylinder\'s axis, so it does not fix the plane.'
            return 'plane', cyl['o'], _unit(_cross(cyl['u'], _vec(cyl['o'], p)))
        if rule in ('cyl_line', 'two_cyls'):
            a, b = G[0], G[1]
            if not _parallel(a['u'], b['u']):
                return 'The axes are not parallel, so no one plane goes through both.'
            if _point_line_dist(b['o'], a['o'], a['u']) < 1e-6:
                return 'They share one axis; that does not fix a plane.'
            return 'plane', a['o'], _unit(_cross(a['u'], _vec(a['o'], b['o'])))
        if rule == 'normal_curve_point':
            g, p = G[0], G[1]['p']
            if R[0]['kind'] == 'line':
                return 'plane', p, g['u']
            q, t = _curve_at(g['ev'], near=p)
            if q is None:
                return 'Could not find where the point meets the curve.'
            return 'plane', q, t
        if rule == 'normal_curve_ratio':
            a = _along(R[0])
            if isinstance(a, str):
                return a
            return 'plane', a[0], a[1]
        if rule == 'circle_plane':
            return 'plane', G[0]['c'], G[0]['n']
        # axes
        if rule == 'ax_line':
            g = G[0]
            return 'axis', g['o'], g['u']
        if rule == 'ax_cyl':
            return 'axis', G[0]['o'], G[0]['u']
        if rule == 'ax_circle':
            if not isinstance(R[0]['entity'], adsk.fusion.BRepEdge):
                return 'Pick a circular model edge (Fusion makes axes from edges, not sketch circles).'
            return 'axis', G[0]['c'], G[0]['n']
        if rule == 'ax_two_planes':
            n1, n2 = G[0]['n'], G[1]['n']
            if _parallel(n1, n2):
                return 'The planes are parallel; they never meet.'
            d = _unit(_cross(n1, n2))
            w = _cross(d, n1)
            t = _dot(_vec(G[0]['o'], G[1]['o']), n2) / _dot(w, n2)
            return 'axis', _add(G[0]['o'], w, t), d
        if rule == 'ax_two_points':
            u = _unit(_vec(G[0]['p'], G[1]['p']))
            if u is None:
                return 'The two points are the same.'
            return 'axis', G[0]['p'], u
        if rule == 'ax_normal_point':
            return 'axis', G[1]['p'], G[0]['n']
        if rule == 'ax_parallel_point':
            g, p = G[0], G[1]['p']
            if _point_line_dist(p, g['o'], g['u']) < 1e-6:
                return 'The point is on the edge; use Through instead.'
            return 'axis', p, g['u']
        if rule == 'ax_normal_line_point':
            g, p = G[0], G[1]['p']
            w = _unit(_perp_part(_vec(g['o'], p), g['u']))
            if w is None:
                return 'The point is on the edge, so the axis direction is not fixed.'
            return 'axis', p, w
        # points
        if rule == 'pt_point':
            return 'point', G[0]['p']
        if rule == 'pt_center':
            return 'point', G[0]['c']
        if rule == 'pt_line_plane':
            g, pl = G[0], G[1]
            den = _dot(g['u'], pl['n'])
            if abs(den) < 1e-9:
                return 'The edge is parallel to the plane; they never meet.'
            t = _dot(_vec(g['o'], pl['o']), pl['n']) / den
            return 'point', _add(g['o'], g['u'], t)
        if rule == 'pt_two_lines':
            a, b = G[0], G[1]
            n = _cross(a['u'], b['u'])
            if n.length < 1e-9:
                return 'The edges are parallel; they never meet.'
            if abs(_dot(_vec(a['o'], b['o']), _unit(n))) > 1e-5:
                return "The edges don't meet (they pass each other)."
            t = _dot(_cross(_vec(a['o'], b['o']), b['u']), n) / (n.length ** 2)
            return 'point', _add(a['o'], a['u'], t)
        if rule == 'pt_three_planes':
            n1, n2, n3 = G[0]['n'], G[1]['n'], G[2]['n']
            det = _dot(n1, _cross(n2, n3))
            if abs(det) < 1e-9:
                return 'The three planes do not meet in a single point.'
            d1, d2, d3 = (_dot(_v(G[i]['o']), G[i]['n']) for i in range(3))
            v = _cross(n2, n3)
            v.scaleBy(d1)
            w = _cross(n3, n1)
            w.scaleBy(d2)
            x = _cross(n1, n2)
            x.scaleBy(d3)
            v.add(w)
            v.add(x)
            v.scaleBy(1 / det)
            return 'point', adsk.core.Point3D.create(v.x, v.y, v.z)
        if rule == 'pt_ratio':
            a = _along(R[0])
            if isinstance(a, str):
                return a
            return 'point', a[0]
        if rule == 'pt_cyl_plane':
            c, pl = G[0], G[1]
            den = _dot(c['u'], pl['n'])
            if abs(den) < 1e-9:
                return 'The cylinder\'s axis is parallel to the plane; they never meet.'
            t = _dot(_vec(c['o'], pl['o']), pl['n']) / den
            return 'point', _add(c['o'], c['u'], t)
    except Exception as e:
        return f'Cannot work this out: {e}'
    return 'Not supported yet.'


# Hidden helpers each rule builds (see _build).
HELPERS = {'normal_two_points': 1, 'cyl_line': 1, 'two_cyls': 2, 'ax_parallel_point': 3,
           'ax_normal_line_point': 2, 'pt_cyl_plane': 1, 'points_angle': 1, 'ax_tangent_point': 3, 'pt_cyl_line': 1,
           'pt_two_cyls': 2}


def _helper_count(rule, R):
    if rule in ('gen_plane', 'gen_axis'):
        return _plan['cost']
    if rule == 'pt_ratio':
        return 2 if R[0]['kind'] == 'line' else 0
    if rule == 'normal_curve_ratio':
        return 1 if R[0]['kind'] == 'line' else 0
    if rule == 'normal_curve_point':
        return _c_normal_plane(R, ('line', 0)) if R[0]['kind'] == 'line' else 0
    if rule == 'ax_normal_line_point':
        return 2 + _c_normal_plane(R, ('line', 0))
    if rule == 'ax_normal_point':
        return 0 if isinstance(R[0]['entity'], adsk.fusion.BRepFace) else 2
    if rule == 'cyl_point':
        return 0 if len(_circle_edges(R[0]['entity'])) >= 2 else 1
    return HELPERS.get(rule, 0)


# --- building the real features --------------------------------------------------------------------------------------------

SP = adsk.fusion.ConstructionSnapPoint
SPT = adsk.fusion.ConstructionSnapPointTypes
VI = adsk.core.ValueInput


def _snap(entity):
    return SP.create(entity)


def _line_snaps(entity):
    """Two snap points on a straight edge, sketch line or construction axis."""
    if isinstance(entity, adsk.fusion.BRepEdge):
        return (SP.create(entity, None, None, SPT.EdgeStartConstructionSnapPointType),
                SP.create(entity, None, None, SPT.EdgeEndConstructionSnapPointType))
    if isinstance(entity, adsk.fusion.SketchLine):
        return SP.create(entity.startSketchPoint), SP.create(entity.endSketchPoint)
    g = entity.geometry          # construction axis: explicit points on its line
    o, d = g.origin, g.direction
    return SP.create(entity, None, o), SP.create(entity, None, _add(o, d, 10.0))


def _line_point_entity(entity):
    if isinstance(entity, adsk.fusion.BRepEdge):
        return entity.startVertex
    if isinstance(entity, adsk.fusion.SketchLine):
        return entity.startSketchPoint
    return None


def _path(entity):
    return adsk.fusion.Path.create(entity, adsk.fusion.ChainedCurveOptions.noChainedCurves)


def _circle_edges(face):
    try:
        return [e for e in face.edges if e.geometry.curveType in (adsk.core.Curve3DTypes.Circle3DCurveType,
                                                                  adsk.core.Curve3DTypes.Arc3DCurveType)]
    except Exception:
        return []


def _same_plane(pv, g, tol=1e-4):
    n = _unit(pv[2])
    m = _unit(g.normal)
    return abs(abs(_dot(n, m)) - 1) < tol and abs(_dot(_vec(pv[1], g.origin), n)) < tol


def _value_input(ref):
    return VI.createByString(ref.get('value') or '0')


class _Builder:
    """Creates helpers (hidden) and the result in one component, keeping track of everything made."""

    def __init__(self, comp, label):
        self.comp, self.label = comp, label
        self.helpers = []
        self.cache = {}

    def _done(self, feat, helper):
        if feat is None:
            raise RuntimeError('Fusion could not make it from these references.')
        if helper:
            feat.isLightBulbOn = False
            feat.name = f'{self.label} helper {len(self.helpers) + 1}'
            self.helpers.append(feat)
        return feat

    def plane(self, setter, helper=False):
        i = self.comp.constructionPlanes.createInput()
        setter(i)
        return self._done(self.comp.constructionPlanes.add(i), helper)

    def axis(self, setter, helper=False):
        i = self.comp.constructionAxes.createInput()
        setter(i)
        return self._done(self.comp.constructionAxes.add(i), helper)

    def point(self, setter, helper=False):
        i = self.comp.constructionPoints.createInput()
        setter(i)
        return self._done(self.comp.constructionPoints.add(i), helper)

    def sketch(self, plane):
        sk = self.comp.sketches.add(plane)
        sk.isLightBulbOn = False
        sk.name = f'{self.label} helper {len(self.helpers) + 1}'
        self.helpers.append(sk)
        return sk


def _path_of(b, ent):
    """A path along any straight reference. A construction axis can't be a path, so it is projected into a hidden
    sketch on a plane that contains it; the projected line follows the axis when the model changes."""
    if not isinstance(ent, adsk.fusion.ConstructionAxis):
        return _path(ent)
    d = _unit(ent.geometry.direction)
    bases = [b.comp.xYConstructionPlane, b.comp.xZConstructionPlane, b.comp.yZConstructionPlane]
    normals = [adsk.core.Vector3D.create(0, 0, 1), adsk.core.Vector3D.create(0, 1, 0), adsk.core.Vector3D.create(1, 0, 0)]
    base = min(zip(bases, normals), key=lambda bn: abs(_dot(bn[1], d)))[0]
    h = b.plane(lambda i: i.setByAngle(ent, VI.createByString('0 deg'), base), helper=True)
    sk = b.sketch(h)
    proj = sk.project(ent)
    return _path(proj.item(0))


# --- building blocks for the general plans ----------------------------------------------------------------------------------

def _g_point(b, R, ps):
    kind, i = ps
    e = R[i]['entity']
    key = ('pt',) + tuple(ps)
    if key in b.cache:
        return b.cache[key]
    if kind == 'pt':
        out = e
    elif kind == 'ctr':
        out = b.point(lambda inp: inp.setByCenter(e), helper=True)
    else:
        out = _line_point_entity(e)
        if out is None:
            raise RuntimeError('Pick an edge or sketch line here: an axis has no point Fusion can use.')
    b.cache[key] = out
    return out


def _g_line(b, R, s):
    """Something straight along direction source s: the edge itself, or a hidden axis."""
    t, i = s
    if t == 'line':
        return R[i]['entity']
    key = ('ax', i)
    if key not in b.cache:
        b.cache[key] = b.axis(lambda inp: inp.setByCircularFace(R[i]['entity']), helper=True)
    return b.cache[key]


def _circle_plane_setter(ent, g=None):
    """Setter for a plane through a circle (model edge or sketch circle/arc)."""
    if isinstance(ent, adsk.fusion.BRepEdge):
        c = SP.create(ent, None, None, SPT.ArcCenterConstructionSnapPointType)
        ev = ent.evaluator
        ok, p0, p1 = ev.getParameterExtents()
        pts = []
        for t in (p0, p0 + (p1 - p0) / 3):
            ok, p = ev.getPointAtParameter(t)
            pts.append(SP.create(ent, None, p))
        return lambda i: i.setByThreeSnapPoints(c, pts[0], pts[1])
    n = g['n']
    x = _unit(_perp_part(adsk.core.Vector3D.create(1, 0, 0), n)) or _unit(_perp_part(adsk.core.Vector3D.create(0, 1, 0), n))
    y = _cross(n, x)
    return lambda i: i.setByThreeSnapPoints(SP.create(ent.centerSketchPoint), SP.create(ent, None, _add(g['c'], x, g['r'])),
                                            SP.create(ent, None, _add(g['c'], y, g['r'])))


def _g_normal_plane(b, R, s):
    """A plane whose normal is direction source s (position doesn't matter)."""
    t, i = s
    e = R[i]['entity']
    if t == 'plane':
        return e
    if t == 'cyl':
        circ = _circle_edges(e)
        if circ:
            return b.plane(_circle_plane_setter(circ[0]), helper=True)
    path = _path_of(b, _g_line(b, R, s))
    return b.plane(lambda inp: inp.setByDistanceOnPath(path, VI.createByReal(0)), helper=True)


def _g_axis_through(b, R, s, pent, on_line, helper=True):
    """An axis through point entity pent along direction source s."""
    t, i = s
    e = R[i]['entity']
    if t == 'plane':
        if isinstance(e, adsk.fusion.BRepFace):
            return b.axis(lambda inp: inp.setByNormalToFaceAtPoint(e, pent), helper=helper)
        q1 = b.plane(lambda inp: inp.setByPerpendicularToPlane(e, None, pent, True), helper=True)
        q2 = b.plane(lambda inp: inp.setByPerpendicularToPlane(e, None, pent, False), helper=True)
        return b.axis(lambda inp: inp.setByTwoPlanes(q1, q2), helper=helper)
    L = _g_line(b, R, s)
    if on_line:
        return L
    q1, q3 = _parallel_axis_through(b, L, pent)
    return b.axis(lambda inp: inp.setByTwoPlanes(q1, q3), helper=helper)


def _g_plane_through(b, R, s, pent, on_it):
    """A plane through point entity pent whose normal is direction source s."""
    t, i = s
    e = R[i]['entity']
    if t == 'plane':
        if on_it:
            return e
        return b.plane(lambda inp: inp.setByOffsetThroughPoint(e, pent), helper=True)
    q = _g_normal_plane(b, R, s)
    return b.plane(lambda inp: inp.setByOffsetThroughPoint(q, pent), helper=True)


def _build_general(rule, R, b):
    p = _plan
    how = p['how']
    if rule == 'gen_plane':
        if how == 'offset_through':
            pent = _g_point(b, R, p['pt'])
            q = _g_normal_plane(b, R, p['dir'])
            return b.plane(lambda inp: inp.setByOffsetThroughPoint(q, pent))
        if how == 'three_points':
            pa, pb, pc = (_g_point(b, R, x) for x in p['pts'])
            return b.plane(lambda inp: inp.setByThreePoints(pa, pb, pc))
        if how == 'line_point':
            pent = _g_point(b, R, p['pt'])
            L = _g_line(b, R, (R[p['line']]['kind'], p['line']))
            s1, s2 = _line_snaps(L)
            return b.plane(lambda inp: inp.setByThreeSnapPoints(s1, s2, _snap(pent)))
        if how == 'angle90':
            spec = p['axis']
            if spec[0] == 'ref':
                A = _g_line(b, R, (R[spec[1]]['kind'], spec[1]))
            elif spec[0] == 'pts':
                pa, pb = _g_point(b, R, spec[1]), _g_point(b, R, spec[2])
                A = b.axis(lambda inp: inp.setByTwoPoints(pa, pb), helper=True)
            else:
                pent = _g_point(b, R, spec[2])
                A = _g_axis_through(b, R, spec[1], pent, spec[3])
            q = _g_normal_plane(b, R, p['q'])
            return b.plane(lambda inp: inp.setByAngle(A, VI.createByString('90 deg'), q))
    else:
        if how == 'two_points':
            pa, pb = _g_point(b, R, p['a']), _g_point(b, R, p['b'])
            return b.axis(lambda inp: inp.setByTwoPoints(pa, pb))
        if how == 'two_planes':
            ea, eb = R[p['a']]['entity'], R[p['b']]['entity']
            return b.axis(lambda inp: inp.setByTwoPlanes(ea, eb))
        if how == 'thru':
            pent = _g_point(b, R, p['pt'])
            return _g_axis_through(b, R, p['dir'], pent, False, helper=False)
        if how == 'planes':
            pent = _g_point(b, R, p['pt'])
            qa = _g_plane_through(b, R, p['a'], pent, p['on'][0])
            qb = _g_plane_through(b, R, p['b'], pent, p['on'][1])
            return b.axis(lambda inp: inp.setByTwoPlanes(qa, qb))
    raise RuntimeError('Not supported yet.')


def _parallel_axis_through(b, line_ent, point_ent):
    """Hidden helpers giving an axis through point_ent parallel to line_ent (3 planes, then their intersection axis)."""
    s1, s2 = _line_snaps(line_ent)
    q1 = b.plane(lambda i: i.setByThreeSnapPoints(s1, s2, _snap(point_ent)), helper=True)
    q2 = b.plane(lambda i: i.setByAngle(line_ent, VI.createByString('90 deg'), q1), helper=True)
    q3 = b.plane(lambda i: i.setByOffsetThroughPoint(q2, point_ent), helper=True)
    return q1, q3


def _build_along(b, R, as_point):
    """Point on / plane normal to an edge at a real distance from one end.
    Straight edge: a hidden plane square to it at that end, offset by the distance (the offset is the user's
    expression, so it stays parametric); the point is where the edge crosses it. Curve: Fusion only measures along
    a curve as a fraction, so the distance is divided by the curve's current length."""
    r = R[0]
    e = r['entity']
    expr = r.get('value') or '0'
    target = _along(r)[0]
    if r['kind'] == 'line':
        end = 1.0 if r.get('from_end') else 0.0
        q0 = b.plane(lambda i: i.setByDistanceOnPath(_path(e), VI.createByReal(end)), helper=True)
        q = b.plane(lambda i: i.setByOffset(q0, VI.createByString(expr)))
        g = q.geometry
        if abs(_dot(_vec(g.origin, target), _unit(g.normal))) > 1e-5:     # Fusion offset the other way
            q.deleteMe()
            q = b.plane(lambda i: i.setByOffset(q0, VI.createByString(_negate(expr))))
        if not as_point:
            return q
        b._done(q, True)
        return b.point(lambda i: i.setByEdgePlane(e, q))
    total = _edge_len(r)
    ratio = f'({expr}) / ({total:.12g} cm)'
    if r.get('from_end'):
        ratio = f'1 - {ratio}'
    if as_point:
        return b.point(lambda i: i.setByDistanceOnPath(e, VI.createByString(ratio)))
    return b.plane(lambda i: i.setByDistanceOnPath(_path(e), VI.createByString(ratio)))


def _build(rule, R, comp, label):
    b = _Builder(comp, label)
    E = [r['entity'] for r in R]
    if rule in ('gen_plane', 'gen_axis'):
        return _build_general(rule, R, b), b.helpers
    if rule == 'points_angle':
        ax = b.axis(lambda i: i.setByTwoPoints(E[0], E[1]), helper=True)
        res = b.plane(lambda i: i.setByAngle(ax, _value_input(R[2]), E[2]))
        pv = _preview(rule, R)                       # Fusion may measure the angle from the other side: check, rebuild
        if not isinstance(pv, str) and not _same_plane(pv, res.geometry):
            res.deleteMe()
            res = b.plane(lambda i: i.setByAngle(ax, VI.createByString(_negate(R[2].get('value') or '0 deg')), E[2]))
    elif rule == 'ax_tangent_point':
        q = b.plane(lambda i: i.setByPathToObject(_path(E[0]), E[1], VI.createByReal(0)), helper=True)
        q1 = b.plane(lambda i: i.setByPerpendicularToPlane(q, None, E[1], True), helper=True)
        q2 = b.plane(lambda i: i.setByPerpendicularToPlane(q, None, E[1], False), helper=True)
        res = b.axis(lambda i: i.setByTwoPlanes(q1, q2))
    elif rule == 'pt_cyl_line':
        ax = b.axis(lambda i: i.setByCircularFace(E[0]), helper=True)
        res = b.point(lambda i: i.setByTwoEdges(ax, E[1]))
    elif rule == 'pt_two_cyls':
        a1 = b.axis(lambda i: i.setByCircularFace(E[0]), helper=True)
        a2 = b.axis(lambda i: i.setByCircularFace(E[1]), helper=True)
        res = b.point(lambda i: i.setByTwoEdges(a1, a2))
    elif rule == 'offset':
        res = b.plane(lambda i: i.setByOffset(E[0], _value_input(R[0])))
    elif rule == 'coincident':
        res = b.plane(lambda i: i.setByOffset(E[0], VI.createByReal(0)))
    elif rule == 'parallel_point':
        res = b.plane(lambda i: i.setByOffsetThroughPoint(E[0], E[1]))
    elif rule == 'parallel_line':
        if isinstance(E[1], adsk.fusion.ConstructionAxis):     # no point on an axis: turn a plane 0 deg about it
            res = b.plane(lambda i: i.setByAngle(E[1], VI.createByString('0 deg'), E[0]))
        else:
            res = b.plane(lambda i: i.setByOffsetThroughPoint(E[0], _line_point_entity(E[1])))
    elif rule == 'line_angle':
        res = b.plane(lambda i: i.setByAngle(E[0], _value_input(R[1]), E[1]))
    elif rule == 'line_normal':
        res = b.plane(lambda i: i.setByAngle(E[0], VI.createByString('90 deg'), E[1]))
    elif rule == 'line_point':
        s1, s2 = _line_snaps(E[0])
        res = b.plane(lambda i: i.setByThreeSnapPoints(s1, s2, _snap(E[1])))
    elif rule == 'two_lines':
        res = b.plane(lambda i: i.setByTwoEdges(E[0], E[1]))
    elif rule == 'three_points':
        res = b.plane(lambda i: i.setByThreePoints(E[0], E[1], E[2]))
    elif rule == 'normal_two_points':
        ax = b.axis(lambda i: i.setByTwoPoints(E[1], E[2]), helper=True)
        res = b.plane(lambda i: i.setByAngle(ax, VI.createByString('90 deg'), E[0]))
    elif rule == 'midplane':
        res = b.plane(lambda i: i.setByTwoPlanes(E[0], E[1]))
        pv = _preview(rule, R)
        if not isinstance(pv, str) and not _same_plane(pv, res.geometry):
            # square planes: Fusion picked the other bisector. Keep it as a helper and build the one square to it.
            res.isLightBulbOn = False
            res.name = f'{label} helper 1'
            b.helpers.insert(0, res)
            mid = res
            ax = b.axis(lambda i: i.setByTwoPlanes(E[0], E[1]), helper=True)
            res = b.plane(lambda i: i.setByAngle(ax, VI.createByString('90 deg'), mid))
    elif rule == 'tangent_angle':
        # Fusion turns by the angle about the cylinder's axis as the preview does, but may start on the other side.
        # Build it, compare with the preview the user saw, and if it landed opposite, rebuild half a turn on.
        expr = {PARALLEL: '0 deg', NORMAL: '90 deg'}.get(R[1]['constraint']) or (R[1].get('value') or '0 deg')
        res = b.plane(lambda i: i.setByTangent(E[0], VI.createByString(expr), E[1]))
        pv = _preview(rule, R)
        if not isinstance(pv, str) and not _same_plane(pv, res.geometry):
            res.deleteMe()
            res = b.plane(lambda i: i.setByTangent(E[0], VI.createByString(f'({expr}) + 180 deg'), E[1]))
    elif rule == 'tangent_point':
        res = b.plane(lambda i: i.setByTangentAtPoint(E[0], E[1]))
    elif rule == 'cyl_angle':
        ang = {PARALLEL: VI.createByString('0 deg'), NORMAL: VI.createByString('90 deg')}.get(R[1]['constraint']) \
            or _value_input(R[1])
        res = b.plane(lambda i: i.setByAngleOnCurvedFace(E[0], ang, E[1]))
    elif rule == 'cyl_point':
        circ = _circle_edges(E[0])
        if len(circ) >= 2:
            s = [SP.create(e, None, None, SPT.ArcCenterConstructionSnapPointType) for e in circ[:2]]
            if s[0].point.distanceTo(s[1].point) > 1e-6:
                res = b.plane(lambda i: i.setByThreeSnapPoints(s[0], s[1], _snap(E[1])))
                return res, b.helpers
        ax = b.axis(lambda i: i.setByCircularFace(E[0]), helper=True)
        s1, s2 = _line_snaps(ax)
        res = b.plane(lambda i: i.setByThreeSnapPoints(s1, s2, _snap(E[1])))
    elif rule == 'cyl_line':
        ax = b.axis(lambda i: i.setByCircularFace(E[0]), helper=True)
        res = b.plane(lambda i: i.setByTwoEdges(ax, E[1]))
    elif rule == 'two_cyls':
        a1 = b.axis(lambda i: i.setByCircularFace(E[0]), helper=True)
        a2 = b.axis(lambda i: i.setByCircularFace(E[1]), helper=True)
        res = b.plane(lambda i: i.setByTwoEdges(a1, a2))
    elif rule == 'normal_curve_point' and R[0]['kind'] == 'line':
        q = _g_normal_plane(b, R, ('line', 0))
        res = b.plane(lambda i: i.setByOffsetThroughPoint(q, E[1]))
    elif rule == 'normal_curve_point':
        res = b.plane(lambda i: i.setByPathToObject(_path(E[0]), E[1], VI.createByReal(0)))
    elif rule == 'normal_curve_ratio':
        res = _build_along(b, R, False)
    elif rule == 'circle_plane':
        res = b.plane(_circle_plane_setter(E[0], R[0]['g']))
    # axes
    elif rule == 'ax_line':
        res = b.axis(lambda i: i.setByEdge(E[0]))
    elif rule == 'ax_cyl':
        res = b.axis(lambda i: i.setByCircularFace(E[0]))
    elif rule == 'ax_circle':
        faces = list(E[0].faces)
        cyl = [f for f in faces if f.geometry.surfaceType in (adsk.core.SurfaceTypes.CylinderSurfaceType,
                                                             adsk.core.SurfaceTypes.ConeSurfaceType)]
        flat = [f for f in faces if f.geometry.surfaceType == adsk.core.SurfaceTypes.PlaneSurfaceType]
        if cyl:
            res = b.axis(lambda i: i.setByCircularFace(cyl[0]))
        elif flat:
            c = SP.create(E[0], None, None, SPT.ArcCenterConstructionSnapPointType)
            res = b.axis(lambda i: i.setByNormalToFaceAtSnapPoint(flat[0], c))
        else:
            raise RuntimeError('This circular edge has no flat or cylindrical face next to it to build the axis from.')
    elif rule == 'ax_two_planes':
        res = b.axis(lambda i: i.setByTwoPlanes(E[0], E[1]))
    elif rule == 'ax_two_points':
        res = b.axis(lambda i: i.setByTwoPoints(E[0], E[1]))
    elif rule == 'ax_normal_point':
        if isinstance(E[0], adsk.fusion.BRepFace):
            res = b.axis(lambda i: i.setByNormalToFaceAtPoint(E[0], E[1]))
        else:
            q1 = b.plane(lambda i: i.setByPerpendicularToPlane(E[0], None, E[1], True), helper=True)
            q2 = b.plane(lambda i: i.setByPerpendicularToPlane(E[0], None, E[1], False), helper=True)
            res = b.axis(lambda i: i.setByTwoPlanes(q1, q2))
    elif rule == 'ax_parallel_point':
        q1, q3 = _parallel_axis_through(b, E[0], E[1])
        res = b.axis(lambda i: i.setByTwoPlanes(q1, q3))
    elif rule == 'ax_normal_line_point':
        s1, s2 = _line_snaps(E[0])
        q1 = b.plane(lambda i: i.setByThreeSnapPoints(s1, s2, _snap(E[1])), helper=True)
        q = _g_normal_plane(b, R, ('line', 0))
        q2 = b.plane(lambda i: i.setByOffsetThroughPoint(q, E[1]), helper=True)
        res = b.axis(lambda i: i.setByTwoPlanes(q1, q2))
    # points
    elif rule == 'pt_point':
        res = b.point(lambda i: i.setByPoint(E[0]))
    elif rule == 'pt_center':
        res = b.point(lambda i: i.setByCenter(E[0]))
    elif rule == 'pt_line_plane':
        res = b.point(lambda i: i.setByEdgePlane(E[0], E[1]))
    elif rule == 'pt_two_lines':
        res = b.point(lambda i: i.setByTwoEdges(E[0], E[1]))
    elif rule == 'pt_three_planes':
        res = b.point(lambda i: i.setByThreePlanes(E[0], E[1], E[2]))
    elif rule == 'pt_ratio':
        res = _build_along(b, R, True)
    elif rule == 'pt_cyl_plane':
        ax = b.axis(lambda i: i.setByCircularFace(E[0]), helper=True)
        res = b.point(lambda i: i.setByEdgePlane(ax, E[1]))
    else:
        raise RuntimeError('Not supported yet.')
    return res, b.helpers


# --- state for the palette -------------------------------------------------------------------------------------------------

def _solve():
    """Everything the palette needs, plus the preview geometry."""
    datum = _state['datum']
    refs = _state['refs']
    for r in refs:                                    # an undo or edit can kill a reference
        if r['entity'] is not None and not r['entity'].isValid:
            r['entity'] = None
    dead = [r for r in refs if r['entity'] is None]
    out = {'datum': datum, 'name': _state['name'], 'picking': _state['picking'], 'max': MAX_REFS,
           'note': _state.pop('note', ''), 'units': _units(), 'status': 'empty', 'message': '', 'helpers': 0,
           'refs': []}
    _state['note'] = ''
    for i, r in enumerate(refs):
        opts = ALLOWED[datum].get(r['kind'], [])
        out['refs'].append({'i': i, 'kind': r['kind'], 'kindLabel': KIND_LABEL.get(r['kind'], r['kind']), 'name': r['name'],
                            'constraint': r['constraint'], 'options': opts,
                            'help': {c: _help(datum, r['kind'], c) for c in opts}, 'valueKind': r.get('value_kind'), 'fromEnd': bool(r.get('from_end')),
                            'value': r.get('value') or '', 'valueOk': _value_ok(r), 'dead': r['entity'] is None})
    preview = None
    if dead:
        out.update(status='bad', message='A reference no longer exists (undone or edited). Remove it and pick again.')
    else:
        kind, a, b = _match()
        if kind == 'empty':
            out.update(status='empty', message=f'Pick a reference in the model. Up to {MAX_REFS}.')
        elif kind == 'bad':
            out.update(status='bad', message=a)
        elif kind == 'need':
            out.update(status='need', message='Not fully defined yet. Add ' + '; or '.join(a) + '.')
        else:
            if not all(_value_ok(r) for r in refs):
                out.update(status='bad', message='A value is not a valid expression.')
            else:
                pv = _preview(a, b)
                if isinstance(pv, str):
                    out.update(status='bad', message=pv)
                else:
                    preview = pv
                    h = _helper_count(a, b)
                    out.update(status='ok', helpers=h, rule=a,
                               message='Fully defined.' + (f' Built parametrically with {h} hidden helper'
                                                            f'{"s" if h > 1 else ""}, grouped with it in the timeline.'
                                                            if h else ' One parametric feature.'))
    _draw(preview)
    return out


def _push():
    _send('state', _solve())


# --- preview graphics ------------------------------------------------------------------------------------------------------

def _clear_graphics():
    try:
        g = _cg.get('group')
        if g is not None and g.isValid:
            g.deleteMe()
    except Exception:
        pass
    _cg['group'] = None


def _model_size():
    try:
        des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
        bb = des.rootComponent.boundingBox
        d = bb.minPoint.distanceTo(bb.maxPoint)
        return max(d, 1.0)
    except Exception:
        return 10.0


def _ref_centre():
    pts = []
    for r in _state['refs']:
        g = r.get('g') or {}
        for k in ('p', 'o', 'c', 'a'):
            if g.get(k) is not None:
                pts.append(g[k])
                break
    if not pts:
        return None
    return adsk.core.Point3D.create(sum(p.x for p in pts) / len(pts), sum(p.y for p in pts) / len(pts),
                                    sum(p.z for p in pts) / len(pts))


def _draw(pv):
    _clear_graphics()
    if pv is None:
        _refresh()
        return
    try:
        des = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
        grp = des.rootComponent.customGraphicsGroups.add()
        _cg['group'] = grp
        size = _model_size() * 0.35
        colour = adsk.fusion.CustomGraphicsSolidColorEffect.create(adsk.core.Color.create(255, 160, 40, 255))
        if pv[0] == 'plane':
            o, n = pv[1], _unit(pv[2])
            c = _ref_centre()
            if c is not None:                       # centre the square where the references are, projected onto the plane
                o = _add(c, n, -_dot(_vec(o, c), n))
            x = _unit(_perp_part(adsk.core.Vector3D.create(1, 0, 0), n)) or _unit(_perp_part(adsk.core.Vector3D.create(0, 1, 0), n))
            y = _cross(n, x)
            h = size / 2
            corners = [_add(_add(o, x, sx * h), y, sy * h) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
            coords = adsk.fusion.CustomGraphicsCoordinates.create([v for p in corners for v in (p.x, p.y, p.z)])
            mesh = grp.addMesh(coords, [0, 1, 2, 0, 2, 3, 0, 2, 1, 0, 3, 2], [], [])
            mesh.color = colour
            mesh.setOpacity(0.25, True)
            edges = grp.addLines(coords, [0, 1, 1, 2, 2, 3, 3, 0], False)
            edges.color = colour
            edges.weight = 2
            tip = _add(o, n, size * 0.15)
            ncoords = adsk.fusion.CustomGraphicsCoordinates.create([o.x, o.y, o.z, tip.x, tip.y, tip.z])
            arrow = grp.addLines(ncoords, [0, 1], False)
            arrow.color = colour
            arrow.weight = 2
        elif pv[0] == 'axis':
            o, d = pv[1], _unit(pv[2])
            c = _ref_centre()
            if c is not None:
                o = _add(o, d, _dot(_vec(o, c), d))
            a, b = _add(o, d, -size / 2), _add(o, d, size / 2)
            coords = adsk.fusion.CustomGraphicsCoordinates.create([a.x, a.y, a.z, b.x, b.y, b.z])
            ln = grp.addLines(coords, [0, 1], False)
            ln.color = colour
            ln.weight = 3
            ln.lineStylePattern = adsk.fusion.LineStylePatterns.centerLineStylePattern
        else:
            p = pv[1]
            coords = adsk.fusion.CustomGraphicsCoordinates.create([p.x, p.y, p.z])
            ps = grp.addPointSet(coords, [0], adsk.fusion.CustomGraphicsPointTypes.UserDefinedCustomGraphicsPointType,
                                 os.path.join(_res_folder(), 'point.png'))
            ps.color = colour
    except Exception:
        adsk.core.Application.get().log('[Groma] preview failed:\n' + traceback.format_exc())
    _refresh()


def _refresh():
    try:
        adsk.core.Application.get().activeViewport.refresh()
    except Exception:
        pass


# --- picking ---------------------------------------------------------------------------------------------------------------

_PICK_FILTER = ('PlanarFaces,CylindricalFaces,ConicalFaces,SphericalFaces,LinearEdges,CircularEdges,Edges,Vertices,'
                'SketchPoints,SketchCurves,ConstructionPlanes,ConstructionLines,ConstructionPoints')


def _add_ref(entity):
    kind, g = _geom_of(entity)
    if kind == 'other':
        return 'That kind of geometry cannot be used here.'
    for r in _state['refs']:
        if r['entity'] == entity:
            return 'Already picked.'
    if len(_state['refs']) >= MAX_REFS:
        return f'At most {MAX_REFS} references.'
    _state['refs'].append({'entity': entity, 'kind': kind, 'g': g, 'name': _name_of(entity), 'constraint': '',
                           'auto': True, 'value': '', 'value_kind': None})
    _retune()
    return ''


_GEN_KINDS = {'plane': {'plane', 'line', 'point', 'cyl', 'circle', 'sphere'},
              'axis': {'plane', 'line', 'point', 'cyl', 'circle', 'sphere'}}


def _extendable():
    """Could another reference still be part of a bigger combination with these? (A vertex for a point: no.)"""
    datum, refs = _state['datum'], _state['refs']
    kinds = [r['kind'] for r in refs]
    if datum in _GEN_KINDS and all(k in _GEN_KINDS[datum] for k in kinds):
        return True
    for d, pattern, _ in RULES:
        if d != datum or len(pattern) <= len(kinds):
            continue
        rest = [k for k, _ in pattern]
        if all(rest.count(k) >= kinds.count(k) for k in set(kinds)):
            return True
    return False


class _SelHandler(adsk.core.ActiveSelectionEventHandler):
    """While picking, whatever the user selects in the model becomes the next reference."""
    def notify(self, args):
        if not _state['picking'] or _sel['busy']:
            return
        try:
            ents = [s.entity for s in args.currentSelection if s.entity is not None]
            if not ents:
                return
            _sel['busy'] = True
            for e in ents:
                if len(_state['refs']) >= MAX_REFS:
                    break
                if any(r['entity'] == e for r in _state['refs']):
                    continue
                err = _add_ref(e)
                if err:
                    _state['note'] = err
            try:
                adsk.core.Application.get().userInterface.activeSelections.clear()
            except Exception:
                pass
            kind, _, _ = _match()
            if len(_state['refs']) >= MAX_REFS or kind == 'ok' and (len(_state['refs']) >= 2 or not _extendable()):
                _stop_pick()                         # fully defined: stop and let them review
            else:
                _push()
        except Exception:
            adsk.core.Application.get().log('[Groma] pick failed:\n' + traceback.format_exc())
        finally:
            _sel['busy'] = False


_sel = {'handler': None, 'busy': False}


def _run_pick():
    """Start picking: no modal Fusion prompt, so the palette stays live (remove, constraints, Done)."""
    ui = adsk.core.Application.get().userInterface
    _sel['busy'] = True
    try:
        ui.activeSelections.clear()
    except Exception:
        pass
    _sel['busy'] = False
    if _sel['handler'] is None:
        h = _SelHandler()
        ui.activeSelectionChanged.add(h)
        _sel['handler'] = h
        _retained.append(h)
    _state['picking'] = True
    _push()


def _stop_pick(push=True):
    ui = adsk.core.Application.get().userInterface
    _state['picking'] = False
    h = _sel['handler']
    if h is not None:
        try:
            ui.activeSelectionChanged.remove(h)
        except Exception:
            pass
        _sel['handler'] = None
    if push:
        _push()


# --- creating --------------------------------------------------------------------------------------------------------------

def _target_component(design):
    """Datums go in the active component. References must be reachable from it."""
    comp = design.activeComponent
    if comp == design.rootComponent:
        return comp, None
    occ = design.activeOccurrence
    return comp, occ


def _in_context(entity, occ):
    """The entity as the active component sees it: native when it lives in the active occurrence."""
    if occ is None:
        return entity
    ctx = getattr(entity, 'assemblyContext', None)
    if ctx is not None and ctx == occ:
        return entity.nativeObject
    if ctx is None:
        return entity
    raise RuntimeError('With a component activated, pick references inside that component, or activate the top level.')


def _create():
    app = adsk.core.Application.get()
    design = adsk.fusion.Design.cast(app.activeProduct)
    kind, rule, R = _match()
    if kind != 'ok':
        raise RuntimeError('Not fully defined.')
    comp, occ = _target_component(design)
    R2 = [dict(r, entity=_in_context(r['entity'], occ)) for r in R]
    label = _state['name'].strip() or {'plane': 'Groma plane', 'axis': 'Groma axis', 'point': 'Groma point'}[_state['datum']]
    tl = design.timeline if design.designType == adsk.fusion.DesignTypes.ParametricDesignType else None
    res, helpers = _build(rule, R2, comp, label)
    if _state['name'].strip():
        res.name = _state['name'].strip()
    if tl is not None and helpers:
        try:
            first = helpers[0].timelineObject.index
            last = res.timelineObject.index
            grp = tl.timelineGroups.add(first, last)
            grp.name = res.name
        except Exception:
            pass
    return res.name, len(helpers)


class _RunCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            h = _RunExecute()
            args.command.execute.add(h)
            _retained.append(h)
        except Exception:
            adsk.core.Application.get().log('[Groma] ' + traceback.format_exc())


class _RunExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        fn = _run_pending.pop('fn', None)
        if fn is not None:
            fn()


def _run_as_command(fn):
    """Run fn inside a dialog-less command, so everything it makes is one undo step."""
    global _run_handler
    ui = adsk.core.Application.get().userInterface
    cd = ui.commandDefinitions.itemById(COMMAND_RUN_ID)
    if cd is not None and _run_handler is None:
        try:
            cd.deleteMe()
        except Exception:
            pass
        cd = None
    if cd is None:
        cd = ui.commandDefinitions.addButtonDefinition(COMMAND_RUN_ID, 'Groma', 'Create datum')
        _run_handler = _RunCreated()
        cd.commandCreated.add(_run_handler)
        _retained.append(_run_handler)
    _run_pending['fn'] = fn
    cd.execute()


def _do_create():
    try:
        _clear_graphics()
        name, helpers = _create()
        _state['refs'] = []
        _state['name'] = ''
        _state['note'] = f'Created {name}' + (f' (with {helpers} hidden helper{"s" if helpers > 1 else ""}).' if helpers else '.')
    except Exception as e:
        adsk.core.Application.get().log('[Groma] create failed:\n' + traceback.format_exc())
        _state['note'] = f'Could not create it: {e}'
    _push()


# --- palette ---------------------------------------------------------------------------------------------------------------

def _res_folder():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'resources', 'Groma')


def _send(action, data):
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


def _negate(expr):
    """'10 mm' -> '-10 mm' -> '10 mm'; anything more complex is wrapped: 'd1 + 2 mm' -> '-(d1 + 2 mm)'."""
    e = (expr or '0').strip()
    if e.startswith('-(') and e.endswith(')'):
        return e[2:-1].strip()
    if e.startswith('-'):
        return e[1:].strip()
    simple = e.replace(' ', '').replace('.', '').rstrip('abcdefghijklmnopqrstuvwxyz').isdigit()
    return f'-{e}' if simple else f'-({e})'


class _HTMLHandler(adsk.core.HTMLEventHandler):
    def notify(self, args):
        try:
            action = args.action
            try:
                data = json.loads(args.data) if args.data and args.data[:1] in '{[' else args.data
            except Exception:
                data = args.data
            if action == 'ready':
                _push()
            elif action == 'pick':
                if _state['picking']:
                    _stop_pick()
                else:
                    _run_pick()
            elif action == 'stoppick':
                _stop_pick()
            elif action == 'datum':
                if data in ALLOWED:
                    _state['datum'] = data
                    for r in _state['refs']:
                        r['auto'] = True
                    _retune()
                _push()
            elif action == 'constraint':
                r = _state['refs'][int(data['i'])]
                r['constraint'] = data['c']
                r['auto'] = False
                _retune()
                _push()
            elif action == 'value':
                r = _state['refs'][int(data['i'])]
                r['value'] = str(data['v'])
                _push()
            elif action == 'flip':
                r = _state['refs'][int(data['i'])]
                if r.get('value_kind') == 'along':
                    r['from_end'] = not r.get('from_end')          # measure from the other end
                else:
                    r['value'] = _negate((r.get('value') or '').strip())
                _push()
            elif action == 'remove':
                del _state['refs'][int(data)]
                _retune()
                _push()
            elif action == 'clear':
                _state['refs'] = []
                _push()
            elif action == 'name':
                _state['name'] = str(data or '')
            elif action == 'highlight':
                r = _state['refs'][int(data)]
                ui = adsk.core.Application.get().userInterface
                _sel['busy'] = True                      # showing it is not picking it
                try:
                    ui.activeSelections.clear()
                    if r['entity'] is not None and r['entity'].isValid:
                        ui.activeSelections.add(r['entity'])
                finally:
                    _sel['busy'] = False
            elif action == 'create':
                if _state['picking']:
                    _stop_pick(push=False)
                _run_as_command(_do_create)
            elif action == 'close':
                if _palette is not None:
                    _palette.isVisible = False
                _on_closed()
        except Exception:
            adsk.core.Application.get().log('[Groma] palette action failed:\n' + traceback.format_exc())
            _send('error', 'Something went wrong; see the Text Commands log.')


def _on_closed():
    _stop_pick(push=False)
    _clear_graphics()
    _state['refs'] = []
    _state['picking'] = False
    _refresh()


class _ClosedHandler(adsk.core.UserInterfaceGeneralEventHandler):
    def notify(self, args):
        global _palette
        _palette = None
        _on_closed()


def _open_palette():
    global _palette, _ph
    ui = adsk.core.Application.get().userInterface
    _palette = ui.palettes.itemById(PALETTE_ID)
    if _palette is None:
        url = pathlib.Path(os.path.join(_res_folder(), 'index.html')).as_uri()
        _palette = ui.palettes.add(PALETTE_ID, PALETTE_TITLE, url, True, True, True, 360, 520, True)
        _palette.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateFloating
        _ph = _HTMLHandler()
        _palette.incomingFromHTML.add(_ph)
        _retained.append(_ph)
        ch = _ClosedHandler()
        _palette.closed.add(ch)
        _retained.append(ch)
    else:
        _palette.isVisible = True
        if _ph is None:
            _ph = _HTMLHandler()
            _palette.incomingFromHTML.add(_ph)
            _retained.append(_ph)
            ch = _ClosedHandler()
            _palette.closed.add(ch)
            _retained.append(ch)
    _push()


class _CmdCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            # Creo-style preselection: whatever is selected when the button is pressed becomes the references.
            ui = adsk.core.Application.get().userInterface
            pre = []
            for i in range(ui.activeSelections.count):
                pre.append(ui.activeSelections.item(i).entity)
            _state['refs'] = []
            for e in pre[:MAX_REFS]:
                _add_ref(e)
            h = _CmdExecute()
            args.command.execute.add(h)
            _retained.append(h)
        except Exception:
            adsk.core.Application.get().log('[Groma] ' + traceback.format_exc())


class _CmdExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            design = adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)
            if not design:
                adsk.core.Application.get().userInterface.messageBox('Open a design first.', PALETTE_TITLE)
                return
            _open_palette()
        except Exception:
            adsk.core.Application.get().userInterface.messageBox(traceback.format_exc(), 'Groma')


def register(ui, handlers):
    cd = ui.commandDefinitions.itemById(COMMAND_ID)
    if cd is None:
        cd = ui.commandDefinitions.addButtonDefinition(
            COMMAND_ID, 'Groma',
            'Make a construction plane, axis or point the Creo way: pick up to three references and say how the '
            'datum relates to each (through, offset, parallel, normal, angle, tangent...).',
            _res_folder())
    h = _CmdCreated()
    cd.commandCreated.add(h)
    handlers.append(h)
    _retained.append(h)
    ws = ui.workspaces.itemById('FusionSolidEnvironment')
    panel = (ws.toolbarPanels.itemById(PANEL_ID) if ws else None) or ui.allToolbarPanels.itemById(PANEL_ID)
    if panel is None:
        adsk.core.Application.get().log('[Groma] Construct panel not found')
        return
    ctrl = panel.controls.itemById(COMMAND_ID)
    if ctrl is None:
        anchor = panel.controls.itemById('CoordinateSystemCommand')
        ctrl = panel.controls.addCommand(cd, 'CoordinateSystemCommand', True) if anchor else panel.controls.addCommand(cd)
    ctrl.isVisible = True
    ctrl.isPromoted = True


def unregister(ui):
    global _palette, _ph, _run_handler
    try:
        _stop_pick(push=False)
    except Exception:
        pass
    _clear_graphics()
    for pid in (PANEL_ID,):
        try:
            ws = ui.workspaces.itemById('FusionSolidEnvironment')
            panel = (ws.toolbarPanels.itemById(pid) if ws else None) or ui.allToolbarPanels.itemById(pid)
            c = panel.controls.itemById(COMMAND_ID) if panel else None
            if c:
                c.deleteMe()
        except Exception:
            pass
    for cid in (COMMAND_ID, COMMAND_RUN_ID):
        try:
            cd = ui.commandDefinitions.itemById(cid)
            if cd:
                cd.deleteMe()
        except Exception:
            pass
    try:
        if _palette is not None:
            _palette.deleteMe()
    except Exception:
        pass
    _palette = None
    _ph = None
    _run_handler = None
    _retained.clear()
