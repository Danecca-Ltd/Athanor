"""Petrify - Fusion add-in.

Solid > Modify > Petrify has two modes, picked automatically:

Assembly mode (more than one visible solid body) turns the active part or
assembly into one solid "petrified" body in a new internal component:

1. Every visible solid body (assembly bodies included) is copied into root
   space as a temporary B-Rep and united into one solid. Faces where parts
   touch, and parts buried inside other parts, disappear in the union.
2. Sealed internal cavities (void shells of the union) are filled by deleting
   their faces. Through-holes, pockets and gaps that reach the outside stay open.
   With Fill = Envelope, everything enclosed along X, Y and Z is also filled,
   even if the inside leaks to the outside (see "Envelope fill" below).
3. The result goes into a new, unsaved design (the source design is not changed;
   recommended for large assemblies) or, if the user unticks that, a new component
   in the design: one body "<name> petrified", with a copy of
   the default material, "<name> material", whose density is tuned so the
   petrified body weighs exactly what the original bodies weigh, or a mass the
   user types into the dialog.
4. Optionally, a construction point "Center of mass" marks the original
   centre of mass.
The source design is never modified.

Fill = Gutted skips all of that: no union and no fill. The parts that can be seen
from outside are copied as they are, with their own colors, into a new, unsaved
design (the source design is not changed); everything inside is left out (see
"Gutted mode" below).
Made for a customer STEP with no internals; minutes instead of hours.

Single-body mode (exactly one visible solid body, e.g. a petrified body with its
source parts hidden, or a one-body part) fills that body's cavities in place
and re-tunes its material density so its mass stays the same (or matches a
manual mass).

Either way the whole run is one undo step.
"""

import adsk.core
import adsk.fusion
import contextlib
import json
import math
import os
import re
import shutil
import sys
import time
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))


def _addins_install_path():
    """Fusion's ApplicationPlugins folder for this platform."""
    if sys.platform == 'win32':
        base = os.environ.get('APPDATA', '')
    elif sys.platform == 'darwin':
        base = os.path.join(os.path.expanduser('~'), 'Library', 'Application Support')
    else:
        return ''
    return os.path.join(base, 'Autodesk', 'ApplicationPlugins')

PETRIFY_VERSION = '2.4.0'

# Command IDs keep the add-in's former name (Shrinkwrap) so Fusion toolbar
# customisations made before the rename keep working. Don't rename them.
CMD_ID = 'DaneccaShrinkwrapCmd'
CMD_NAME = 'Petrify'
CMD_TOOLTIP = ('Create a solid body from the external surfaces of the whole design, '
               'in a new design or component, with a material that matches the original mass. '
               'On a single-body design, fills that body\'s cavities in place.')
WORKSPACE_ID = 'FusionSolidEnvironment'
PANEL_ID = 'SolidModifyPanel'

# Marks components created by Petrify so a re-run ignores them. The group
# keeps the former name: outputs made before the rename carry this marker
# in saved designs, and must still be recognised. Don't rename it.
ATTR_GROUP = 'Shrinkwrap'
ATTR_OUTPUT = 'output'

COM_POINT_NAME = 'Center of mass'
DENSITY_PROPERTY_ID = 'structural_Density'

# Bounding boxes closer than this (cm) are considered identical.
BOX_TOLERANCE = 1e-4
# Relative mass error we accept after density tuning.
MASS_TOLERANCE = 1e-6
# Less added volume than this (cm^3) counts as "nothing was filled".
MIN_ADDED_VOLUME = 1e-6
# Densest real material is osmium, 22.6 g/cm^3. Anything above this (kg/cm^3) is a
# placeholder material (e.g. one set huge on purpose to flag "material not chosen").
MAX_REAL_DENSITY = 0.025
# A pair of bodies that won't unite gets this many tries with other partners.
UNION_TRIES = 3

ACCURACY = adsk.fusion.CalculationAccuracy.VeryHighCalculationAccuracy

# Envelope fill (all lengths in cm)
# Detail level -> grid cells along the model's longest side. Ray count (and
# time) grows with the square of this.
DETAIL_COARSE = 'Coarse'
DETAIL_NORMAL = 'Normal'
DETAIL_FINE = 'Fine'
DETAIL_CELLS = {DETAIL_COARSE: 50, DETAIL_NORMAL: 100, DETAIL_FINE: 200}
DEFAULT_WALL = 0.3              # default wall thickness: 3 mm
ENVELOPE_MIN_CELL = 0.05        # never finer than 0.5 mm
ENVELOPE_MIN_CORNERS = 2        # a cell needs this many corner rays to hit
ENVELOPE_PAD = 1.0              # rays start this far outside the bounding box
ENVELOPE_SNAP = 0.001           # fill boundaries snap (inwards) to a 10 µm grid
ENVELOPE_ROUND = 6              # strips float noise so equal spans compare equal
ENVELOPE_MIN_THICKNESS = 1e-4   # ignore cells thinner than this
PROGRESS_EVERY = 20             # rays between progress updates / cancel checks
KEEP_ALIVE_EVERY = 50           # bodies between doEvents calls in loops over the whole design
LOG_RAYS_EVERY = 500            # rays between envelope progress lines in the log

# Run logs: one file per run, newest LOG_KEEP kept.
LOG_DIR = os.path.join(os.path.expanduser('~'), 'Documents', 'Petrify logs')
LOG_KEEP = 30
# Bodies whose union froze Fusion, per design, skipped in later runs. Written
# by the freeze recovery below; delete an entry (or the file) to retry it.
PROBLEM_FILE = os.path.join(LOG_DIR, 'problem bodies.json')
# Names the body being united; left behind only if Fusion dies mid-union.
PENDING_FILE = os.path.join(LOG_DIR, 'union in progress.json')

# Before v2.0.0 this add-in was called Shrinkwrap (see _retire_legacy_addin).
LEGACY_BUNDLE = 'Shrinkwrap.bundle'
LEGACY_STUB_MARKER = 'MIGRATION_STUB = True'   # in the stub's Contents/Shrinkwrap.py
LEGACY_LOG_DIR = os.path.join(os.path.expanduser('~'), 'Documents', 'Shrinkwrap logs')
LEGACY_CARRIED_FILES = ('problem bodies.json',)

# Dialog inputs
INPUT_COM = 'add_com'
INPUT_FILL = 'fill_mode'
INPUT_DETAIL = 'detail'
INPUT_WALL = 'wall_thickness'
INPUT_MASS_SOURCE = 'mass_source'
INPUT_MASS = 'manual_mass'
INPUT_INFO = 'info'
INPUT_COLORS = 'keep_colors'
INPUT_SKIN = 'skin_only'
INPUT_ESTIMATE = 'estimate'
INPUT_HEAVY = 'heavy_parts'
INPUT_NEW_DESIGN = 'new_design'
FILL_SEALED = 'Sealed cavities only'
FILL_ENVELOPE = 'Envelope (fill all internals)'
FILL_GUTTED = 'Gutted (outside parts only)'
MASS_FROM_MODEL = 'Inherit from model'
MASS_MANUAL = 'Set manually'

# Dialog choices remembered between runs in this Fusion session.
_last_options = {'add_com': True, 'envelope': False, 'detail': DETAIL_COARSE,
                 'wall': DEFAULT_WALL, 'manual': False, 'mass': None, 'colors': True,
                 'skin': False, 'gutted': False}

# Choices remembered across Fusion sessions (Heavy parts, new design).
SETTINGS_FILE = os.path.join(LOG_DIR, 'settings.json')


def _load_settings():
    try:
        with open(SETTINGS_FILE, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_setting(key, value):
    data = _load_settings()
    if data.get(key) == value:
        return
    data[key] = value
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)
    except OSError:
        pass


# Keep colors: a petrified face takes the appearance of the source face found
# within this distance (cm) of a point on it.
COLOR_TOLERANCE = 1e-3

handlers = []  # Keeps event handlers alive (see the development guide, section 5)


def _app():
    return adsk.core.Application.get()


def _log(msg):
    """Log to the Text Commands window and, during a run, to the run's log file."""
    try:
        _app().log(f'[Petrify] {msg}')
    except Exception:
        pass
    if _run_log:
        _run_log.write(msg)


class _RunLog:
    """One log file per run, flushed to disk after every line.

    If Fusion freezes or crashes mid-run, the file still ends with the last
    step that started, which is the one it got stuck on.
    """

    def __init__(self, title):
        os.makedirs(LOG_DIR, exist_ok=True)
        stamp = time.strftime('%Y-%m-%d_%H-%M-%S')
        self.path = os.path.join(LOG_DIR, f'{title.lower().replace(" ", "-")}_{stamp}.log')
        self._file = open(self.path, 'a', encoding='utf-8')
        self._start = time.perf_counter()
        self._prune()

    def write(self, msg):
        try:
            elapsed = time.perf_counter() - self._start
            self._file.write(f'{time.strftime("%H:%M:%S")} +{elapsed:8.1f}s  {msg}\n')
            self._file.flush()
            os.fsync(self._file.fileno())
        except Exception:
            pass

    def close(self):
        try:
            self._file.close()
        except Exception:
            pass

    @staticmethod
    def _prune():
        """Keep only the newest LOG_KEEP log files."""
        try:
            logs = sorted((f for f in os.listdir(LOG_DIR) if f.endswith('.log')),
                          key=lambda f: os.path.getmtime(os.path.join(LOG_DIR, f)))
            for name in logs[:-LOG_KEEP]:
                os.remove(os.path.join(LOG_DIR, name))
        except Exception:
            pass


_run_log = None  # the _RunLog of the run in progress, if any


@contextlib.contextmanager
def _logged_run(title):
    """Open a run log for the duration of a command, and log any crash in it."""
    global _run_log
    try:
        _run_log = _RunLog(title)
    except Exception:
        _run_log = None
    try:
        app = _app()
        doc = app.activeDocument
        _log(f'{title} v{PETRIFY_VERSION} | Fusion {app.version} | '
             f'document "{doc.name if doc else "?"}"')
        yield _run_log
        _log('Finished.')
    except Exception:
        _log('Stopped with an error:\n' + traceback.format_exc())
        raise
    finally:
        if _run_log:
            _run_log.close()
        _run_log = None


def _log_path_line():
    return f'Log: {_run_log.path}' if _run_log else ''


def _describe_body(body):
    """Size facts about a body for the log (cheap properties only)."""
    try:
        box = body.boundingBox
        size = box.maxPoint.vectorTo(box.minPoint).length * 10
        return f'{body.faces.count} faces, {body.edges.count} edges, {size:.0f} mm across'
    except Exception as e:
        return f'(could not describe: {e})'


class PetrifyError(Exception):
    """A failure we report to the user without a traceback."""


class _Cancelled(Exception):
    """The user pressed Cancel in a progress dialog."""


class _Timings:
    """Wall-clock time per step, in the order the steps first ran."""

    def __init__(self):
        self._seconds = {}

    @contextlib.contextmanager
    def phase(self, label):
        start = time.perf_counter()
        try:
            yield
        finally:
            self._seconds[label] = self._seconds.get(label, 0.0) + time.perf_counter() - start

    def total(self):
        return sum(self._seconds.values())

    def seconds(self, label):
        return self._seconds.get(label, 0.0)

    def summary(self):
        return ' · '.join(f'{label} {_format_seconds(s)}' for label, s in self._seconds.items())


def _format_seconds(seconds):
    if seconds < 10:
        return f'{seconds:.1f} s'
    if seconds < 60:
        return f'{seconds:.0f} s'
    return f'{int(seconds // 60)} min {seconds % 60:.0f} s'


def _strip_version(name):
    """Drop Fusion's ' v12' version suffix."""
    return re.sub(r'\s+v\d+$', '', name or '').strip()


# ----------------------------------------------------------------------------
# Collecting source bodies
# ----------------------------------------------------------------------------

def _is_output_component(comp):
    try:
        return bool(comp.attributes.itemByName(ATTR_GROUP, ATTR_OUTPUT))
    except Exception:
        return False


def _is_output_occurrence(occ):
    """True if this occurrence, or any parent of it, is a previous Petrify output."""
    cur = occ
    while cur:
        if _is_output_component(cur.component):
            return True
        cur = cur.assemblyContext
    return False


def _collect_bodies(design):
    """Visible solid bodies of the design, as proxies in root context.

    Previous Petrify outputs are left out.
    Returns (bodies, hidden_count, non_solid_count).
    """
    root = design.rootComponent
    bodies = []
    counts = {'hidden': 0, 'non_solid': 0}

    def consider(body):
        if not body.isSolid:
            counts['non_solid'] += 1
        elif not body.isVisible:
            counts['hidden'] += 1
        else:
            bodies.append(body)

    for body in root.bRepBodies:
        consider(body)
    for i, occ in enumerate(root.allOccurrences):
        _keep_alive(i)
        if _is_output_occurrence(occ):
            continue
        for body in occ.bRepBodies:
            consider(body)

    return bodies, counts['hidden'], counts['non_solid']


def _keep_alive(i, every=KEEP_ALIVE_EVERY):
    """Let Fusion process its messages every `every` steps of a long loop.

    Without it, Windows shows "Fusion is not responding" after a few seconds.
    """
    if i % every == 0:
        adsk.doEvents()


def _extent(bodies):
    """Root-space bounding box of bodies: (min [x, y, z], max [x, y, z])."""
    mn = [math.inf] * 3
    mx = [-math.inf] * 3
    for i, b in enumerate(bodies):
        _keep_alive(i)
        box = b.boundingBox
        lo = _box_list(box.minPoint)
        hi = _box_list(box.maxPoint)
        for k in range(3):
            mn[k] = min(mn[k], lo[k])
            mx[k] = max(mx[k], hi[k])
    return mn, mx


def _visible_output_bodies(design):
    bodies = []
    for occ in design.rootComponent.allOccurrences:
        if _is_output_component(occ.component):
            bodies.extend(b for b in occ.bRepBodies if b.isSolid and b.isVisible)
    return bodies


def _face_count(bodies):
    total = 0
    for i, b in enumerate(bodies):
        _keep_alive(i)
        total += b.faces.count
    return total


def _find_single_body(design, collected=None):
    """The body to refill in single-body mode, or None for assembly mode.

    That's the only visible solid body in the design, or, when every source
    body is hidden, the only visible Petrify output body. collected: a
    _collect_bodies() result to reuse.
    """
    bodies, _hidden, _non_solid = collected or _collect_bodies(design)
    if len(bodies) == 1:
        return bodies[0]
    if bodies:
        return None
    outputs = _visible_output_bodies(design)
    return outputs[0] if len(outputs) == 1 else None


def _mass_properties(bodies):
    """Mass facts of bodies, in one pass over their physical properties.

    Returns (total mass kg, mass-weighted centre of mass Point3D in root space or
    None, impossible densities). The last lists materials denser than any real one:
    [(material name, g/cm^3, body count, kg)], heaviest first.
    """
    total = 0.0
    sx = sy = sz = 0.0
    found = {}
    for i, body in enumerate(bodies):
        _keep_alive(i)
        props = body.getPhysicalProperties(ACCURACY)
        m = props.mass
        c = props.centerOfMass
        total += m
        sx += m * c.x
        sy += m * c.y
        sz += m * c.z
        if props.density > MAX_REAL_DENSITY:
            name = body.material.name if body.material else '(no material)'
            entry = found.setdefault(name, [props.density * 1000, 0, 0.0])
            entry[1] += 1
            entry[2] += m
    odd = sorted(((n, d, c, m) for n, (d, c, m) in found.items()), key=lambda r: -r[3])
    if total <= 0:
        return 0.0, None, odd
    return total, adsk.core.Point3D.create(sx / total, sy / total, sz / total), odd


def _body_label(body):
    if body.assemblyContext:
        return f'{body.assemblyContext.fullPathName} / {body.name}'
    return body.name


# ----------------------------------------------------------------------------
# Building the petrified geometry
# ----------------------------------------------------------------------------

def _path_transform(occ):
    """Occurrence-to-root transform built by walking the assembly path."""
    m = adsk.core.Matrix3D.create()
    cur = occ
    while cur:
        native = cur.nativeObject or cur
        m.transformBy(native.transform2)
        cur = cur.assemblyContext
    return m


def _box_within(inner, outer, tol=BOX_TOLERANCE):
    return all(o - tol <= i for i, o in zip(_box_list(inner.minPoint), _box_list(outer.minPoint))) and \
        all(i <= o + tol for i, o in zip(_box_list(inner.maxPoint), _box_list(outer.maxPoint)))


def _box_list(point):
    return (point.x, point.y, point.z)


def _sits_where(candidate, body):
    """True if a temporary copy sits where the (root-space) proxy body does.

    Compares the first vertex: a proxy's bounding box is its component box
    transformed and re-boxed, so for a part rotated by an odd angle it is
    looser than the copy's own box and box equality never holds. Bodies
    without vertices (a sphere) fall back to "copy's box within the proxy's".
    """
    if body.vertices.count and candidate.vertices.count:
        return body.vertices.item(0).geometry.distanceTo(
            candidate.vertices.item(0).geometry) < BOX_TOLERANCE
    return _box_within(candidate.boundingBox, body.boundingBox)


def _root_space_copy(tbm, body):
    """Temporary copy of a (possibly proxy) body, positioned in root space.

    Whether TemporaryBRepManager.copy() of a proxy already applies the
    occurrence transform isn't documented (in Fusion 2707 it does), so check
    the copy against the proxy and transform only if needed.
    """
    tmp = tbm.copy(body)
    if tmp is None:
        return None
    occ = body.assemblyContext
    if occ is None or _sits_where(tmp, body):
        return tmp

    for transform in (occ.transform2, _path_transform(occ)):
        candidate = tbm.copy(body)
        if candidate and tbm.transform(candidate, transform) and _sits_where(candidate, body):
            return candidate

    _log(f'Could not place "{body.name}" in {occ.fullPathName}; using untransformed copy')
    return tmp


def _boolean(tbm, target, tool, boolean_type):
    """TemporaryBRepManager.booleanOperation that reports failure instead of raising.

    Fusion raises (e.g. ASM_BAD_CONTAINMENT on nearly coincident faces) as well
    as returning False. Either way the target may be damaged, so callers keep
    a copy to fall back to.
    """
    try:
        return tbm.booleanOperation(target, tool, boolean_type)
    except Exception as e:
        _log(f'Boolean {boolean_type} failed: {e}'.splitlines()[0])
        return False


# ----------------------------------------------------------------------------
# Freeze recovery
#
# Fusion's geometry engine can hang for good on some unions (e.g. a nut whose
# bore sits exactly on a thread cylinder), and Python can't interrupt it. So
# before each union the body is named in PENDING_FILE, which is removed again
# afterwards. If Fusion dies mid-union the file survives; the next run moves
# that body into PROBLEM_FILE, and bodies listed there for the design are
# skipped from then on (their mass still counts).
# ----------------------------------------------------------------------------

def _load_problems():
    try:
        with open(PROBLEM_FILE, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        _log(f'Could not read {PROBLEM_FILE}: {e}')
        return {}


def _save_problems(data):
    os.makedirs(LOG_DIR, exist_ok=True)
    tmp = PROBLEM_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, PROBLEM_FILE)


def _recover_from_freeze():
    """If the last run died mid-union, record that body as a problem.

    Returns (design_key, body_label) of the recovered body, or None.
    """
    try:
        with open(PENDING_FILE, encoding='utf-8') as f:
            pending = json.load(f)
    except FileNotFoundError:
        return None
    except Exception:
        pending = {}
    _clear_pending()
    design_key, label = pending.get('design'), pending.get('body')
    if not (design_key and label):
        return None
    data = _load_problems()
    labels = data.setdefault(design_key, [])
    if label not in labels:
        labels.append(label)
        _save_problems(data)
    _log(f'Previous run froze while uniting "{label}" in "{design_key}"; '
         'it will be skipped from now on.')
    return design_key, label


def _mark_pending(design_key, label):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(PENDING_FILE, 'w', encoding='utf-8') as f:
            json.dump({'design': design_key, 'body': label,
                       'started': time.strftime('%Y-%m-%d %H:%M:%S')}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        pass


def _clear_pending():
    try:
        os.remove(PENDING_FILE)
    except Exception:
        pass


class _Piece:
    """A temporary body being built up, and the source bodies it holds."""

    def __init__(self, body, labels):
        self.body = body
        self.labels = labels
        self.fails = 0

    def name(self):
        if len(self.labels) == 1:
            return f'"{self.labels[0]}"'
        return f'"{self.labels[0]}" (+{len(self.labels) - 1} more)'


def _spatial_key(box, lo, span):
    """Morton (Z-order) code of a box centre, so neighbours in the list are neighbours in space."""
    code = 0
    cells = []
    for k, (a, b) in enumerate(zip(_box_list(box.minPoint), _box_list(box.maxPoint))):
        t = ((a + b) / 2 - lo[k]) / span[k] if span[k] > 0 else 0.0
        cells.append(min(1023, max(0, int(t * 1024))))
    for bit in range(10):
        for k in range(3):
            code |= ((cells[k] >> bit) & 1) << (3 * bit + k)
    return code


def _unite(tbm, a, b):
    """Unite piece b into piece a. False (and a unchanged) if the boolean fails or breaks the solid.

    The piece with fewer faces is the target, so the backup copy stays cheap.
    """
    if a.body.faces.count > b.body.faces.count:
        a, b = b, a
    backup = tbm.copy(a.body)
    ok = _boolean(tbm, a.body, b.body, adsk.fusion.BooleanTypes.UnionBooleanType)
    if ok and not a.body.isSolid:
        _log('    result was not a valid solid; undone')
        ok = False
    if not ok:
        a.body = backup
        return None
    return _Piece(a.body, a.labels + b.labels)


def _union_bodies(tbm, bodies, progress, design_key, skip):
    """Unite all bodies into one temporary body, leaving out labels in skip.

    Unites neighbouring pairs, then pairs of pairs, like a tournament, so each
    boolean works on small pieces instead of adding body after body to one
    ever-growing result (the last of 5,782 bodies took 8 s each that way).
    Every union must leave a valid solid; a pair that won't unite is retried
    with other partners, and a body that keeps failing is left out.

    Returns (result_body, failed_names, skipped_names). result_body is None if
    cancelled or nothing could be copied.
    """
    failed = []
    skipped = []
    pieces = []
    sources = {}        # label -> source body, to split a group that won't unite
    n = len(bodies)

    def cancelled():
        adsk.doEvents()
        if progress.wasCancelled:
            _log('Union cancelled by user.')
            return True
        return False

    try:
        progress.message = 'Copying body %v of %m'
        progress.maximumValue = max(1, n)
        for i, body in enumerate(bodies):
            progress.progressValue = i
            if i % 20 == 0 and cancelled():
                return None, failed, skipped
            label = _body_label(body)
            if label in skip:
                skipped.append(label)
                _log(f'Copy {i + 1}/{n}: "{label}" SKIPPED (froze Fusion in an earlier run)')
                continue
            tmp = _root_space_copy(tbm, body)
            if tmp is None:
                failed.append(label)
                _log(f'Copy {i + 1}/{n}: "{label}" copy FAILED')
                continue
            pieces.append(_Piece(tmp, [label]))
            sources[label] = body
        _log(f'Copied {len(pieces)} bodies')
        if not pieces:
            return None, failed, skipped

        lo = [min(_box_list(p.body.boundingBox.minPoint)[k] for p in pieces) for k in range(3)]
        hi = [max(_box_list(p.body.boundingBox.maxPoint)[k] for p in pieces) for k in range(3)]
        span = [b - a for a, b in zip(lo, hi)]
        pieces.sort(key=lambda p: _spatial_key(p.body.boundingBox, lo, span))

        total = len(pieces) - 1
        done = 0
        rnd = 0
        progress.message = 'Uniting: %v of %m'
        progress.maximumValue = max(1, total)
        while len(pieces) > 1:
            rnd += 1
            _log(f'Union round {rnd}: {len(pieces)} pieces')
            nxt, retry = [], []
            for k in range(0, len(pieces) - 1, 2):
                progress.progressValue = done
                if cancelled():
                    return None, failed, skipped
                a, b = pieces[k], pieces[k + 1]
                # Logged before the slow call, so a freeze leaves this as the last line. The
                # freeze marker names b's first body: exact in round 1, a best guess later.
                _log(f'Union {done + 1}/{total}: {a.name()} + {b.name()}')
                _mark_pending(design_key, b.labels[0])
                start = time.perf_counter()
                united = _unite(tbm, a, b)
                if united:
                    done += 1
                    nxt.append(united)
                    _log(f'  united ({time.perf_counter() - start:.2f} s); '
                         f'{united.body.faces.count} faces')
                    continue
                _log(f'  union FAILED ({time.perf_counter() - start:.2f} s)')
                for p in (a, b):
                    p.fails += 1
                # Keep a in place, send b to the end so both meet new partners next round.
                # Only a single body is given up on; a group keeps trying.
                for p, dest in ((a, nxt), (b, retry)):
                    if p.fails < UNION_TRIES or len(p.labels) > 1:
                        dest.append(p)
                    else:
                        failed.extend(p.labels)
                        total -= 1
                        _log(f'  left out after {UNION_TRIES} failed tries: {p.name()}')
            if len(pieces) % 2:
                nxt.append(pieces[-1])
            if len(nxt) + len(retry) == len(pieces):
                # Nothing united this round: what is left won't go together.
                pieces = nxt + retry
                break
            pieces = nxt + retry
    finally:
        _clear_pending()

    if len(pieces) > 1:
        # Pieces that won't join the biggest: usually one body in a group is the culprit, so
        # split each group back into its bodies and add them to the biggest one by one.
        pieces.sort(key=lambda p: -p.body.volume)
        main = pieces[0]
        rest = [label for p in pieces[1:] for label in p.labels]
        _log(f'{len(pieces) - 1} pieces would not join the biggest; '
             f'adding their {len(rest)} bodies one by one')
        progress.message = 'Adding leftover body %v of %m'
        progress.maximumValue = max(1, len(rest))
        try:
            for i, label in enumerate(rest):
                progress.progressValue = i
                if cancelled():
                    return None, failed, skipped
                _log(f'Leftover {i + 1}/{len(rest)}: "{label}"')
                _mark_pending(design_key, label)
                start = time.perf_counter()
                tmp = _root_space_copy(tbm, sources[label])
                joined = _unite(tbm, main, _Piece(tmp, [label])) if tmp else None
                if joined:
                    main = joined
                    _log(f'  united ({time.perf_counter() - start:.2f} s)')
                else:
                    failed.append(label)
                    _log(f'  left out ({time.perf_counter() - start:.2f} s)')
        finally:
            _clear_pending()
        pieces = [main]
    progress.progressValue = progress.maximumValue
    return pieces[0].body, failed, skipped


def _union_all(tbm, bodies, what):
    """Unite many small bodies pairwise, like a tournament.

    Much cheaper than adding them one by one to an ever-growing body. A pair
    that won't unite keeps the first body and drops the second.
    Returns (body or None, number of pieces dropped).
    """
    bodies = [b for b in bodies if b]
    dropped = 0
    _log(f'{what}: uniting {len(bodies)} boxes')
    while len(bodies) > 1:
        merged = []
        for a, b in zip(bodies[0::2], bodies[1::2]):
            backup = tbm.copy(a)
            if not _boolean(tbm, a, b, adsk.fusion.BooleanTypes.UnionBooleanType):
                a = backup
                dropped += 1
                _log(f'{what}: a union failed; one piece was dropped')
            merged.append(a)
        if len(bodies) % 2:
            merged.append(bodies[-1])
        bodies = merged
    return (bodies[0] if bodies else None), dropped


def _fill_cavities(tbm, body):
    """Fill sealed internal cavities by deleting the faces of void shells.

    Returns (body, cavities_filled, warning). On failure the original,
    unfilled body is returned with a warning.
    """
    void_faces = []
    cavities = 0
    for lump in body.lumps:
        for shell in lump.shells:
            if shell.isVoid:
                cavities += 1
                void_faces.extend(shell.faces)

    _log(f'Sealed cavities: {cavities} found ({len(void_faces)} faces)')
    if not void_faces:
        return body, 0, None

    backup = tbm.copy(body)
    volume_before = body.volume
    try:
        ok = tbm.deleteFaces(void_faces, True)
    except Exception:
        ok = False
    if ok and body.isSolid and body.volume > volume_before:
        return body, cavities, None

    _log(f'Cavity fill failed (ok={ok}); keeping {cavities} cavities')
    return backup, 0, f'{cavities} internal cavities could not be filled and were left hollow.'


# ----------------------------------------------------------------------------
# Envelope fill
#
# Sealed-cavity filling fails as soon as the inside connects to the outside,
# even through a hairline clearance. Envelope mode doesn't care about leaks.
# Along each axis it casts rays through the model on a uniform grid. Each ray
# needs only its first and last hit: the fill runs from one wall thickness
# inside the first hit to one wall thickness inside the last (see
# _RayCaster.span), so the outer skin, and any hole or pocket shallower than
# the wall thickness, is never filled. A grid cell is filled over the range its
# corner rays share; corners whose rays miss are ignored, so cells at the
# walls are filled too. The three axis fills are intersected, so a region is
# filled only if it's at least a wall thickness inside the skin along X, Y and
# Z. That trims each axis's fill exactly to the walls and keeps exterior
# pockets and the spaces between protruding parts open.
# ----------------------------------------------------------------------------

class _RayCaster:
    """Casts rays and turns the hits into fill ranges.

    accept(face) decides which hit faces count (e.g. ignore previous outputs,
    or only the one body being refilled).
    """

    def __init__(self, root, accept, wall, progress, skin=None):
        self.root = root
        self.accept = accept
        self.wall = wall
        self.progress = progress
        self.count = 0
        # If a set: collects the labels of bodies owning a first or last hit, i.e.
        # bodies seen from outside (the "skin").
        self.skin = skin

    def span(self, origin, direction, axis):
        """(lo, hi) range to fill along axis on this ray, or None if it hits nothing.

        lo/hi are the first/last hit moved one wall thickness inwards. lo >= hi
        (nothing to fill) is still returned, so a cell with this corner stays
        empty rather than ignoring it.
        """
        hit_points = adsk.core.ObjectCollection.create()
        faces = self.root.findBRepUsingRay(
            origin, direction, adsk.fusion.BRepEntityTypes.BRepFaceEntityType,
            -1.0, True, hit_points)
        self.count += 1
        if self.count % LOG_RAYS_EVERY == 0:
            _log(f'  {self.count} rays cast')
        if self.progress:
            self.progress.tick(self.count)
        # Only the outermost accepted hits matter. A ray through a dense assembly crosses
        # hundreds of faces, so read just the hit positions, then ask accept() about faces
        # from each end inwards until one counts (usually the very first one).
        n = hit_points.count
        if not n:
            return None
        coords = [_coord(hit_points.item(i), axis) for i in range(n)]
        if self.accept is None:
            first = min(range(n), key=coords.__getitem__)
            last = max(range(n), key=coords.__getitem__)
        else:
            order = sorted(range(n), key=coords.__getitem__)
            first = next((i for i in order if self.accept(faces.item(i))), None)
            if first is None:
                return None
            last = next(i for i in reversed(order) if self.accept(faces.item(i)))
        if self.skin is not None:
            for i in {first, last}:
                self.skin.add(_body_label(faces.item(i).body))
        return _snap(coords[first] + self.wall, coords[last] - self.wall)


def _accept_non_output(design=None):
    """Hit filter for assembly mode: everything except previous outputs.

    None (accept every hit, no per-face check) when the design has no previous output.
    """
    if design is not None and not any(_is_output_component(c) for c in design.allComponents):
        return None
    cache = {}

    def accept(face):
        occ = face.assemblyContext
        if occ is None:
            return True
        key = occ.fullPathName
        if key not in cache:
            cache[key] = not _is_output_occurrence(occ)
        return cache[key]
    return accept


def _accept_only(body):
    """Hit filter for single-body mode: only faces of this body."""
    def key(b):
        occ = b.assemblyContext
        return (occ.fullPathName if occ else '', b.name)
    wanted = key(body)
    return lambda face: key(face.body) == wanted


class _RayProgress:
    """Progress dialog for ray casting, with a cancel check."""

    def __init__(self, total):
        self.dialog = _app().userInterface.createProgressDialog()
        self.dialog.isCancelButtonShown = True
        self.dialog.show(CMD_NAME, 'Envelope: casting ray %v of %m', 0, max(1, total))

    def tick(self, count):
        # Let Fusion catch up after every ray: on a big assembly a ray takes ~0.3 s, and
        # 20 rays without a break is long enough for Windows to call Fusion "not responding".
        if count % PROGRESS_EVERY == 0:
            self.dialog.progressValue = count
        adsk.doEvents()
        if self.dialog.wasCancelled:
            raise _Cancelled()

    def hide(self):
        self.dialog.hide()


def _snap(lo, hi):
    """Shrink a span onto the ENVELOPE_SNAP grid.

    Spans from different rays on the same wall then come out identical (so
    their boxes merge, and faces line up exactly) instead of nanometres apart,
    which Fusion's booleans can't cope with.
    """
    lo = math.ceil(round(lo / ENVELOPE_SNAP, 3)) * ENVELOPE_SNAP
    hi = math.floor(round(hi / ENVELOPE_SNAP, 3)) * ENVELOPE_SNAP
    return (round(lo, ENVELOPE_ROUND), round(hi, ENVELOPE_ROUND))


def _coord(point, axis):
    return (point.x, point.y, point.z)[axis]


def _make_point(coords):
    return adsk.core.Point3D.create(coords[0], coords[1], coords[2])


def _unit(axis):
    c = [0.0, 0.0, 0.0]
    c[axis] = 1.0
    return adsk.core.Vector3D.create(c[0], c[1], c[2])


def _merge_cells(cells, nu, nv):
    """Merge equal-span grid cells into rectangles: [(i0, i1, j0, j1, span)]."""
    rects = []
    open_runs = {}
    for j in range(nv):
        runs = []
        i = 0
        while i < nu:
            span = cells[i][j]
            if span is None:
                i += 1
                continue
            i0 = i
            while i + 1 < nu and cells[i + 1][j] == span:
                i += 1
            runs.append((i0, i, span))
            i += 1
        still_open = {}
        for i0, i1, span in runs:
            key = (i0, i1, span)
            rect = open_runs.pop(key, None) or [i0, i1, j, j, span]
            rect[3] = j
            still_open[key] = rect
        rects.extend(open_runs.values())
        open_runs = still_open
    rects.extend(open_runs.values())
    return rects


def _grid_cells(nodes, nu, nv):
    """Cell spans from node spans: the range all hitting corners share.

    Corners whose ray missed are ignored (at least ENVELOPE_MIN_CORNERS must
    hit), so cells at the edge of the silhouette are filled too; the other two
    axes trim them back to the walls.
    """
    cells = [[None] * nv for _ in range(nu)]
    for i in range(nu):
        for j in range(nv):
            corners = [c for c in (nodes[i][j], nodes[i + 1][j],
                                   nodes[i][j + 1], nodes[i + 1][j + 1]) if c is not None]
            if len(corners) < ENVELOPE_MIN_CORNERS:
                continue
            lo = max(c[0] for c in corners)
            hi = min(c[1] for c in corners)
            if hi - lo > ENVELOPE_MIN_THICKNESS:
                cells[i][j] = (lo, hi)
    return cells


def _axis_fill(tbm, caster, mn, mx, axis, cell, timings):
    """Fill for one axis: (body or None if nothing to fill, pieces dropped, grid).

    grid describes the cells, for _wholly_inside().
    """
    u, v = [a for a in range(3) if a != axis]
    nu = max(1, int(round((mx[u] - mn[u]) / cell)))
    nv = max(1, int(round((mx[v] - mn[v]) / cell)))
    du = (mx[u] - mn[u]) / nu
    dv = (mx[v] - mn[v]) / nv
    direction = _unit(axis)
    _log(f'Envelope axis {"XYZ"[axis]}: {(nu + 1) * (nv + 1)} rays on a {nu} x {nv} grid')

    with timings.phase('Envelope rays'):
        nodes = [[None] * (nv + 1) for _ in range(nu + 1)]
        for i in range(nu + 1):
            for j in range(nv + 1):
                p = [0.0, 0.0, 0.0]
                p[axis] = mn[axis] - ENVELOPE_PAD
                p[u] = mn[u] + i * du
                p[v] = mn[v] + j * dv
                nodes[i][j] = caster.span(_make_point(p), direction, axis)

    with timings.phase('Envelope boxes'):
        cells = _grid_cells(nodes, nu, nv)
        grid = {'axis': axis, 'u': u, 'v': v, 'mn': mn, 'du': du, 'dv': dv,
                'nu': nu, 'nv': nv, 'cells': cells}
        boxes = []
        for i0, i1, j0, j1, (lo, hi) in _merge_cells(cells, nu, nv):
            center = [0.0, 0.0, 0.0]
            center[axis] = (lo + hi) / 2
            center[u] = mn[u] + (i0 + i1 + 1) * du / 2
            center[v] = mn[v] + (j0 + j1 + 1) * dv / 2
            obb = adsk.core.OrientedBoundingBox3D.create(
                _make_point(center), _unit(u), _unit(v),
                (i1 - i0 + 1) * du, (j1 - j0 + 1) * dv, hi - lo)
            boxes.append(tbm.createBox(obb))
        body, dropped = _union_all(tbm, boxes, f'Envelope axis {"XYZ"[axis]}')
        return body, dropped, grid


def _envelope_fill(tbm, root, merged, accept, detail, wall, timings):
    """Fill everything at least `wall` (cm) inside the skin along X, Y and Z.

    Rays hit the faces that accept() lets through. Returns (body, info,
    warning), or None if cancelled.
    """
    box = merged.boundingBox
    built = _envelope_build(tbm, root, list(_box_list(box.minPoint)), list(_box_list(box.maxPoint)),
                            accept, detail, wall, timings)
    if built is None:
        return None
    fill, info, warning, _grids = built
    if fill is None:
        return merged, info, warning
    return _envelope_merge(tbm, merged, fill, info, timings)


def _envelope_merge(tbm, merged, fill, info, timings):
    """Unite the envelope fill into the body: (body, info, warning)."""
    _log(f'Envelope: merging the fill ({fill.faces.count} faces) into the body')
    with timings.phase('Envelope merge'):
        backup = tbm.copy(merged)
        merged_ok = _boolean(tbm, merged, fill, adsk.fusion.BooleanTypes.UnionBooleanType) \
            and merged.isSolid
    if not merged_ok:
        return backup, info, 'Envelope fill failed (could not merge the fill into the body).'
    _log(f'Envelope: {info}, added {merged.volume - backup.volume:.6g} cm^3')
    return merged, info, None


def _wholly_inside(box, grids):
    """True if a root-space box lies entirely inside the envelope fill.

    The fill is the intersection of the three axis fills, so the box must be
    inside each: every grid cell its footprint touches must exist and span the
    box's whole depth along that axis. Cells on the footprint's edge count too,
    which keeps the test on the safe side.
    """
    lo = _box_list(box.minPoint)
    hi = _box_list(box.maxPoint)
    for g in grids:
        a, u, v = g['axis'], g['u'], g['v']
        i0 = math.floor((lo[u] - g['mn'][u]) / g['du'])
        i1 = math.floor((hi[u] - g['mn'][u]) / g['du'])
        j0 = math.floor((lo[v] - g['mn'][v]) / g['dv'])
        j1 = math.floor((hi[v] - g['mn'][v]) / g['dv'])
        if i0 < 0 or j0 < 0 or i1 >= g['nu'] or j1 >= g['nv']:
            return False
        cells = g['cells']
        for i in range(i0, i1 + 1):
            for j in range(j0, j1 + 1):
                c = cells[i][j]
                if c is None or c[0] > lo[a] or c[1] < hi[a]:
                    return False
    return True


def _envelope_build(tbm, root, mn, mx, accept, detail, wall, timings, skin=None):
    """The envelope fill for the box mn..mx, before it is merged into anything.

    skin: a set to collect the labels of bodies seen from outside (see _RayCaster).

    Returns (fill body or None, info, warning, grids), or None if cancelled.
    grids is None unless the fill came out complete (no box dropped by a failed
    union), since only then may bodies inside it be left out of the union.
    """
    cell = max(max(b - a for a, b in zip(mn, mx)) / DETAIL_CELLS[detail], ENVELOPE_MIN_CELL)

    def nodes(u, v):
        return (max(1, int(round((mx[u] - mn[u]) / cell))) + 1) * \
               (max(1, int(round((mx[v] - mn[v]) / cell))) + 1)
    total = nodes(1, 2) + nodes(0, 2) + nodes(0, 1)

    progress = _RayProgress(total)
    caster = _RayCaster(root, accept, wall, progress, skin)
    try:
        fills = [_axis_fill(tbm, caster, mn, mx, axis, cell, timings) for axis in range(3)]
    except _Cancelled:
        return None
    finally:
        progress.hide()

    info = (f'{detail}, {caster.count} rays, {cell * 10:.2g} mm grid, '
            f'{wall * 10:.3g} mm walls')
    nothing = 'Envelope found nothing to fill (is the wall thickness too large?).'
    if any(f[0] is None for f in fills):
        return None, info, nothing, None
    complete = not any(f[1] for f in fills)

    _log('Envelope: intersecting the X, Y and Z fills')
    with timings.phase('Envelope boxes'):
        fill = fills[0][0]
        for other, _dropped, _grid in fills[1:]:
            if not _boolean(tbm, fill, other, adsk.fusion.BooleanTypes.IntersectionBooleanType):
                return None, info, 'Envelope fill failed (could not intersect the axis fills).', None
    if fill.volume <= 0:
        return None, info, nothing, None
    return fill, info, None, ([f[2] for f in fills] if complete else None)


# ----------------------------------------------------------------------------
# Writing results into the design
# ----------------------------------------------------------------------------

def _base_name(design):
    """Design name without Fusion's ' v12' version suffix."""
    name = ''
    doc = _app().activeDocument
    try:
        if doc and doc.dataFile:
            name = doc.dataFile.name
    except Exception:
        pass
    if not name:
        name = design.rootComponent.name or (doc.name if doc else '')
    return _strip_version(name) or 'Design'


def _add_com_point_direct(comp, point, base_feature=None):
    cp_input = comp.constructionPoints.createInput()
    if base_feature:
        cp_input.targetBaseOrFormFeature = base_feature
    if not cp_input.setByPoint(point):
        return None
    return comp.constructionPoints.add(cp_input)


def _add_com_point_via_sketch(comp, point):
    """Parametric fallback: construction point on a hidden sketch point."""
    sketch = comp.sketches.add(comp.xYConstructionPlane)
    sketch.name = COM_POINT_NAME
    sketch_point = sketch.sketchPoints.add(sketch.modelToSketchSpace(point))
    cp_input = comp.constructionPoints.createInput()
    cp_input.setByPoint(sketch_point)
    cp = comp.constructionPoints.add(cp_input)
    sketch.isLightBulbOn = False
    return cp


def _is_parametric(design):
    return design.designType == adsk.fusion.DesignTypes.ParametricDesignType


def _new_direct_document():
    """A new, unsaved direct-modelling design, made active. Returns (document, design).

    Petrify's results go into their own design: adding them to a big parametric assembly
    makes Fusion recompute it (minutes, or a hang), and a separate file is what the
    result is for anyway (a customer STEP, a stand-in part).
    """
    app = _app()
    doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    new = adsk.fusion.Design.cast(doc.products.itemByProductType('DesignProductType'))
    new.designType = adsk.fusion.DesignTypes.DirectDesignType
    return doc, new


def _close_quietly(doc, home=None):
    try:
        doc.close(False)
    except Exception:
        pass
    try:
        if home and home.isValid:
            home.activate()
    except Exception:
        pass


def _create_output(design, body, base_name, com_point):
    """New internal component holding the petrified body and CoM point."""
    root = design.rootComponent
    occ = root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
    comp = occ.component
    comp.name = f'{base_name} petrified'
    comp.attributes.add(ATTR_GROUP, ATTR_OUTPUT, PETRIFY_VERSION)

    com = None
    parametric = _is_parametric(design)
    if parametric:
        base_feature = comp.features.baseFeatures.add()
        base_feature.startEdit()
        try:
            if not comp.bRepBodies.add(body, base_feature):
                raise PetrifyError('Fusion refused to add the petrified body to the design.')
            if com_point:
                try:
                    com = _add_com_point_direct(comp, com_point, base_feature)
                except Exception:
                    com = None
        finally:
            base_feature.finishEdit()
        base_feature.name = comp.name
    else:
        if not comp.bRepBodies.add(body):
            raise PetrifyError('Fusion refused to add the petrified body to the design.')

    if com_point and com is None:
        if parametric:
            com = _add_com_point_via_sketch(comp, com_point)
        else:
            com = _add_com_point_direct(comp, com_point)
    if com:
        com.name = COM_POINT_NAME

    for i, b in enumerate(comp.bRepBodies):
        b.name = comp.name if i == 0 else f'{comp.name} {i + 1}'

    return occ, comp, com is not None


def _source_appearance(face):
    """The appearance a source face (a proxy in root context) is shown with.

    A face's own appearance wins; otherwise an occurrence override up the
    assembly path (nearest first) beats the body's or material's appearance.
    """
    shown = face.appearance
    try:
        source = face.appearanceSourceType
    except Exception:
        source = None
    if source in (adsk.core.AppearanceSourceTypes.FaceAppearanceSource,
                  adsk.core.AppearanceSourceTypes.OverrideAppearanceSource,
                  adsk.core.AppearanceSourceTypes.OccurrenceAppearanceSource):
        return shown
    occ = face.assemblyContext
    while occ:
        try:
            if occ.appearance:
                return occ.appearance
        except Exception:
            pass
        occ = occ.assemblyContext
    return shown


def _design_appearance(design, appearance, cache):
    """appearance as an appearance of this design (copied in if needed), or None.

    Looked up by name: imported (STEP) colors all share the id "PrismOpaque".
    """
    key = appearance.name
    if key not in cache:
        found = None
        for lookup in (lambda: design.appearances.itemByName(appearance.name),
                       lambda: design.appearances.addByCopy(appearance, appearance.name)):
            try:
                found = lookup()
            except Exception:
                found = None
            if found:
                break
        cache[key] = found
    return cache[key]


class _ColorSources:
    """Which source body is behind a point, without searching the whole design.

    Only the bodies that were united can be behind a petrified face (the rest is
    inside the fill). For each, its root-space box and, if all its faces show the
    same appearance, that appearance. A point is matched by box first (plain
    arithmetic), then pointContainment on the few bodies left. A body whose faces
    differ falls back to Fusion's full findBRepUsingPoint search.
    """

    def __init__(self, bodies):
        self.entries = []
        for body in bodies:
            box = body.boundingBox
            lo = [c - COLOR_TOLERANCE for c in _box_list(box.minPoint)]
            hi = [c + COLOR_TOLERANCE for c in _box_list(box.maxPoint)]
            self.entries.append((lo, hi, body, self._uniform(body)))

    @staticmethod
    def _uniform(body):
        """The appearance all of body's faces show, or None if they differ (or it can't tell)."""
        try:
            shown = None
            for face in body.faces:
                a = _source_appearance(face)
                if a is None:
                    return None
                if shown is None:
                    shown = a
                elif a.name != shown.name:
                    return None
            return shown
        except Exception:
            return None

    def find(self, point):
        """('appearance', a) | ('search', None) | ('none', None) for a root-space point."""
        p = _box_list(point)
        on = adsk.fusion.PointContainment.PointOnPointContainment
        for lo, hi, body, uniform in self.entries:
            if not all(l <= c <= h for l, c, h in zip(lo, p, hi)):
                continue
            try:
                if body.pointContainment(point) != on:
                    continue
            except Exception:
                continue
            return ('appearance', uniform) if uniform else ('search', None)
        return ('none', None)


def _match_colors(design, occ, progress, sources=None, search_root=None):
    """For each petrified body, the appearance of the source face behind each face.

    The source face is the visible non-Petrify face found at a point on the
    petrified face. sources: the bodies that were united, to look in first (see
    _ColorSources); None searches the whole design for every face. Returns a list
    with one (main, [(face index, appearance)], face count) per body, main being the
    appearance covering the most area, or None if cancelled.
    design: where appearances are copied to (the result's design); search_root: the
    component to search for source faces (the source design's root), default design's.
    """
    root = search_root or design.rootComponent
    face_type = adsk.fusion.BRepEntityTypes.BRepFaceEntityType
    cache = {}
    plan = []
    lookup = _ColorSources(sources) if sources is not None else None
    if lookup:
        _log(f'Colors: {len(lookup.entries)} source bodies, '
             f'{sum(1 for e in lookup.entries if e[3] is None)} with mixed face colors')
    stats = {'appearance': 0, 'search': 0, 'none': 0}
    for body in occ.bRepBodies:
        faces = list(body.faces)
        progress.show(CMD_NAME, 'Matching colors: face %v of %m', 0, len(faces))
        chosen = []          # (face index, appearance)
        area = {}            # appearance name -> (area, appearance)
        for i, face in enumerate(faces):
            if i % PROGRESS_EVERY == 0:
                progress.progressValue = i
                adsk.doEvents()
                if progress.wasCancelled:
                    return None
            shown = None
            kind = 'search'
            if lookup:
                kind, shown = lookup.find(face.pointOnFace)
                stats[kind] += 1
            if kind == 'none':
                continue
            if kind == 'search':
                try:
                    found = root.findBRepUsingPoint(face.pointOnFace, face_type,
                                                    COLOR_TOLERANCE, True)
                except Exception:
                    continue
                for candidate in found:
                    ctx = candidate.assemblyContext
                    if ctx and _is_output_occurrence(ctx):
                        continue
                    shown = _source_appearance(candidate)
                    break
            appearance = _design_appearance(design, shown, cache) if shown else None
            if appearance:
                chosen.append((i, appearance))
                a, _ = area.get(appearance.name, (0.0, appearance))
                area[appearance.name] = (a + face.area, appearance)
        main = max(area.values(), key=lambda v: v[0])[1] if area else None
        plan.append((main, chosen, len(faces)))
    if lookup:
        _log(f'Colors: {stats["appearance"]} faces by body color, {stats["search"]} searched, '
             f'{stats["none"]} with no source (fill)')
    return plan


def _apply_colors(design, comp, plan, progress):
    """Apply a _match_colors plan to comp's bodies.

    The body gets its main appearance and only faces that differ get a face
    appearance; faces with no source (cavity and envelope fill) show the
    body's. In a parametric design this is done while editing the output's
    base feature, which is many times faster than editing faces outside it.
    Returns (faces matched, faces total, appearances used), or None if cancelled.
    """
    base_feature = None
    if _is_parametric(design) and comp.features.baseFeatures.count:
        base_feature = comp.features.baseFeatures.item(0)
        base_feature.startEdit()
        bodies = base_feature.bodies
        if bodies.count != len(plan):
            base_feature.finishEdit()
            base_feature = None
    if base_feature is None:
        bodies = comp.bRepBodies

    matched = total = 0
    used = set()
    try:
        for k, (main, chosen, count) in enumerate(plan):
            total += count
            matched += len(chosen)
            if main is None or k >= bodies.count:
                continue
            body = bodies.item(k)
            if base_feature is None:
                body.appearance = main
            used.add(main.name)
            odd = [(i, a) for i, a in chosen if a.name != main.name]
            progress.show(CMD_NAME, 'Applying colors: face %v of %m', 0, max(len(odd), 1))
            faces = body.faces
            for n, (i, appearance) in enumerate(odd):
                if n % PROGRESS_EVERY == 0:
                    progress.progressValue = n
                    adsk.doEvents()
                    if progress.wasCancelled:
                        return None
                try:
                    faces.item(i).appearance = appearance
                    used.add(appearance.name)
                except Exception:
                    pass
    finally:
        if base_feature:
            base_feature.finishEdit()
    if base_feature:
        # A body appearance set while editing the base feature doesn't survive
        # finishEdit; face appearances do. Set the body's afterwards.
        for k, (main, _chosen, _count) in enumerate(plan):
            if main is not None and k < comp.bRepBodies.count:
                comp.bRepBodies.item(k).appearance = main
    return matched, total, len(used)


def _replace_body(design, body, new_root_space):
    """Give body the geometry of new_root_space (a root-space temporary body).

    A Petrify output in a parametric design has its base feature updated in
    place. Any other parametric body is replaced by a new base feature plus a
    Remove feature for the old body. In a direct design the body is swapped.
    Returns the resulting (native) body.
    """
    tbm = adsk.fusion.TemporaryBRepManager.get()
    native = body.nativeObject or body
    comp = native.parentComponent
    name = native.name

    new = tbm.copy(new_root_space)
    if body.assemblyContext:
        to_component = _path_transform(body.assemblyContext)
        to_component.invert()
        tbm.transform(new, to_component)

    if not _is_parametric(design):
        added = comp.bRepBodies.add(new)
        if not added:
            raise PetrifyError('Fusion refused to add the filled body to the design.')
        native.deleteMe()
        added.name = name
        return added

    base_features = comp.features.baseFeatures
    if _is_output_component(comp) and base_features.count == 1:
        base_feature = base_features.item(0)
        base_feature.startEdit()
        try:
            sources = base_feature.bodies  # source bodies while editing
            updated = sources.count == 1 and base_feature.updateBody(sources.item(0), new)
        except Exception:
            updated = False
        finally:
            base_feature.finishEdit()
        if updated:
            return comp.bRepBodies.itemByName(name) or comp.bRepBodies.item(0)
        _log('Base feature update failed; replacing the body instead')

    base_feature = base_features.add()
    base_feature.startEdit()
    try:
        added = comp.bRepBodies.add(new, base_feature)
    finally:
        base_feature.finishEdit()
    if not added:
        raise PetrifyError('Fusion refused to add the filled body to the design.')
    base_feature.name = f'{name} filled'
    comp.features.removeFeatures.add(native)
    result = base_feature.bodies.item(0)
    result.name = name
    return result


def _find_density_property(material):
    props = material.materialProperties
    for i in range(props.count):
        prop = props.item(i)
        if prop.id == DENSITY_PROPERTY_ID or prop.name.lower() == 'density':
            return adsk.core.FloatProperty.cast(prop)
    return None


def _default_material():
    app = _app()
    mat = None
    try:
        mat = app.preferences.materialPreferences.defaultMaterial
    except Exception:
        mat = None
    if mat:
        return mat
    lib = app.materialLibraries.itemByName('Fusion Material Library')
    return lib.materials.itemByName('Steel') if lib else None


def _material_copy(design, name, source):
    """The design material called name, creating it as a copy of source."""
    material = design.materials.itemByName(name)
    if material:
        return material
    source = source or _default_material()
    if not source:
        raise PetrifyError('Could not find a material to copy.')
    material = design.materials.addByCopy(source, name)
    if not material:
        raise PetrifyError(f'Could not create material "{name}".')
    return material


def _tune_density(material, assign, measure, target_mass):
    """Scale the material's density until measure() returns target_mass.

    Density is scaled by target/actual mass, so the property's internal units
    never matter. assign(material) applies the material; returns the mass.
    """
    density = _find_density_property(material)
    if not density:
        raise PetrifyError(f'Material "{material.name}" has no density property.')

    mass = 0.0
    for _attempt in range(5):
        assign(material)
        mass = measure()
        if mass <= 0:
            raise PetrifyError('The body has no mass; it may not be a valid solid.')
        if abs(mass - target_mass) / target_mass < MASS_TOLERANCE:
            break
        density.value = density.value * target_mass / mass
    return mass


def _own_material(design, bodies, current):
    """A material these bodies can have to themselves, so its density can change.

    Changing the density of a shared material (e.g. library Steel) would change
    every other body using it. So the bodies get a copy of their current
    material named "<owner> material", where owner is their component (or the
    design, for root bodies, or the first body's name if they're spread over
    several components). A material that already follows that pattern, or that
    Petrify made for its output, is reused.
    """
    natives = [b.nativeObject or b for b in bodies]
    comps = {n.parentComponent.entityToken: n.parentComponent for n in natives}
    if len(comps) == 1:
        comp = next(iter(comps.values()))
        if comp == design.rootComponent:
            owner = _base_name(design)
        else:
            owner = _strip_version(comp.name)
            if _is_output_component(comp) and current and current.name.endswith(' material'):
                return current
    else:
        owner = natives[0].name
    return _material_copy(design, f'{owner} material', current)


def _set_mass(material, bodies, target_mass):
    """Assign material to the bodies and tune its density to target_mass total."""
    natives = [b.nativeObject or b for b in bodies]

    def assign(m):
        for b in natives:
            b.material = m

    def measure():
        return sum(b.getPhysicalProperties(ACCURACY).mass for b in natives)

    return _tune_density(material, assign, measure, target_mass)


def _density_g_cm3(mass, bodies):
    volume = sum(b.volume for b in bodies)  # cm^3
    return mass * 1000.0 / volume if volume > 0 else 0.0


# ----------------------------------------------------------------------------
# The two modes
# ----------------------------------------------------------------------------

def _run_petrify(design, add_com, envelope, detail, wall, manual_mass, keep_colors=True,
                 skin_only=False, new_design=True):
    """Assembly mode. Returns a summary message, or None if cancelled.

    add_com: create the "Center of mass" point.
    keep_colors: give the petrified faces the appearances of their source faces.
    envelope: also fill everything enclosed along X, Y and Z (leak tolerant).
    detail: envelope detail level, a key of DETAIL_CELLS.
    wall: envelope wall thickness in cm.
    manual_mass: target mass in kg, or None to inherit the model's mass.
    new_design: put the result in a new, unsaved design (else a new component here).
    skin_only: (envelope only) unite just the bodies the rays hit from outside; the fill
        stands in for the rest. Much faster; small outside parts between rays may be lost.
    """
    ui = _app().userInterface
    timings = _Timings()
    _log(f'Assembly mode | fill: {"envelope" if envelope else "sealed only"} | '
         f'detail: {detail} | wall: {wall * 10:.3g} mm | skin only: {skin_only} | '
         f'center of mass: {add_com} | '
         f'mass: {"manual %.6g kg" % manual_mass if manual_mass is not None else "inherit"}')
    with timings.phase('Mass'):
        bodies, hidden, non_solid = _collect_bodies(design)
        if not bodies:
            raise PetrifyError('No visible solid bodies found in this design.')
        _log(f'{len(bodies)} visible solid bodies ({hidden} hidden, {non_solid} non-solid ignored)')
        model_mass, com_point, odd = _mass_properties(bodies)
        _log(f'Model mass {model_mass:.6g} kg')

    if not add_com:
        com_point = None
    if manual_mass is not None:
        target_mass = manual_mass
    else:
        target_mass = model_mass
        if target_mass <= 0:
            raise PetrifyError('The visible bodies have zero total mass.')

    for name, dens, count, kg in odd:
        _log(f'Impossible density: "{name}" {dens:.6g} g/cm^3 on {count} bodies ({kg:.6g} kg)')
    if odd and manual_mass is None:
        # Information only, never a stop: a model with placeholder densities is usually one
        # whose mass nobody cares about.
        shown = '\n'.join(f'  • "{name}": {dens:,.0f} g/cm³ ({count} bodies)'
                          for name, dens, count, _kg in odd[:5])
        more = f'\n  …and {len(odd) - 5} more materials' if len(odd) > 5 else ''
        ui.messageBox(
            f'The model\'s mass looks unrealistic: {model_mass:,.6g} kg.\n\n'
            f'Some bodies use materials denser than any real material:\n{shown}{more}\n\n'
            f'The petrified body will get this mass. If you need a real one, use '
            f'{SETMASS_CMD_NAME} on the petrified body afterwards.',
            CMD_NAME, adsk.core.MessageBoxButtonTypes.OKButtonType,
            adsk.core.MessageBoxIconTypes.InformationIconType)

    design_key = _base_name(design)
    recovered = _recover_from_freeze()
    skip = set(_load_problems().get(design_key, []))
    if skip:
        _log(f'{len(skip)} problem bodies will be skipped for "{design_key}"')

    tbm = adsk.fusion.TemporaryBRepManager.get()

    # Envelope first: its rays hit the assembly itself, so it needs no united body. A body
    # that lies wholly inside the fill would vanish into it anyway, so it isn't united at all.
    fill = None
    inside = []
    envelope_info = envelope_warning = None
    to_unite = bodies
    caster_rays = 0
    if envelope:
        mn, mx = _extent(bodies)
        caster_rays = _ray_counts(mn, mx)[detail]
        seen = set() if skin_only else None
        built = _envelope_build(tbm, design.rootComponent, mn, mx, _accept_non_output(design),
                                detail, wall, timings, seen)
        if built is None:
            return None
        fill, envelope_info, envelope_warning, grids = built
        if fill is not None and grids:
            to_unite = []
            for i, b in enumerate(bodies):
                _keep_alive(i)
                if skin_only:
                    keep = _body_label(b) in seen
                else:
                    keep = not _wholly_inside(b.boundingBox, grids)
                (to_unite if keep else inside).append(b)
            if skin_only:
                _log(f'Skin only: {len(to_unite)} of {len(bodies)} bodies were hit from outside '
                     f'and are united; {len(inside)} are left to the fill')
            else:
                _log(f'Envelope: {len(inside)} of {len(bodies)} bodies lie wholly inside the fill '
                     f'and are not united; {len(to_unite)} to unite')
        elif fill is not None:
            _log('Envelope: fill came out incomplete, so every body is united')

    progress = ui.createProgressDialog()
    progress.isCancelButtonShown = True
    progress.show(CMD_NAME, 'Copying body %v of %m', 0, max(1, len(to_unite)))
    try:
        with timings.phase('Union'):
            merged, failed, skipped = _union_bodies(tbm, to_unite, progress, design_key, skip)
    finally:
        progress.hide()
    if progress.wasCancelled:
        return None
    if merged is None or not merged.isSolid:
        raise PetrifyError('Could not unite the bodies into a solid.')

    with timings.phase('Sealed cavities'):
        merged, cavities, cavity_warning = _fill_cavities(tbm, merged)

    if fill is not None:
        merged, envelope_info, envelope_warning = _envelope_merge(
            tbm, merged, fill, envelope_info, timings)
        if envelope_warning and inside:
            # Without the fill, the bodies left out as internal are needed after all.
            _log(f'Envelope merge failed: uniting the {len(inside)} internal bodies after all')
            progress = ui.createProgressDialog()
            progress.isCancelButtonShown = True
            progress.show(CMD_NAME, 'Copying body %v of %m', 0, len(inside))
            try:
                with timings.phase('Union'):
                    extra, more_failed, more_skipped = _union_bodies(
                        tbm, inside, progress, design_key, skip)
            finally:
                progress.hide()
            if progress.wasCancelled:
                return None
            failed += more_failed
            skipped += more_skipped
            if extra is not None:
                joined = _unite(tbm, _Piece(merged, ['skin']), _Piece(extra, ['internal bodies']))
                if joined:
                    merged = joined.body
                else:
                    failed.append(f'{len(inside)} internal bodies (could not join them to the skin)')
            to_unite = to_unite + inside
            inside = []

    base_name = _base_name(design)
    home = _app().activeDocument
    doc = None
    if new_design:
        _log(f'Creating a new design for "{base_name} petrified" ({merged.faces.count} faces)')
        with timings.phase('Create design'):
            doc, target = _new_direct_document()
            comp = target.rootComponent
            body = comp.bRepBodies.add(merged)
            if not body:
                _close_quietly(doc, home)
                raise PetrifyError('Fusion refused to add the petrified body to the new design.')
            body.name = f'{base_name} petrified'
            com = None
            if com_point:
                try:
                    com = _add_com_point_direct(comp, com_point)
                    if com:
                        com.name = COM_POINT_NAME
                except Exception:
                    com = None
            has_com = com is not None
        holder = comp            # its bodies are in root (world) space
    else:
        _log(f'Creating component "{base_name} petrified" ({merged.faces.count} faces)')
        with timings.phase('Create component'):
            occ, comp, has_com = _create_output(design, merged, base_name, com_point)
        target = design
        holder = occ             # proxies, so faces are in root space

    def assign(material):
        comp.material = material
        for b in comp.bRepBodies:
            b.material = material

    _log('Setting material and mass')
    with timings.phase('Material'):
        material = _material_copy(target, f'{base_name} material', None)
        mass = _tune_density(material, assign,
                             lambda: comp.getPhysicalProperties(ACCURACY).mass, target_mass)

    colors = None
    if keep_colors:
        _log('Transferring colors')
        progress = ui.createProgressDialog()
        progress.isCancelButtonShown = True
        try:
            with timings.phase('Colors'):
                # Only united bodies can be behind a petrified face: look there first.
                plan = _match_colors(target, holder, progress, to_unite, design.rootComponent)
                if plan is not None:
                    colors = _apply_colors(target, comp, plan, progress)
        finally:
            progress.hide()
        if colors is None:
            if doc:
                _close_quietly(doc, home)
            return None
        _log(f'Colors: {colors[0]} of {colors[1]} faces matched, {colors[2]} appearances')

    density = _density_g_cm3(mass, comp.bRepBodies)
    if new_design:
        first = (f'Made a new design with the petrified body of "{base_name}". It is open and not '
                 f'saved yet: save it, or export it (File > Export, STEP). Your design is unchanged.')
    else:
        first = f'Created component "{comp.name}".'

    lines = [
        first,
        '',
        f'Bodies united: {len(bodies) - len(inside) - len(failed) - len(skipped)} of {len(bodies)}'
        + ((f' ({len(inside)} more not seen from outside, covered by the fill)' if skin_only
            else f' ({len(inside)} more lie wholly inside the envelope fill)') if inside else ''),
        f'Sealed cavities filled: {cavities}',
    ]
    if envelope_info:
        lines.append(f'Envelope fill: {envelope_info}')
    lines += [
        f'Original mass: {model_mass:.6g} kg',
        f'Petrified mass: {mass:.6g} kg'
        + (' (set manually)' if manual_mass is not None else ''),
        f'Material "{material.name}": {density:.6g} g/cm³',
    ]
    if colors:
        lines.append(f'Colors kept: {colors[0]} of {colors[1]} faces '
                     f'({colors[2]} appearances)')
    if com_point:
        lines.append(f'Center of mass (mm): {com_point.x * 10:.3f}, '
                     f'{com_point.y * 10:.3f}, {com_point.z * 10:.3f}')
    notes = []
    if hidden:
        notes.append(f'{hidden} hidden bodies were ignored (geometry and mass).')
    if non_solid:
        notes.append(f'{non_solid} surface/open bodies were ignored.')
    if failed:
        shown = '\n  '.join(failed[:10])
        more = f'\n  ...and {len(failed) - 10} more' if len(failed) > 10 else ''
        notes.append(f'{len(failed)} bodies could not be united and are missing '
                     f'from the shape (their mass is still counted):\n  {shown}{more}')
    if recovered:
        notes.append(f'The previous Petrify run froze Fusion while uniting '
                     f'"{recovered[1]}" ({recovered[0]}). That body is now on the skip list.')
    if skipped:
        notes.append(f'{len(skipped)} bodies were skipped because uniting them froze Fusion '
                     f'in an earlier run; they are missing from the shape but their mass '
                     f'is still counted:\n  ' + '\n  '.join(skipped) +
                     f'\n  To retry them, remove them from "{PROBLEM_FILE}".')
    if cavity_warning:
        notes.append(cavity_warning)
    if envelope_warning:
        notes.append(envelope_warning)
    if not envelope and cavities == 0 and not cavity_warning:
        notes.append('No sealed cavity was found: the inside connects to the outside '
                     'somewhere, possibly through a tiny clearance. Use Fill: '
                     f'"{FILL_ENVELOPE}" to fill it anyway.')
    if com_point and not has_com:
        notes.append('The "Center of mass" point could not be created.')
    _record_history({
        'date': time.strftime('%Y-%m-%d %H:%M'), 'design': design_key,
        'mode': _mode(envelope, skin_only), 'detail': detail if envelope else None,
        'bodies': len(bodies), 'faces': _face_count(bodies),
        'unite_bodies': len(to_unite), 'unite_faces': _face_count(to_unite),
        'union_s': round(timings.seconds('Union'), 1),
        'rays': caster_rays, 'ray_s': round(timings.seconds('Envelope rays'), 1),
        'total_s': round(timings.total(), 1)})
    return _finish_summary(lines, notes, timings)


# ----------------------------------------------------------------------------
# Gutted mode
#
# No union at all: the parts that can be seen from outside are copied as they
# are (own colors; one material tuned to the mass, as in the other modes) into a new design; everything inside is left
# out. Which parts can be seen is worked out from their meshes, drawn into a
# depth buffer from 26 directions (gutted_render.py), by Fusion's own Python in
# parallel worker processes, or inside Fusion if that interpreter isn't found.
# A part is kept if it is the nearest thing in at least one pixel, so internals
# showing through a vent or an opening are kept too.
# ----------------------------------------------------------------------------

GUTTED_PIXELS = {DETAIL_COARSE: 400, DETAIL_NORMAL: 800, DETAIL_FINE: 1600}   # along the box diagonal
GUTTED_MIN_PIXEL = 0.002        # 20 µm
GUTTED_FACE_COLORS_MAX = 2000  # face colors are copied only for parts with fewer faces (slow on proxies)
GUTTED_SECONDS_PER_BODY = 0.02  # rough guide for the estimate (meshing + visibility)


def _gutted_module():
    import importlib.util
    key = 'petrify_gutted_render'
    mod = sys.modules.get(key)
    if mod is None:
        spec = importlib.util.spec_from_file_location(key, os.path.join(_HERE, 'gutted_render.py'))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules[key] = mod
    return mod


def _python_exe():
    """Fusion's own Python interpreter, or None."""
    here = os.path.dirname(sys.executable or '')
    if sys.platform == 'win32':
        candidates = [os.path.join(here, 'Python', 'python.exe'), os.path.join(here, 'python.exe')]
    else:
        import glob
        candidates = [os.path.join(here, 'python3')] + sorted(glob.glob(os.path.join(
            here, '..', 'Frameworks', 'Python.framework', 'Versions', '*', 'bin', 'python3')))
    for path in candidates:
        if os.path.isfile(path) and 'fusion' not in os.path.basename(path).lower():
            return os.path.normpath(path)
    return None


def _render_external(python, mesh_path, out, pix, progress):
    """Run gutted_render.py in Fusion's Python. The seen set, None if cancelled, False if it failed."""
    import subprocess
    flags = 0x08000000 if sys.platform == 'win32' else 0       # CREATE_NO_WINDOW
    workers = max(1, min(13, (os.cpu_count() or 2) - 1))
    err_path = out + '.err'
    with open(err_path, 'w') as err:
        proc = subprocess.Popen([python, '-I', os.path.join(_HERE, 'gutted_render.py'),
                                 mesh_path, out, repr(pix), str(workers)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                                creationflags=flags)
        _log(f'Gutted: rendering in {workers} worker processes ({python})')
        while proc.poll() is None:
            time.sleep(0.1)
            adsk.doEvents()
            try:
                with open(out + '.progress') as f:
                    progress.progressValue = int(f.read() or 0)
            except Exception:
                pass
            if progress.wasCancelled:
                if sys.platform == 'win32':
                    subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
                else:
                    proc.kill()
                return None
    if proc.returncode != 0 or not os.path.isfile(out):
        try:
            with open(err_path) as f:
                _log('Gutted: external render failed:\n' + f.read()[-2000:])
        except Exception:
            pass
        return False
    with open(out) as f:
        return set(json.load(f)['seen'])


def _gutted_visible(bodies, detail, timings, triangles=None):
    """Indices of the bodies seen from outside, or None if cancelled.

    triangles: a list to fill with each body's mesh triangle count (for the heavy-part check).
    """
    import tempfile
    gr = _gutted_module()
    ui = _app().userInterface
    progress = ui.createProgressDialog()
    progress.isCancelButtonShown = True
    folder = tempfile.mkdtemp(prefix='petrify_gutted_')
    mesh_path = os.path.join(folder, 'meshes.bin')
    out = os.path.join(folder, 'seen.json')
    low = adsk.fusion.TriangleMeshQualityOptions.LowQualityTriangleMesh
    try:
        progress.show(CMD_NAME, 'Meshing body %v of %m', 0, max(1, len(bodies)))
        with timings.phase('Meshing'):
            writer = gr.MeshWriter(mesh_path, len(bodies))
            try:
                for i, b in enumerate(bodies):
                    if i % PROGRESS_EVERY == 0:
                        progress.progressValue = i
                        adsk.doEvents()
                        if progress.wasCancelled:
                            return None
                    try:
                        calc = b.meshManager.createMeshCalculator()
                        calc.setQuality(low)
                        mesh = calc.calculate()
                        writer.add(mesh.nodeCoordinatesAsDouble, mesh.nodeIndices)
                        if triangles is not None:
                            triangles.append(mesh.triangleCount)
                    except Exception:
                        writer.add()
                        if triangles is not None:
                            triangles.append(0)
                        _log(f'Gutted: could not mesh "{_body_label(b)}"; it is treated as hidden')
            finally:
                writer.close()
        _log(f'Gutted: meshes written ({os.path.getsize(mesh_path) / 1e6:.0f} MB)')

        mn, mx = _extent(bodies)
        diagonal = math.sqrt(sum((b - a) ** 2 for a, b in zip(mn, mx)))
        pix = max(diagonal / GUTTED_PIXELS.get(detail, 800), GUTTED_MIN_PIXEL)
        _log(f'Gutted: {len(gr.DIRECTIONS)} directions, pixel {pix * 10:.3g} mm')
        progress.show(CMD_NAME, 'Looking from direction %v of %m', 0, len(gr.DIRECTIONS))
        with timings.phase('Visibility'):
            python = _python_exe()
            seen = _render_external(python, mesh_path, out, pix, progress) if python else False
            if seen is None:
                return None
            if seen is False:
                _log('Gutted: rendering inside Fusion instead (slower)')

                def tick():
                    adsk.doEvents()
                    if progress.wasCancelled:
                        raise _Cancelled()

                def done(n):
                    progress.progressValue = n

                try:
                    seen = gr.render_inprocess(gr.load(mesh_path), pix, tick, done)
                except _Cancelled:
                    return None
        return seen
    finally:
        progress.hide()
        shutil.rmtree(folder, ignore_errors=True)


def _shown_body_appearance(body):
    """The appearance a (proxy) body is shown with, occurrence overrides included."""
    src = adsk.core.AppearanceSourceTypes
    try:
        if body.appearanceSourceType in (src.BodyAppearanceSource, src.OverrideAppearanceSource,
                                         src.OccurrenceAppearanceSource):
            return body.appearance
    except Exception:
        pass
    occ = body.assemblyContext
    while occ:
        try:
            if occ.appearance:
                return occ.appearance
        except Exception:
            pass
        occ = occ.assemblyContext
    return body.appearance


def _design_material(design, material, cache):
    """material as a material of this design (copied in if needed), or None."""
    if material is None:
        return None
    key = material.name
    if key not in cache:
        found = None
        for lookup in (lambda: design.materials.itemByName(material.name),
                       lambda: design.materials.addByCopy(material, material.name)):
            try:
                found = lookup()
            except Exception:
                found = None
            if found:
                break
        cache[key] = found
    return cache[key]


# Heavy parts: geometry that bloats a STEP file far beyond what the part is worth, typically
# modelled threads, knurls and dense vendor models. Measured as spline points (NURBS edge and
# face control points) per cm² of the part's bounding box surface. Only parts whose mesh is
# dense are measured (cheap screen), and each distinct part only once.
HEAVY_KEEP = 'Keep as they are'
HEAVY_BLOCK = 'Replace with blocks'
HEAVY_DROP = 'Leave out'
HEAVY_CHOICES = (HEAVY_KEEP, HEAVY_BLOCK, HEAVY_DROP)
HEAVY_SCREEN_TRIANGLES = 100      # mesh triangles per cm² of box surface worth measuring
HEAVY_POINTS_PER_CM2 = 300        # spline points per cm² of box surface that count as heavy
HEAVY_MIN_POINTS = 3000           # never heavy below this many spline points
HEAVY_SAMPLE = 1000               # faces / edges read per part at most (evenly spread, scaled up)


def _box_area(body):
    box = body.boundingBox
    d = [h - l for l, h in zip(_box_list(box.minPoint), _box_list(box.maxPoint))]
    return 2 * (d[0] * d[1] + d[1] * d[2] + d[0] * d[2]) or 1e-9


def _spline_points(body, enough=None):
    """NURBS control points of a body's faces and edges: what makes its STEP big.

    Stops counting once enough is reached (the answer is then "at least enough"). Big parts are
    sampled: at most HEAVY_SAMPLE faces and edges, evenly spread, scaled up (reading an edge's
    geometry can take milliseconds, and a PCB has tens of thousands).
    """
    native = body.nativeObject or body
    nurbs_curve = adsk.core.Curve3DTypes.NurbsCurve3DCurveType
    nurbs_surface = adsk.core.SurfaceTypes.NurbsSurfaceType
    points = 0.0
    faces = native.faces
    step = max(1, -(-faces.count // HEAVY_SAMPLE))
    for i in range(0, faces.count, step):
        g = faces.item(i).geometry
        if g is not None and g.surfaceType == nurbs_surface:
            points += g.controlPointCountU * g.controlPointCountV * step
            if enough and points >= enough:
                return int(points)
    edges = native.edges
    step = max(1, -(-edges.count // HEAVY_SAMPLE))
    for n, i in enumerate(range(0, edges.count, step)):
        g = edges.item(i).geometry
        if g is not None and g.curveType == nurbs_curve:
            points += g.controlPointCount * step
            if enough and points >= enough:
                return int(points)
        if n % 200 == 0:
            adsk.doEvents()
    return int(points)


def _part_key(body):
    native = body.nativeObject or body
    try:
        return (native.parentComponent.name, native.name)
    except Exception:
        return (_body_label(body), '')


def _find_heavy(sources, triangles, progress):
    """{index in sources: (spline points, label)} for the heavy ones, or None if cancelled."""
    candidates = [i for i, b in enumerate(sources)
                  if triangles[i] / _box_area(b) >= HEAVY_SCREEN_TRIANGLES]
    progress.show(CMD_NAME, 'Checking dense part %v of %m for heavy geometry', 0, max(1, len(candidates)))
    measured = {}
    heavy = {}
    for n, i in enumerate(candidates):
        progress.progressValue = n
        adsk.doEvents()
        if progress.wasCancelled:
            return None
        body = sources[i]
        key = _part_key(body)
        if key not in measured:
            try:
                measured[key] = _spline_points(
                    body, max(HEAVY_MIN_POINTS, HEAVY_POINTS_PER_CM2 * _box_area(body)))
            except Exception:
                measured[key] = 0
        points = measured[key]
        if points >= HEAVY_MIN_POINTS and points / _box_area(body) >= HEAVY_POINTS_PER_CM2:
            occ = body.assemblyContext
            label = occ.fullPathName.split('+')[-1].rsplit(':', 1)[0] if occ else body.name
            heavy[i] = (points, label)
    _log(f'Heavy parts: {len(candidates)} dense candidates, {len(measured)} distinct measured, '
         f'{len(heavy)} heavy')
    return heavy


def _block_for(tbm, body):
    """A plain box filling the part's tightest box, in root space."""
    try:
        box = body.orientedMinimumBoundingBox
        if box:
            return tbm.createBox(box)
    except Exception:
        pass
    b = body.boundingBox
    lo, hi = b.minPoint, b.maxPoint
    centre = adsk.core.Point3D.create((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, (lo.z + hi.z) / 2)
    return tbm.createBox(adsk.core.OrientedBoundingBox3D.create(
        centre, adsk.core.Vector3D.create(1, 0, 0), adsk.core.Vector3D.create(0, 1, 0),
        hi.x - lo.x, hi.y - lo.y, hi.z - lo.z))


def _create_gutted_document(sources, base_name, keep_colors, com_point, progress, blocks=()):
    """A new, unsaved design holding root-space copies of sources (direct modelling).

    A new document, not a component in the source design: adding a hundred bodies to a big
    parametric design makes Fusion recompute it again and again (it hung on a 5,800-body
    assembly), while a fresh direct-modelling design takes them in seconds. The source design
    is left untouched. blocks: indices of sources to replace with plain boxes (heavy parts).
    Returns (document, design, has_com, bodies copied), or None if cancelled (the new
    document is then closed).
    """
    app = _app()
    home = app.activeDocument
    tbm = adsk.fusion.TemporaryBRepManager.get()
    doc, new = _new_direct_document()
    root = new.rootComponent
    looks = {}
    src_types = adsk.core.AppearanceSourceTypes

    def dress(body, src, plain):
        if not keep_colors:
            return
        try:
            shown = _shown_body_appearance(src)
            main = _design_appearance(new, shown, looks) if shown else None
            if main:
                body.appearance = main
            if plain or src.faces.count != body.faces.count or src.faces.count > GUTTED_FACE_COLORS_MAX:
                return
            for i, face in enumerate(src.faces):
                if face.appearanceSourceType in (src_types.FaceAppearanceSource,
                                                 src_types.OverrideAppearanceSource):
                    fa = _design_appearance(new, face.appearance, looks)
                    if fa:
                        body.faces.item(i).appearance = fa
        except Exception:
            pass

    def give_up():
        _close_quietly(doc, home)
        return None

    progress.show(CMD_NAME, 'Copying part %v of %m into a new design', 0, max(1, len(sources)))
    copied = 0
    for i, src in enumerate(sources):
        progress.progressValue = i
        adsk.doEvents()
        if progress.wasCancelled:
            return give_up()
        started = time.perf_counter()
        plain = i in blocks
        tmp = _block_for(tbm, src) if plain else _root_space_copy(tbm, src)
        body = root.bRepBodies.add(tmp) if tmp is not None else None
        if body:
            copied += 1
            body.name = f'{base_name} gutted {copied}'
            dress(body, src, plain)
        else:
            _log(f'Gutted: could not copy "{_body_label(src)}"')
        took = time.perf_counter() - started
        if took > 5:
            _log(f'Gutted: copying "{_body_label(src)}" took {took:.0f} s ({_describe_body(src)})')

    com = None
    if com_point:
        try:
            com = _add_com_point_direct(root, com_point)
            if com:
                com.name = COM_POINT_NAME
        except Exception:
            com = None
    return doc, new, com is not None, copied


def _run_gutted(design, detail, keep_colors, add_com, heavy_action=HEAVY_KEEP, manual_mass=None):
    """Assembly mode, Gutted: keep only the parts seen from outside. Summary, or None if cancelled.

    heavy_action: one of HEAVY_CHOICES, for parts with geometry that bloats a STEP (threads etc).
    """
    ui = _app().userInterface
    timings = _Timings()
    _log(f'Gutted | detail: {detail} | colors: {keep_colors} | '
         f'center of mass: {add_com} | heavy parts: {heavy_action}')
    bodies, hidden, non_solid = _collect_bodies(design)
    if not bodies:
        raise PetrifyError('No visible solid bodies found in this design.')
    _log(f'{len(bodies)} visible solid bodies ({hidden} hidden, {non_solid} non-solid ignored)')
    with timings.phase('Mass'):
        model_mass, com_point, _odd = _mass_properties(bodies)
    if not add_com:
        com_point = None
    target_mass = manual_mass if manual_mass is not None else model_mass
    if target_mass <= 0:
        raise PetrifyError('The visible bodies have zero total mass; set the mass manually.')

    triangles = []
    seen = _gutted_visible(bodies, detail, timings, triangles)
    if seen is None:
        return None
    order = sorted(seen)
    outside = [bodies[i] for i in order]
    _log(f'Gutted: {len(outside)} of {len(bodies)} bodies can be seen from outside')
    if not outside:
        raise PetrifyError('No part could be seen from outside. Nothing was changed.')

    base_name = _base_name(design)
    progress = ui.createProgressDialog()
    progress.isCancelButtonShown = True
    heavy = {}
    try:
        if heavy_action != HEAVY_KEEP:
            with timings.phase('Heavy parts'):
                heavy = _find_heavy(outside, [triangles[i] if i < len(triangles) else 0 for i in order],
                                    progress)
            if heavy is None:
                return None
            if heavy_action == HEAVY_DROP:
                outside = [b for k, b in enumerate(outside) if k not in heavy]
                blocks = set()
            else:
                blocks = set(heavy)
        else:
            blocks = set()
        if not outside:
            raise PetrifyError('Every outside part is heavy and would be left out. Nothing was changed.')
        with timings.phase('Copy'):
            made = _create_gutted_document(outside, base_name, keep_colors, com_point, progress, blocks)
    finally:
        progress.hide()
    if made is None:
        return None
    doc, new, has_com, copied = made
    root = new.rootComponent
    _log('Setting material and mass')
    with timings.phase('Material'):
        material = _material_copy(new, f'{base_name} gutted material', None)
        mass = _tune_density(
            material, lambda m: setattr(root, 'material', m),
            lambda: root.getPhysicalProperties(adsk.fusion.CalculationAccuracy.MediumCalculationAccuracy).mass,
            target_mass)
    first = (f'Made a new design with the {copied} outside parts of "{base_name}". It is open and '
             f'not saved yet: save it, or export it (File > Export, STEP). Your design is unchanged.')

    lines = [first, '',
             f'Parts kept (seen from outside): {copied} of {len(bodies)}',
             f'Left out as internal: {len(bodies) - len(seen)}',
             f'Original mass: {model_mass:.6g} kg',
             f'Gutted mass: {mass:.6g} kg' + (' (set manually)' if manual_mass is not None else ''),
             f'Material "{material.name}": {_density_g_cm3(mass, root.bRepBodies):.6g} g/cm³ '
             f'(one material for all parts, tuned to the mass)']
    if heavy:
        counts = {}
        for points, label in heavy.values():
            n, p = counts.get(label, (0, points))
            counts[label] = (n + 1, p)
        listed = sorted(counts.items(), key=lambda kv: -kv[1][0] * kv[1][1])
        shown = '\n  '.join(f'{n} × {label} ({p:,} spline points each)' for label, (n, p) in listed[:10])
        more = f'\n  …and {len(listed) - 10} more' if len(listed) > 10 else ''
        verb = 'replaced with plain blocks' if heavy_action == HEAVY_BLOCK else 'left out'
        lines.append(f'Heavy parts (modelled threads, dense vendor geometry) {verb}: '
                     f'{len(heavy)}\n  {shown}{more}')
    if com_point and has_com:
        lines.append(f'Center of mass of the whole model (mm): {com_point.x * 10:.3f}, '
                     f'{com_point.y * 10:.3f}, {com_point.z * 10:.3f}')
    notes = []
    if copied < len(outside):
        notes.append(f'{len(outside) - copied} outside parts could not be copied (see the log).')
    if heavy_action == HEAVY_KEEP:
        notes.append(f'Heavy parts were kept as they are. If the STEP comes out very large (modelled '
                     f'threads and the like), run again with Heavy parts: "{HEAVY_BLOCK}".')
    if hidden:
        notes.append(f'{hidden} hidden bodies were ignored; they neither show nor hide anything.')
    if non_solid:
        notes.append(f'{non_solid} surface/open bodies were ignored.')
    notes.append('Inside parts that show through vents or openings count as outside and are kept.')
    _record_history({
        'date': time.strftime('%Y-%m-%d %H:%M'), 'design': base_name, 'mode': 'gutted',
        'detail': detail, 'bodies': len(bodies), 'kept': copied,
        'mesh_s': round(timings.seconds('Meshing'), 1), 'render_s': round(timings.seconds('Visibility'), 1),
        'total_s': round(timings.total(), 1)})
    return _finish_summary(lines, notes, timings)


def _run_refill(design, body, envelope, detail, wall, manual_mass):
    """Single-body mode: fill the body's cavities in place, keeping its mass.

    Returns a summary message, or None if cancelled.
    """
    timings = _Timings()
    tbm = adsk.fusion.TemporaryBRepManager.get()
    label = _body_label(body)
    native = body.nativeObject or body
    root = design.rootComponent
    _log(f'Single-body mode on "{label}" ({_describe_body(body)}) | '
         f'fill: {"envelope" if envelope else "sealed only"} | detail: {detail} | '
         f'wall: {wall * 10:.3g} mm | '
         f'mass: {"manual %.6g kg" % manual_mass if manual_mass is not None else "keep"}')

    with timings.phase('Mass'):
        mass_before = body.getPhysicalProperties(ACCURACY).mass
        old_material = body.material
    target_mass = manual_mass if manual_mass is not None else mass_before
    if target_mass <= 0:
        raise PetrifyError(f'"{label}" has zero mass.')

    with timings.phase('Copy'):
        filled = _root_space_copy(tbm, body)
        if filled is None:
            raise PetrifyError(f'Could not read the geometry of "{label}".')
        volume_before = filled.volume

    with timings.phase('Sealed cavities'):
        filled, cavities, cavity_warning = _fill_cavities(tbm, filled)

    envelope_info = envelope_warning = None
    if envelope:
        result = _envelope_fill(tbm, root, filled, _accept_only(body), detail, wall, timings)
        if result is None:
            return None
        filled, envelope_info, envelope_warning = result

    added = filled.volume - volume_before
    lines = [f'Filled cavities in "{label}" in place.', '']
    notes = [w for w in (cavity_warning, envelope_warning) if w]

    _log(f'Volume added: {added:.6g} cm^3')
    if added > MIN_ADDED_VOLUME:
        _log(f'Updating the body in the design ({filled.faces.count} faces)')
        with timings.phase('Update body'):
            new_body = _replace_body(design, body, filled)
    else:
        new_body = native
        lines[0] = f'No cavities to fill in "{label}"; its geometry is unchanged.'
        if not envelope:
            notes.append('No sealed cavity was found. Use Fill: '
                         f'"{FILL_ENVELOPE}" to fill cavities that leak to the outside.')

    _log('Setting material and mass')
    with timings.phase('Material'):
        material = _own_material(design, [new_body], old_material)
        mass = _set_mass(material, [new_body], target_mass)

    lines += [
        f'Sealed cavities filled: {cavities}',
    ]
    if envelope_info:
        lines.append(f'Envelope fill: {envelope_info}')
    lines += [
        f'Volume added: {added:.6g} cm³',
        f'Mass before: {mass_before:.6g} kg',
        f'Mass now: {mass:.6g} kg' + (' (set manually)' if manual_mass is not None else ''),
        f'Material "{material.name}": {_density_g_cm3(mass, [new_body]):.6g} g/cm³',
    ]
    return _finish_summary(lines, notes, timings)


def _finish_summary(lines, notes, timings):
    if notes:
        lines += ['', 'Notes:'] + [f'- {n}' for n in notes]
    lines += ['', f'Time: {_format_seconds(timings.total())} ({timings.summary()})']
    if _run_log:
        lines.append(_log_path_line())
    _log('Summary: ' + ' | '.join(l for l in lines if l))
    return '\n'.join(lines)


# ----------------------------------------------------------------------------
# The command
# ----------------------------------------------------------------------------

def _active_design():
    return adsk.fusion.Design.cast(_app().activeProduct)


# ----------------------------------------------------------------------------
# Time estimate for the dialog
#
# Rays: the count per detail level is exact; the time per ray is measured on
# the spot with a few sample rays. Union: seconds per face united and the share
# of faces that get united come from earlier runs on this computer (the timing
# history), falling back to the seeds below.
# ----------------------------------------------------------------------------

HISTORY_FILE = os.path.join(LOG_DIR, 'timing history.json')
HISTORY_KEEP = 30
# Seeds, until this computer has run each mode (a 5,782-body assembly, 2026-12-15).
SEED_UNION_S_PER_FACE = 0.004
SEED_UNITE_SHARE = {'sealed': 1.0, 'envelope': 0.6, 'skin': 0.1}
SAMPLE_RAYS = 3

_dialog_stats = {}


def _load_history():
    try:
        with open(HISTORY_FILE, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _record_history(entry):
    data = (_load_history() + [entry])[-HISTORY_KEEP:]
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(HISTORY_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=1)
    except OSError:
        pass


def _median(values, default):
    values = sorted(v for v in values if v is not None and v > 0)
    return values[len(values) // 2] if values else default


def _union_rates(mode):
    """(seconds per united face, share of faces united) for a mode, from history or seeds."""
    runs = [r for r in _load_history() if r.get('unite_faces')]
    per_face = _median([r['union_s'] / r['unite_faces'] for r in runs], SEED_UNION_S_PER_FACE)
    same = [r for r in runs if r.get('mode') == mode and r.get('faces')]
    share = _median([r['unite_faces'] / r['faces'] for r in same], SEED_UNITE_SHARE[mode])
    return per_face, share


def _ray_counts(mn, mx):
    """Rays per detail level for the box mn..mx (same grid as _envelope_build)."""
    counts = {}
    for level, cells in DETAIL_CELLS.items():
        cell = max(max(b - a for a, b in zip(mn, mx)) / cells, ENVELOPE_MIN_CELL)

        def nodes(u, v):
            return (max(1, int(round((mx[u] - mn[u]) / cell))) + 1) * \
                   (max(1, int(round((mx[v] - mn[v]) / cell))) + 1)
        counts[level] = nodes(1, 2) + nodes(0, 2) + nodes(0, 1)
    return counts


def _sample_ray_seconds(root, mn, mx):
    """Seconds per envelope ray on this model: a few rays through the middle, timed."""
    centre = [(a + b) / 2 for a, b in zip(mn, mx)]
    start = time.perf_counter()
    for axis in range(SAMPLE_RAYS):
        p = list(centre)
        p[axis % 3] = mn[axis % 3] - ENVELOPE_PAD
        hits = adsk.core.ObjectCollection.create()
        root.findBRepUsingRay(_make_point(p), _unit(axis % 3),
                              adsk.fusion.BRepEntityTypes.BRepFaceEntityType, -1.0, True, hits)
        [_coord(hits.item(i), axis % 3) for i in range(hits.count)]
    return (time.perf_counter() - start) / SAMPLE_RAYS


def _gather_dialog_stats(design, bodies):
    """Model facts for the time estimate and mass (assembly mode); {} if anything goes wrong.

    One pass over the bodies for faces, box and a fast mass, so the dialog opens
    quickly on big assemblies.
    """
    try:
        if not bodies:
            return {}
        faces = 0
        mass = 0.0
        mn = [math.inf] * 3
        mx = [-math.inf] * 3
        low = adsk.fusion.CalculationAccuracy.LowCalculationAccuracy
        for i, b in enumerate(bodies):
            _keep_alive(i)
            faces += b.faces.count
            mass += b.getPhysicalProperties(low).mass
            box = b.boundingBox
            lo = _box_list(box.minPoint)
            hi = _box_list(box.maxPoint)
            for k in range(3):
                mn[k] = min(mn[k], lo[k])
                mx[k] = max(mx[k], hi[k])
        return {'faces': faces, 'bodies': len(bodies), 'mass': mass,
                'rays': _ray_counts(mn, mx),
                'ray_s': _sample_ray_seconds(design.rootComponent, mn, mx)}
    except Exception:
        _log('Time estimate unavailable:\n' + traceback.format_exc())
        return {}


def _format_estimate(seconds):
    """Round a time estimate to what it's worth: '40 s', '12 min', '2 h 15 min'."""
    if seconds < 60:
        return f'{max(10, round(seconds, -1)):.0f} s'
    minutes = round(seconds / 60)
    if minutes < 90:
        return f'{minutes} min'
    return f'{minutes // 60} h {round(minutes % 60, -1):.0f} min'


def _mode(envelope, skin_only):
    return 'skin' if envelope and skin_only else ('envelope' if envelope else 'sealed')


def _estimate_text(envelope, detail, skin_only):
    stats = _dialog_stats
    if not stats:
        return ''
    per_face, share = _union_rates(_mode(envelope, skin_only))
    union_s = stats['faces'] * share * per_face
    ray_s = stats['rays'][detail] * stats['ray_s'] if envelope else 0.0
    parts = f'union ~{_format_estimate(union_s)}'
    if envelope:
        parts = f'{stats["rays"][detail]:,} rays ~{_format_estimate(ray_s)}, ' + parts
    return (f'<b>Estimated time: about {_format_estimate(ray_s + union_s)}</b> ({parts}). '
            'A rough guide that improves with every run.')


def _quick_mass(design, single):
    """Fast (+/-1%) mass for the dialog, or None."""
    try:
        if single:
            return single.physicalProperties.mass
        bodies, _hidden, _non_solid = _collect_bodies(design)
        return sum(b.physicalProperties.mass for b in bodies)
    except Exception:
        return None


def _manual_selected(inputs):
    group = adsk.core.RadioButtonGroupCommandInput.cast(inputs.itemById(INPUT_MASS_SOURCE))
    return bool(group and group.selectedItem and group.selectedItem.name == MASS_MANUAL)


def _gutted_selected(inputs):
    fill = adsk.core.DropDownCommandInput.cast(inputs.itemById(INPUT_FILL))
    return bool(fill and fill.selectedItem and fill.selectedItem.name == FILL_GUTTED)


def _gutted_estimate_text():
    stats = _dialog_stats
    if not stats:
        return ''
    seconds = stats['bodies'] * GUTTED_SECONDS_PER_BODY + 40
    return (f'<b>Estimated time: about {_format_estimate(seconds)}</b> (no union: the parts seen '
            'from outside are copied as they are).')


def _apply_fill_choice(inputs):
    """Enable the inputs that apply to the chosen Fill, and refresh the estimate."""
    envelope = _envelope_selected(inputs)
    gutted = _gutted_selected(inputs)
    assembly = inputs.itemById(INPUT_COM).isEnabled      # enabled exactly when not single-body
    inputs.itemById(INPUT_DETAIL).isEnabled = envelope or gutted
    inputs.itemById(INPUT_WALL).isEnabled = envelope
    skin = inputs.itemById(INPUT_SKIN)
    if skin:
        skin.isEnabled = envelope and assembly
    heavy = inputs.itemById(INPUT_HEAVY)
    if heavy:
        heavy.isEnabled = gutted and assembly
    new_design = inputs.itemById(INPUT_NEW_DESIGN)
    if new_design:
        new_design.isEnabled = assembly and not gutted     # Gutted always makes a new design
    box = adsk.core.TextBoxCommandInput.cast(inputs.itemById(INPUT_ESTIMATE))
    if box and _dialog_stats:
        if gutted:
            box.formattedText = _gutted_estimate_text()
        else:
            detail = adsk.core.DropDownCommandInput.cast(inputs.itemById(INPUT_DETAIL))
            skin = adsk.core.BoolValueCommandInput.cast(inputs.itemById(INPUT_SKIN))
            box.formattedText = _estimate_text(
                envelope, detail.selectedItem.name if detail.selectedItem else DETAIL_COARSE,
                bool(skin and skin.value))


def _envelope_selected(inputs):
    fill = adsk.core.DropDownCommandInput.cast(inputs.itemById(INPUT_FILL))
    return bool(fill and fill.selectedItem and fill.selectedItem.name == FILL_ENVELOPE)


def _read_options(inputs):
    """Dialog values as (add_com, envelope, detail, wall_cm, manual_mass_kg_or_None, keep_colors,
    skin_only, new_design)."""
    add_com = adsk.core.BoolValueCommandInput.cast(inputs.itemById(INPUT_COM)).value
    keep_colors = adsk.core.BoolValueCommandInput.cast(inputs.itemById(INPUT_COLORS)).value
    envelope = _envelope_selected(inputs)
    detail_input = adsk.core.DropDownCommandInput.cast(inputs.itemById(INPUT_DETAIL))
    detail = detail_input.selectedItem.name if detail_input.selectedItem else DETAIL_COARSE
    wall = adsk.core.ValueCommandInput.cast(inputs.itemById(INPUT_WALL)).value
    manual_mass = None
    if _manual_selected(inputs):
        manual_mass = adsk.core.ValueCommandInput.cast(inputs.itemById(INPUT_MASS)).value
    skin_only = envelope and adsk.core.BoolValueCommandInput.cast(inputs.itemById(INPUT_SKIN)).value
    new_design = adsk.core.BoolValueCommandInput.cast(inputs.itemById(INPUT_NEW_DESIGN)).value
    return add_com, envelope, detail, wall, manual_mass, keep_colors, skin_only, new_design


class PetrifyExecuteHandler(adsk.core.CommandEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        ui = _app().userInterface
        log_line = ''
        try:
            add_com, envelope, detail, wall, manual_mass, keep_colors, skin_only, new_design = \
                _read_options(args.command.commandInputs)
            gutted = _gutted_selected(args.command.commandInputs)
            _last_options['gutted'] = gutted
            _last_options['envelope'] = envelope
            _last_options['detail'] = detail
            _last_options['wall'] = wall
            _last_options['manual'] = manual_mass is not None
            if manual_mass is not None:
                _last_options['mass'] = manual_mass

            with _logged_run(CMD_NAME):
                log_line = _log_path_line()
                design = _active_design()
                if not design:
                    raise PetrifyError('Open a design (model or assembly) first.')
                single = _find_single_body(design)
                if single and gutted:
                    raise PetrifyError(f'{FILL_GUTTED} needs an assembly: there is only one '
                                       'visible body here, so there is nothing inside to take out.')
                if gutted:
                    _last_options['add_com'] = add_com
                    _last_options['colors'] = keep_colors
                    heavy_input = adsk.core.DropDownCommandInput.cast(
                        args.command.commandInputs.itemById(INPUT_HEAVY))
                    heavy_action = (heavy_input.selectedItem.name
                                    if heavy_input and heavy_input.selectedItem else HEAVY_KEEP)
                    _save_setting('heavy', heavy_action)
                    summary = _run_gutted(design, detail, keep_colors, add_com, heavy_action, manual_mass)
                elif single:
                    summary = _run_refill(design, single, envelope, detail, wall, manual_mass)
                else:
                    _last_options['add_com'] = add_com
                    _last_options['colors'] = keep_colors
                    _last_options['skin'] = skin_only
                    _save_setting('new_design', new_design)
                    summary = _run_petrify(design, add_com, envelope, detail, wall,
                                           manual_mass, keep_colors, skin_only, new_design)
                if summary is None:
                    _log('Cancelled by user; changes rolled back.')

            if summary is None:
                args.executeFailed = True  # cancelled: roll back
                args.executeFailedMessage = f'{CMD_NAME} cancelled.'
                return
            ui.messageBox(summary, CMD_NAME)
        except PetrifyError as e:
            args.executeFailed = True
            ui.messageBox(f'{e}\n\n{log_line}'.strip(), CMD_NAME)
        except Exception:
            args.executeFailed = True
            ui.messageBox(f'{CMD_NAME} failed:\n{traceback.format_exc()}\n{log_line}'.strip(),
                          CMD_NAME)


class PetrifyInputChangedHandler(adsk.core.InputChangedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            inputs = args.inputs
            if args.input.id == INPUT_MASS_SOURCE:
                inputs.itemById(INPUT_MASS).isEnabled = _manual_selected(inputs)
            elif args.input.id == INPUT_FILL:
                _apply_fill_choice(inputs)
                return
            if _gutted_selected(inputs):
                return
            if args.input.id in (INPUT_FILL, INPUT_DETAIL, INPUT_SKIN):
                box = adsk.core.TextBoxCommandInput.cast(inputs.itemById(INPUT_ESTIMATE))
                if box and _dialog_stats:
                    detail = adsk.core.DropDownCommandInput.cast(inputs.itemById(INPUT_DETAIL))
                    skin = adsk.core.BoolValueCommandInput.cast(inputs.itemById(INPUT_SKIN))
                    box.formattedText = _estimate_text(
                        _envelope_selected(inputs),
                        detail.selectedItem.name if detail.selectedItem else DETAIL_COARSE,
                        bool(skin and skin.value))
        except Exception:
            _log(traceback.format_exc())


class PetrifyValidateHandler(adsk.core.ValidateInputsEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            inputs = args.inputs
            valid = True
            if _manual_selected(inputs):
                mass_input = adsk.core.ValueCommandInput.cast(inputs.itemById(INPUT_MASS))
                valid = mass_input.isValidExpression and mass_input.value > 0
            if _envelope_selected(inputs):
                wall_input = adsk.core.ValueCommandInput.cast(inputs.itemById(INPUT_WALL))
                valid = valid and wall_input.isValidExpression and wall_input.value > 0
            args.areInputsValid = valid
        except Exception:
            args.areInputsValid = False


class PetrifyCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            cmd = args.command
            inputs = cmd.commandInputs
            design = _active_design()
            collected = _collect_bodies(design) if design else None
            single = _find_single_body(design, collected) if design else None
            cmd.okButtonText = 'Fill cavities' if single else CMD_NAME

            fill = inputs.addDropDownCommandInput(
                INPUT_FILL, 'Fill', adsk.core.DropDownStyles.TextListDropDownStyle)
            gutted_first = _last_options['gutted'] and not single
            fill.listItems.add(FILL_SEALED, not _last_options['envelope'] and not gutted_first)
            fill.listItems.add(FILL_ENVELOPE, _last_options['envelope'] and not gutted_first)
            fill.listItems.add(FILL_GUTTED, gutted_first)
            fill.tooltip = 'What to fill inside the petrified body.'
            fill.tooltipDescription = (
                f'{FILL_SEALED}: fills only cavities that are completely closed off. '
                'Any gap or clearance to the outside leaves the inside hollow.<br><br>'
                f'{FILL_ENVELOPE}: fills everything more than one wall thickness inside '
                'the outer skin, even with small gaps. Holes and pockets shallower than '
                'the wall thickness stay open. Slower.<br><br>'
                f'{FILL_GUTTED}: no union and no fill. Only the parts that can be seen from '
                'outside are kept, copied as they are with their own colors (one material, tuned to the mass); '
                'everything inside is left out. Parts showing through vents or openings are '
                'kept. The result is a new, unsaved design; yours is not changed. Minutes instead of hours on big assemblies: use it for a customer STEP '
                'with no internals. Detail sets how small a visible part can be and still be '
                'found.')

            wall = inputs.addValueInput(INPUT_WALL, 'Wall thickness', 'mm',
                                        adsk.core.ValueInput.createByReal(_last_options['wall']))
            wall.isEnabled = _last_options['envelope']
            wall.tooltip = 'How deep below the outer skin the fill starts.'
            wall.tooltipDescription = (
                'Set it to the wall thickness of the enclosure, or a little less. '
                'Too large leaves a hollow gap inside the walls; smaller is safe '
                '(the fill just overlaps the walls). Holes and pockets deeper than '
                'this get a floor at this depth.')

            detail = inputs.addDropDownCommandInput(
                INPUT_DETAIL, 'Detail', adsk.core.DropDownStyles.TextListDropDownStyle)
            for level in DETAIL_CELLS:
                detail.listItems.add(level, level == _last_options['detail'])
            detail.isEnabled = _last_options['envelope']
            detail.tooltip = 'Envelope ray grid density.'
            detail.tooltipDescription = '<br>'.join(
                f'{level}: {cells} cells along the longest side.'
                for level, cells in DETAIL_CELLS.items()) + (
                '<br><br>Each step up is about 4x the rays and time. The fill reaches '
                'the walls at any setting; finer detail only follows smaller features '
                '(e.g. gaps between protruding parts) more closely.')

            heavy_choice = _load_settings().get('heavy', HEAVY_BLOCK)
            if heavy_choice not in HEAVY_CHOICES:
                heavy_choice = HEAVY_BLOCK
            heavy = inputs.addDropDownCommandInput(
                INPUT_HEAVY, 'Heavy parts', adsk.core.DropDownStyles.TextListDropDownStyle)
            for choice in HEAVY_CHOICES:
                heavy.listItems.add(choice, choice == heavy_choice)
            heavy.isEnabled = gutted_first
            heavy.tooltip = 'Gutted only: parts whose geometry would bloat the STEP file.'
            heavy.tooltipDescription = (
                'Modelled threads, knurling and dense vendor models can make a STEP file hundreds of '
                'MB and slow to open, for parts nobody needs in detail. Petrify finds parts with far '
                'more spline geometry than their size warrants (a threaded M6 screw is typical; a '
                'connector housing usually is not).<br><br>'
                f'{HEAVY_KEEP}: copy them anyway.<br>'
                f'{HEAVY_BLOCK}: a plain block of the same size, place and color.<br>'
                f'{HEAVY_DROP}: no trace of them.<br><br>'
                'The summary lists every part treated this way. Remembered.')

            skin = inputs.addBoolValueInput(INPUT_SKIN, 'Skin only (faster)', True, '',
                                            _last_options['skin'] and not single)
            skin.isEnabled = _last_options['envelope'] and not single
            skin.tooltip = 'Unite only the parts seen from outside; the fill stands in for the rest.'
            skin.tooltipDescription = (
                'Envelope only. The rays already show which parts make up the outside. With this '
                'on, only those parts are united and the envelope fill replaces everything else, '
                'which on big assemblies cuts the union from hours to minutes.<br><br>'
                'A small part on the outside that no ray happens to hit (a screw head, a small '
                'connector) is left out. A finer Detail hits more of them.')

            _dialog_stats.clear()
            if design and not single:
                _dialog_stats.update(_gather_dialog_stats(design, collected[0]))
            estimate = _estimate_text(_last_options['envelope'], _last_options['detail'],
                                      _last_options['skin'])
            box = inputs.addTextBoxCommandInput(INPUT_ESTIMATE, '', estimate, 2, True)
            box.isVisible = bool(estimate)

            com = inputs.addBoolValueInput(INPUT_COM, 'Copy center of mass', True, '',
                                           _last_options['add_com'] and not single)
            com.isEnabled = not single

            colors = inputs.addBoolValueInput(INPUT_COLORS, 'Keep colors', True, '',
                                              _last_options['colors'] and not single)
            colors.isEnabled = not single
            colors.tooltip = 'Give the petrified body the colors of the original parts.'
            colors.tooltipDescription = (
                'Each face of the petrified body takes the appearance of the part face it '
                'came from. Filled cavities and envelope faces take the most common one. '
                'Adds a few seconds on large assemblies.')

            new_design = inputs.addBoolValueInput(INPUT_NEW_DESIGN, 'Put the result in a new design',
                                                  True, '', _load_settings().get('new_design', True) is not False
                                                  and not single)
            new_design.isEnabled = not single
            new_design.tooltip = 'Recommended for larger assemblies.'
            new_design.tooltipDescription = (
                'The petrified body goes into a new, unsaved design, ready to save or export as '
                'STEP; your design is not changed.<br><br>'
                'Off: it goes into a new component in this design. On a large assembly that is '
                'much slower, because Fusion recomputes the design. This choice is remembered.')

            manual = _last_options['manual']
            source = inputs.addRadioButtonGroupCommandInput(INPUT_MASS_SOURCE, 'Mass')
            source.listItems.add(MASS_FROM_MODEL, not manual)
            source.listItems.add(MASS_MANUAL, manual)

            if single:
                model_mass = _quick_mass(design, single)
            else:
                model_mass = _dialog_stats.get('mass')
            initial = _last_options['mass'] or model_mass or 1.0
            mass_input = inputs.addValueInput(INPUT_MASS, 'Mass', 'kg',
                                              adsk.core.ValueInput.createByReal(initial))
            mass_input.isEnabled = manual

            if single:
                info = (f'Single body "{_body_label(single)}": its cavities will be filled '
                        'in place. "Inherit from model" keeps its current mass')
                info += f' (approx. {model_mass:.4g} kg).' if model_mass is not None else '.'
            elif model_mass is not None:
                info = (f'Model mass: approx. {model_mass:.4g} kg (visible solid bodies). '
                        'Material density is worked out from the chosen mass.')
            else:
                info = 'Material density is worked out from the chosen mass.'
            info += ('<br><b>If Fusion freezes, restart it and run Petrify again</b> '
                     '(save first). The part that caused the freeze is skipped next time.')
            inputs.addTextBoxCommandInput(INPUT_INFO, '', info, 4, True)
            if gutted_first:
                _apply_fill_choice(inputs)

            for event, handler in ((cmd.execute, PetrifyExecuteHandler()),
                                   (cmd.inputChanged, PetrifyInputChangedHandler()),
                                   (cmd.validateInputs, PetrifyValidateHandler())):
                event.add(handler)
                handlers.append(handler)
        except Exception:
            _app().userInterface.messageBox(traceback.format_exc(), CMD_NAME)


# ----------------------------------------------------------------------------
# Ordain Mass command (formerly Set Mass; the command ID is unchanged so
# toolbar customisations survive): give selected bodies an exact total mass by tuning the
# density of a material of their own (same method as Petrify).
# ----------------------------------------------------------------------------

SETMASS_CMD_ID = 'DaneccaSetMassCmd'
SETMASS_CMD_NAME = 'Say Mass'
SETMASS_TOOLTIP = ('Give the selected bodies an exact total mass by adjusting the density '
                   'of their material (a copy, so other bodies are not affected).')
SETMASS_BODIES = 'setmass_bodies'
SETMASS_MASS = 'setmass_mass'
SETMASS_INFO = 'setmass_info'


def _selected_bodies(inputs):
    sel = adsk.core.SelectionCommandInput.cast(inputs.itemById(SETMASS_BODIES))
    return [adsk.fusion.BRepBody.cast(sel.selection(i).entity) for i in range(sel.selectionCount)]


def _current_mass(bodies):
    return sum(b.getPhysicalProperties(ACCURACY).mass for b in bodies)


def _setmass_info(bodies):
    if not bodies:
        return 'Select one or more solid bodies.'
    materials = sorted({b.material.name for b in bodies if b.material})
    return (f'Current mass: {_current_mass(bodies):.6g} kg '
            f'({len(bodies)} {"body" if len(bodies) == 1 else "bodies"}; '
            f'material: {", ".join(materials) or "none"}).')


class SetMassExecuteHandler(adsk.core.CommandEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        ui = _app().userInterface
        try:
            inputs = args.command.commandInputs
            bodies = _selected_bodies(inputs)
            target = adsk.core.ValueCommandInput.cast(inputs.itemById(SETMASS_MASS)).value
            design = _active_design()
            if not design or not bodies:
                raise PetrifyError('Select one or more solid bodies.')

            with _logged_run(SETMASS_CMD_NAME):
                _log(f'Target {target:.6g} kg on: ' +
                     ', '.join(f'"{_body_label(b)}"' for b in bodies))
                before = _current_mass(bodies)
                current = bodies[0].material
                material = _own_material(design, bodies, current)
                mass = _set_mass(material, bodies, target)
                natives = [b.nativeObject or b for b in bodies]
                summary = (f'Mass set on {len(bodies)} '
                           f'{"body" if len(bodies) == 1 else "bodies"}.\n\n'
                           f'Mass before: {before:.6g} kg\n'
                           f'Mass now: {mass:.6g} kg\n'
                           f'Material "{material.name}": '
                           f'{_density_g_cm3(mass, natives):.6g} g/cm³')
                _log(summary.replace('\n', ' | '))
            ui.messageBox(summary, SETMASS_CMD_NAME)
        except PetrifyError as e:
            args.executeFailed = True
            ui.messageBox(str(e), SETMASS_CMD_NAME)
        except Exception:
            args.executeFailed = True
            ui.messageBox(f'{SETMASS_CMD_NAME} failed:\n{traceback.format_exc()}', SETMASS_CMD_NAME)


class SetMassInputChangedHandler(adsk.core.InputChangedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            if args.input.id != SETMASS_BODIES:
                return
            inputs = args.inputs
            bodies = _selected_bodies(inputs)
            info = adsk.core.TextBoxCommandInput.cast(inputs.itemById(SETMASS_INFO))
            info.formattedText = _setmass_info(bodies)
        except Exception:
            _log(traceback.format_exc())


class SetMassValidateHandler(adsk.core.ValidateInputsEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            inputs = args.inputs
            mass_input = adsk.core.ValueCommandInput.cast(inputs.itemById(SETMASS_MASS))
            args.areInputsValid = bool(_selected_bodies(inputs)) and \
                mass_input.isValidExpression and mass_input.value > 0
        except Exception:
            args.areInputsValid = False


class SetMassCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def __init__(self):
        super().__init__()

    def notify(self, args):
        try:
            cmd = args.command
            cmd.okButtonText = 'Say mass'
            inputs = cmd.commandInputs

            sel = inputs.addSelectionInput(SETMASS_BODIES, 'Bodies', 'Select solid bodies')
            sel.addSelectionFilter('SolidBodies')
            sel.setSelectionLimits(1, 0)

            # Preselect the obvious body: the only visible one (e.g. a petrified body).
            design = _active_design()
            single = _find_single_body(design) if design else None
            if single:
                sel.addSelection(single)
            bodies = [single] if single else []

            initial = _current_mass(bodies) if bodies else (_last_options['mass'] or 1.0)
            inputs.addValueInput(SETMASS_MASS, 'Mass', 'kg',
                                 adsk.core.ValueInput.createByReal(initial))
            inputs.addTextBoxCommandInput(SETMASS_INFO, '', _setmass_info(bodies), 2, True)

            for event, handler in ((cmd.execute, SetMassExecuteHandler()),
                                   (cmd.inputChanged, SetMassInputChangedHandler()),
                                   (cmd.validateInputs, SetMassValidateHandler())):
                event.add(handler)
                handlers.append(handler)
        except Exception:
            _app().userInterface.messageBox(traceback.format_exc(), SETMASS_CMD_NAME)


# ----------------------------------------------------------------------------
# The rename from Shrinkwrap (v2.0.0)
#
# Installs from before the rename have a Shrinkwrap.bundle. Their updater only
# installs Shrinkwrap.bundle, so the repo keeps a small migration stub under
# that name, which installs Petrify and removes itself. If a full old
# Shrinkwrap.bundle is still around (e.g. Petrify was copied in by hand), it
# must go: it uses the same command IDs, so with both loaded every click
# would run twice.
# ----------------------------------------------------------------------------

def _carry_over_legacy_data():
    """Copy the freeze skip list from the old log folder, if not done yet."""
    for name in LEGACY_CARRIED_FILES:
        src = os.path.join(LEGACY_LOG_DIR, name)
        dst = os.path.join(LOG_DIR, name)
        try:
            if os.path.isfile(src) and not os.path.exists(dst):
                os.makedirs(LOG_DIR, exist_ok=True)
                with open(src, 'rb') as f_in, open(dst, 'wb') as f_out:
                    f_out.write(f_in.read())
                _log(f'Carried over {name} from {LEGACY_LOG_DIR}')
        except Exception:
            pass


def _retire_legacy_addin():
    """Remove an installed Shrinkwrap.bundle. Returns 'none', 'stub' or 'full'.

    'full' means the real pre-rename add-in was installed, so it is loaded in
    this session too and owns the buttons until Fusion restarts.
    """
    try:
        legacy = os.path.join(_addins_install_path(), LEGACY_BUNDLE)
        if not legacy:
            return 'none'
    except Exception:
        return 'none'
    if not os.path.isdir(legacy):
        return 'none'
    kind = 'full'
    try:
        with open(os.path.join(legacy, 'Contents', 'Shrinkwrap.py'), encoding='utf-8') as f:
            if LEGACY_STUB_MARKER in f.read():
                kind = 'stub'
    except OSError:
        pass
    # Move it aside first (instant), then delete; whatever can't be deleted
    # while Fusion has it open is cleared at the next start.
    retired = f'{legacy}.retired'
    try:
        if os.path.isdir(retired):
            shutil.rmtree(retired, ignore_errors=True)
        os.replace(legacy, retired)
        shutil.rmtree(retired, ignore_errors=True)
        _log(f'Removed the pre-rename {LEGACY_BUNDLE} ({kind})')
    except OSError as e:
        _log(f'Could not remove {legacy}: {e}')
    return kind


# ----------------------------------------------------------------------------
# Registration API (called by Athanor)
# ----------------------------------------------------------------------------

COMMANDS = (
    (CMD_ID, CMD_NAME, CMD_TOOLTIP,
     os.path.join(_HERE, 'resources', 'PetrifyButton'), PetrifyCreatedHandler),
    (SETMASS_CMD_ID, SETMASS_CMD_NAME, SETMASS_TOOLTIP,
     os.path.join(_HERE, 'resources', 'OrdainMassButton'), SetMassCreatedHandler),
)


def register(ui, ext_handlers):
    """Register Petrify and Ordain Mass buttons. Called from Athanor's run()."""
    try:
        _carry_over_legacy_data()
        if _retire_legacy_addin() == 'full':
            ui.messageBox('Shrinkwrap has been renamed Petrify.\n\n'
                          'The old Shrinkwrap add-in has been removed. Please restart '
                          'Fusion to finish switching to Petrify.', 'Petrify')
            return

        workspace = ui.workspaces.itemById(WORKSPACE_ID)
        panel = workspace.toolbarPanels.itemById(PANEL_ID) if workspace else None
        if not panel:
            _log(f'Panel {PANEL_ID} not found; Petrify buttons not added')

        for cmd_id, name, tooltip, icon, created_class in COMMANDS:
            cmd_def = ui.commandDefinitions.itemById(cmd_id)
            if not cmd_def:
                cmd_def = ui.commandDefinitions.addButtonDefinition(cmd_id, name, tooltip, icon)
            on_created = created_class()
            cmd_def.commandCreated.add(on_created)
            handlers.append(on_created)
            ext_handlers.append(on_created)

            if panel:
                ctrl = panel.controls.itemById(cmd_id)
                if not ctrl:
                    ctrl = panel.controls.addCommand(cmd_def)
                ctrl.isVisible = True
        _log(f'v{PETRIFY_VERSION} loaded (via Athanor)')

    except Exception:
        ui.messageBox('Petrify failed to start:\n{}'.format(traceback.format_exc()), 'Petrify')


def unregister(ui):
    """Remove Petrify buttons and command definitions. Called from Athanor's stop()."""
    try:
        workspace = ui.workspaces.itemById(WORKSPACE_ID)
        panel = workspace.toolbarPanels.itemById(PANEL_ID) if workspace else None
        for cmd_id, *_rest in COMMANDS:
            try:
                if panel:
                    ctrl = panel.controls.itemById(cmd_id)
                    if ctrl:
                        ctrl.deleteMe()
                cmd_def = ui.commandDefinitions.itemById(cmd_id)
                if cmd_def:
                    cmd_def.deleteMe()
            except Exception:
                pass
    except Exception:
        pass
    handlers.clear()
