"""Raise As Fastener: turn your own part into a Fusion fastener.

Fusion puts a part in an assembly's Fasteners folder (and treats it as a fastener in parts lists) when the part's
own file was made by Insert Fastener: its root component reports isLibraryItem. The API can't set that flag, but
the flag stays with the file through copying, renaming, export/upload and complete rebuilding. So this tool
uploads a copy of a donor fastener file shipped with the add-in (an empty design that carries the flag), brings
the chosen part's bodies into it with their materials and appearances, and saves it under the part's name in the
chosen folder. The original part's file is never changed.

- Part open: that part is raised.
- Assembly open: pick a component in the model; once raised, every instance of it in the assembly is swapped
  for the new fastener, with joints and constraints carried over (Supplant's rebuild, mapped automatically
  because the geometry is identical).
- Empty design: browse to the model to open, then raise it.
"""

import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
import traceback

import adsk.core
import adsk.fusion

COMMAND_ID = 'ConFusionRaiseFastenerCmd'     # never rename once released: Fusion keys toolbar customisations by id
COMMAND_RUN_ID = 'ConFusionRaiseFastenerRunCmd'
PALETTE_ID = 'ConFusionRaiseFastenerPalette'
PALETTE_TITLE = 'Raise As Fastener'
PANEL_ID = 'InsertPanel'
ANCHOR_ID = 'FusionFastenersCommand'          # Fusion's own Insert Fastener: sit right after it
SUPPLANT_KEYS = ('confusion_supplant_core', 'athanor_supplant_core')
UPLOAD_TIMEOUT = 180                          # seconds
PREFS_APP = 'Athanor'                         # per-user prefs folder name (Athanor uses its own)

_retained = []
_palette = None
_ph = None
_run_handler = None
_run_pending = {}
_sel = {'handler': None, 'busy': False, 'doc_handler': None}

_state = {
    'mode': 'empty',          # 'part' | 'assembly' | 'empty' | 'none'
    'occ': None,              # picked occurrence (assembly mode)
    'picking': False,
    'folder_id': None, 'folder_path': '',
    'browse_for': None,       # 'folder' | 'file' | None
    'browse_id': '',          # folder id being shown ('' = projects of the active hub)
    'browse_items': [], 'browse_path': '',
    'busy': '', 'note': '', 'note_kind': '',
    'trash_source': False,    # part mode: move the original to the hub's deleted items (if nothing uses it)
}


def _prefs_path():
    """Per-user file outside the bundle, so updates don't wipe it."""
    if sys.platform == 'darwin':
        base = os.path.join(os.path.expanduser('~'), 'Library', 'Application Support')
    else:
        base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
    return os.path.join(base, PREFS_APP, 'raise_fastener.json')


def _load_folder():
    """The folder chosen last time, kept until the user picks another."""
    try:
        with open(_prefs_path(), encoding='utf-8') as f:
            d = json.load(f)
        _state['folder_id'] = d.get('folder_id') or None
        _state['folder_path'] = d.get('folder_path') or ''
        _state['trash_source'] = bool(d.get('trash_source'))
    except Exception:
        pass


def _save_prefs():
    try:
        path = _prefs_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'folder_id': _state['folder_id'], 'folder_path': _state['folder_path'],
                       'trash_source': bool(_state.get('trash_source'))}, f)
    except Exception:
        pass


def _set_folder(folder):
    _state['folder_id'] = folder.id
    _state['folder_path'] = _folder_path(folder)
    _save_prefs()


def _log(msg):
    try:
        adsk.core.Application.get().log('[Raise As Fastener] ' + msg)
    except Exception:
        pass


def _res_folder():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'resources', 'RaiseFastener')


def _donor_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'donor', 'donor.f3d')


def _design():
    return adsk.fusion.Design.cast(adsk.core.Application.get().activeProduct)


# --- what is being raised ----------------------------------------------------------------------------------------------

def _detect():
    """Work out the mode from the active document."""
    des = _design()
    if des is None:
        _state['mode'] = 'none'
        _state['occ'] = None
        return
    root = des.rootComponent
    if root.occurrences.count:
        _state['mode'] = 'assembly'
        occ = _state['occ']
        if occ is not None:
            try:
                # a linked part's component belongs to its own design, so check the occurrence is in this one
                if not occ.isValid or not des.findEntityByToken(occ.entityToken):
                    _state['occ'] = None
            except Exception:
                _state['occ'] = None
    elif root.bRepBodies.count:
        _state['mode'] = 'part'
        _state['occ'] = None
    else:
        _state['mode'] = 'empty'
        _state['occ'] = None


def _source_component():
    if _state['mode'] == 'part':
        return _design().rootComponent
    if _state['mode'] == 'assembly' and _state['occ'] is not None:
        return _state['occ'].component
    return None


def _clean_name(name):
    return re.sub(r'\s+v\d+$', '', (name or '').strip()) or 'Raised fastener'


def _source_name():
    if _state['mode'] == 'part':
        doc = adsk.core.Application.get().activeDocument
        try:
            if doc.dataFile is not None:
                return _clean_name(doc.dataFile.name)
        except Exception:
            pass
        return _clean_name(doc.name)
    comp = _source_component()
    return _clean_name(comp.name) if comp else ''


def _instances(comp):
    """Every occurrence of comp in the active design."""
    des = _design()
    out = []
    for o in des.rootComponent.allOccurrences:
        try:
            if o.component == comp:
                out.append(o)
        except Exception:
            pass
    return out


def _bodies_of(comp):
    """(body, matrix-or-None) for every visible body of comp and its sub-components, in comp's frame."""
    out = [(b, None) for b in comp.bRepBodies if b.isLightBulbOn]
    for o in comp.allOccurrences:
        try:
            if not o.isLightBulbOn:
                continue
            m = adsk.core.Matrix3D.create()
            x = o
            while x is not None:                       # occurrence chain up to comp
                m.transformBy(x.nativeObject.transform2 if x.nativeObject else x.transform2)
                x = x.assemblyContext
            for b in o.component.bRepBodies:
                if b.isLightBulbOn:
                    out.append((b, m))
        except Exception:
            pass
    if not out:                                        # everything hidden: take them all rather than nothing
        out = [(b, None) for b in comp.bRepBodies]
    return out


def _own_look(entity, sources):
    """entity's appearance when it was set on the entity itself (not inherited from its material), else None."""
    try:
        if entity.appearanceSourceType in sources:
            return entity.appearance
    except Exception:
        pass
    return None


_AST = adsk.core.AppearanceSourceTypes
BODY_LOOK = (_AST.BodyAppearanceSource, _AST.OverrideAppearanceSource, _AST.OccurrenceAppearanceSource)
FACE_LOOK = (_AST.FaceAppearanceSource, _AST.OverrideAppearanceSource)


def _gather(comp):
    """Everything the new fastener needs, captured before any other document is opened."""
    tbm = adsk.fusion.TemporaryBRepManager.get()
    bodies = []
    for b, m in _bodies_of(comp):
        native = b.nativeObject or b
        tb = tbm.copy(native)
        if m is not None:
            tbm.transform(tb, m)
        faces = []
        try:
            for i, f in enumerate(native.faces):
                a = _own_look(f, FACE_LOOK)
                if a is not None:
                    faces.append((i, a))
        except Exception:
            pass
        bodies.append({'temp': tb, 'name': native.name, 'material': native.material,
                       'appearance': _own_look(native, BODY_LOOK), 'faces': faces})
    return {'bodies': bodies, 'description': comp.description or '', 'material': comp.material}


# --- making the fastener file --------------------------------------------------------------------------------------

def _wait_upload(fut):
    t0 = time.time()
    while fut.uploadState == adsk.core.UploadStates.UploadProcessing:
        if time.time() - t0 > UPLOAD_TIMEOUT:
            raise RuntimeError('the upload to the hub took too long')
        adsk.doEvents()
        time.sleep(0.2)
    if fut.uploadState != adsk.core.UploadStates.UploadFinished:
        raise RuntimeError('the hub refused the upload')
    return fut.dataFile


def _wait_version(file_id, version):
    """Wait until the hub has finished processing `version` of the file (saving returns before it has)."""
    data = adsk.core.Application.get().data
    t0 = time.time()
    while True:
        df = data.findFileById(file_id)
        try:
            if df is not None and df.latestVersionNumber >= version and df.latestVersion.isComplete:
                return df.latestVersion
        except Exception:
            pass
        if time.time() - t0 > UPLOAD_TIMEOUT:
            raise RuntimeError('the hub took too long to process the new fastener')
        adsk.doEvents()
        time.sleep(0.3)


def _material_in(des, mat):
    if mat is None:
        return None
    try:
        m = des.materials.itemByName(mat.name)
        return m or des.materials.addByCopy(mat, mat.name)
    except Exception:
        return None


def _appearance_in(des, app):
    if app is None:
        return None
    try:
        a = des.appearances.itemByName(app.name)
        return a or des.appearances.addByCopy(app, app.name)
    except Exception:
        return None


def _make_fastener(folder, name, info):
    """Upload the donor under `name` into `folder`, fill it with the captured bodies, save. Returns the DataFile."""
    app = adsk.core.Application.get()
    home = app.activeDocument
    tmp = tempfile.mkdtemp(prefix='raise_fastener_')
    try:
        safe = re.sub(r'[<>:"/\\|?*]', '_', name).strip(' .') or 'Raised fastener'
        path = os.path.join(tmp, safe + '.f3d')
        shutil.copyfile(_donor_path(), path)
        _busy('Uploading to the hub…')
        df = _wait_upload(folder.uploadFile(path))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if df.name != name:
        try:
            df.name = name
        except Exception:
            pass
    _busy('Building the fastener…')
    doc = app.documents.open(df, True)
    try:
        des = adsk.fusion.Design.cast(doc.products.itemByProductType('DesignProductType'))
        des.designType = adsk.fusion.DesignTypes.ParametricDesignType
        root = des.rootComponent
        if not root.isLibraryItem:
            raise RuntimeError('the donor file has lost its fastener flag')
        bf = root.features.baseFeatures.add()
        bf.startEdit()
        try:
            for b in info['bodies']:
                root.bRepBodies.add(b['temp'], bf)
        finally:
            bf.finishEdit()
        bf.name = 'Raised bodies'
        new = [root.bRepBodies.item(i) for i in range(root.bRepBodies.count)]
        for nb, b in zip(new, info['bodies']):
            try:
                nb.name = b['name']
            except Exception:
                pass
            m = _material_in(des, b['material'])
            if m is not None:
                try:
                    nb.material = m
                except Exception:
                    pass
            a = _appearance_in(des, b['appearance'])
            if a is not None:
                try:
                    nb.appearance = a
                except Exception:
                    pass
            if b['faces'] and nb.faces.count == len(list(b['temp'].faces)):
                for i, fa in b['faces']:
                    a = _appearance_in(des, fa)
                    if a is not None:
                        try:
                            nb.faces.item(i).appearance = a
                        except Exception:
                            pass
        try:
            root.description = info['description']
        except Exception:
            pass
        m = _material_in(des, info['material'])
        if m is not None:
            try:
                root.material = m
            except Exception:
                pass
        _busy('Saving…')
        before = df.versionNumber
        if not doc.save('Raised as a fastener'):
            raise RuntimeError('saving the new fastener failed')
        _busy('Waiting for the hub…')
        df = _wait_version(df.id, before + 1)
    finally:
        try:
            doc.close(False)
        except Exception:
            pass
        try:
            home.activate()
        except Exception:
            pass
    return df


# --- swapping it into the assembly -----------------------------------------------------------------------------------

def _supplant():
    for k in SUPPLANT_KEYS:
        m = sys.modules.get(k)
        if m is not None and hasattr(m, 'swap_identical') and hasattr(m, 'landed_same'):
            return m
    return None


# --- getting the flips right ----------------------------------------------------------------------------------------
# The raised part has the same geometry as the old one, so after the swap nothing may move. Supplant's fix_flips
# checks that and toggles rebuilt flips until it holds.

def _items(coll):
    """Joints are a collection; assemblyConstraints is a plain vector in current Fusion. Both as a list."""
    try:
        return [coll.item(i) for i in range(coll.count)]
    except Exception:
        try:
            return list(coll)
        except Exception:
            return []


def _swap_all(token, df):
    """Replace every instance of the picked component with the new fastener. Runs inside a command (one undo)."""
    des = _design()
    occ = des.findEntityByToken(token)
    occ = occ[0] if occ else None
    if occ is None:
        raise RuntimeError('the picked component is no longer in the design')
    comp = occ.component
    sup = _supplant()
    tokens = [o.entityToken for o in _instances(comp)]
    root = des.rootComponent
    names = sup.relation_names(root) if sup is not None else set()
    swapped, skipped, problems = 0, [], []
    for t in tokens:
        found = des.findEntityByToken(t)
        o = found[0] if found else None
        if o is None:
            continue
        ctx = o.assemblyContext
        try:
            if ctx is not None and ctx.isReferencedComponent:
                skipped.append(f'{o.fullPathName}: inside a linked sub-assembly (open that assembly to swap it)')
                continue
            if ctx is None:
                new = des.rootComponent.occurrences.addByInsert(df, o.transform2, True)
            else:
                native = ctx.component.occurrences.addByInsert(df, o.nativeObject.transform2, True)
                new = native.createForAssemblyContext(ctx)
            try:
                new.isLightBulbOn = o.isLightBulbOn
            except Exception:
                pass
            try:
                if o.appearance is not None:           # colour set on this instance in the assembly
                    new.appearance = o.appearance
            except Exception:
                pass
            if sup is not None:
                before = sup.snapshot(des)
                old_tokens = sup.relation_tokens(root)
                orig_token = o.entityToken
                target = before.get(orig_token)
                expected = {t: a for t, a in before.items() if t not in (orig_token, new.entityToken)}
                centre = sup._bbox_centre(o)
                report = sup.swap_identical(o, new, des)
                note = sup.fix_flips(des, expected, new, target, old_tokens) if target else ''
                if note and sup.landed_same(des, expected, new, centre):
                    note = ''      # only spun about its own axis (free in its constraints): same place
                if note:
                    problems.append(note)
                for line in (report or '').splitlines():
                    low = line.lower()
                    if any(w in low for w in ('skip', 'fail', 'not mapped', 'could not', 'error')):
                        problems.append(line.strip())
            else:
                o.deleteMe()
                problems.append('Supplant is not loaded: joints to the old part were not carried over.')
            swapped += 1
        except Exception as e:
            _log('swap failed:\n' + traceback.format_exc())
            skipped.append(f'{o.name}: {e}')
    if sup is not None:
        sup.restore_names(root, names)
    return swapped, skipped, problems


def _folder_for_current():
    try:
        df = adsk.core.Application.get().activeDocument.dataFile
        return df.parentFolder if df is not None else None
    except Exception:
        return None


def _folder_path(folder):
    parts = []
    f = folder
    try:
        while f is not None:
            parts.append(f.name)
            f = f.parentFolder
    except Exception:
        pass
    parts.reverse()
    try:
        parts[0] = folder.parentProject.name
    except Exception:
        pass
    return ' / '.join(parts)


OLD_SUFFIX = '_OLD'


def _is_fastener_file(df):
    """Open (in the background if it isn't open already) and check the fastener flag."""
    app = adsk.core.Application.get()
    for i in range(app.documents.count):
        d = app.documents.item(i)
        try:
            if d.dataFile is not None and d.dataFile.id == df.id:
                des = adsk.fusion.Design.cast(d.products.itemByProductType('DesignProductType'))
                return bool(des and des.rootComponent.isLibraryItem)
        except Exception:
            pass
    home = app.activeDocument
    doc = None
    try:
        doc = app.documents.open(df, False)
        des = adsk.fusion.Design.cast(doc.products.itemByProductType('DesignProductType'))
        return bool(des and des.rootComponent.isLibraryItem)
    except Exception:
        return False
    finally:
        if doc is not None:
            try:
                doc.close(False)
            except Exception:
                pass
        try:
            home.activate()
        except Exception:
            pass


def _existing_fastener(folder, name, skip_ids):
    """A fastener file already in `folder` with this name (raised earlier), or None."""
    # Fetch the listing ONCE: every folder.dataFiles call asks the hub again, page by page.
    for df in folder.dataFiles.asArray():
        try:
            if df.name != name or df.fileExtension != 'f3d' or df.id in skip_ids:
                continue
        except Exception:
            continue
        _busy(f'Checking the existing "{name}"…')
        if _is_fastener_file(df):
            return df
    return None


def _own_file_ids(mode, home, comp):
    ids = set()
    try:
        if home.dataFile is not None:
            ids.add(home.dataFile.id)
    except Exception:
        pass
    try:
        d = comp.parentDesign.parentDocument
        if d.dataFile is not None:
            ids.add(d.dataFile.id)
    except Exception:
        pass
    return ids


def _rename_old(df):
    """Rename a file '<name>_OLD'. If the name is then too long, drop its last four characters first.
    Returns the new name, or None if it could not be renamed."""
    name = df.name
    if name.endswith(OLD_SUFFIX):
        return name
    for cand in (name + OLD_SUFFIX, name[:-4].rstrip() + OLD_SUFFIX):
        try:
            df.name = cand
            if df.name == cand:
                return cand
        except Exception:
            pass
    return None


def _retire_original(home, new_df, name, where, reused=False):
    """Part mode: open the new fastener, rename the original file to '<name>_OLD' and close it."""
    app = adsk.core.Application.get()
    ui = app.userInterface
    _busy('Opening the new fastener…')
    try:
        app.documents.open(new_df, True)
    except Exception as e:
        return f'Raised "{name}" as a fastener into {where}, but it could not be opened: {e}'
    msg = (f'Opened the existing fastener "{name}" from {where} instead of raising a new one.' if reused
           else f'Raised "{name}" as a fastener into {where} and opened it.')
    old = home.dataFile if home is not None else None
    if old is None:
        return msg + ' The original was never saved, so it was left open.'
    if home.isModified:
        r = ui.messageBox(f'The original part "{home.name}" has unsaved changes.\n\nSave them before it is '
                          f'renamed {OLD_SUFFIX} and closed?', PALETTE_TITLE,
                          adsk.core.MessageBoxButtonTypes.YesNoCancelButtonType,
                          adsk.core.MessageBoxIconTypes.QuestionIconType)
        if r == adsk.core.DialogResults.DialogCancel:
            return msg + ' The original was left open, unchanged.'
        if r == adsk.core.DialogResults.DialogYes:
            try:
                home.save('Saved before being replaced by its raised fastener')
            except Exception as e:
                return msg + f' Saving the original failed ({e}), so it was left open.'
    trash_note = ''
    want_trash = bool(_state.get('trash_source'))
    if want_trash:
        try:
            used = old.hasParentReferences
        except Exception:
            used = True
        if used:
            want_trash = False
            trash_note = ' It is used by other designs, so it could not be moved to the trash; it was renamed instead.'
    new_name = _rename_old(old)
    renamed = new_name is not None
    try:
        home.close(False)
    except Exception:
        return msg + (f' The original was renamed "{new_name}"' if renamed else ' The original could not be renamed') + \
            ' but could not be closed.'
    if want_trash:
        try:
            if old.deleteMe():
                return msg + (f' The original was renamed "{new_name}", closed' if renamed else ' The original was closed') + \
                    ' and moved to the trash.'
            trash_note = ' Fusion would not move it to the trash.'
        except Exception as e:
            trash_note = f' Fusion would not move it to the trash ({e}).'
    if not renamed:
        return msg + f' The original was closed, but could not be renamed {OLD_SUFFIX} (is it open elsewhere?).' + trash_note
    return msg + f' The original was renamed "{new_name}" and closed.' + trash_note


def _raise():
    app = adsk.core.Application.get()
    ui = app.userInterface
    _detect()
    comp = _source_component()
    if comp is None:
        _note('Pick the component to raise first.' if _state['mode'] == 'assembly' else 'Nothing to raise.', 'need')
        return
    # The old part's own file, noted now: opening the new fastener later makes Fusion re-activate this document,
    # and that resets the picked occurrence.
    orig_df_id = None
    try:
        src_doc = comp.parentDesign.parentDocument
        if src_doc.dataFile is not None and src_doc != app.activeDocument:
            orig_df_id = src_doc.dataFile.id
    except Exception:
        pass
    folder = None
    if _state['folder_id']:
        try:
            folder = app.data.findFolderById(_state['folder_id'])
        except Exception:
            folder = None
        if folder is None:                     # remembered folder deleted, or in another hub
            _state['folder_id'] = None
            _state['folder_path'] = ''
    if folder is None:
        cur = _folder_for_current()
        if cur is None:
            _note('Choose a folder for the new fastener (this design has not been saved, so there is no current '
                  'folder to offer).', 'need')
            return
        r = ui.messageBox(f'No folder chosen for the new fastener.\n\nUse the current folder?\n{_folder_path(cur)}',
                          PALETTE_TITLE, adsk.core.MessageBoxButtonTypes.YesNoButtonType,
                          adsk.core.MessageBoxIconTypes.QuestionIconType)
        if r != adsk.core.DialogResults.DialogYes:
            _note('Choose a folder for the new fastener.', 'need')
            return
        folder = cur
        _set_folder(cur)
    name = _source_name()
    mode = _state['mode']
    home = app.activeDocument
    token = _state['occ'].entityToken if mode == 'assembly' else None
    if mode == 'assembly' and (app.activeDocument.dataFile is None):
        _note('Save the assembly first: Fusion can only insert hub files into a saved design.', 'need')
        return
    if mode != 'assembly' and home.dataFile is None:
        _note('Save this part first: the fastener takes its name (and part number) from the saved file.', 'need')
        return
    reused = False
    try:
        _stop_pick(push=False)
        df = _existing_fastener(folder, name, _own_file_ids(mode, home, comp))
        if df is not None:
            what = ('swap this component for it' if mode == 'assembly'
                    else f'open it and retire this part as {OLD_SUFFIX}')
            r = ui.messageBox(f'"{name}" is already a fastener in\n{_folder_path(folder)}\n(raised earlier?).\n\n'
                              f'Yes: use that one ({what}).\nNo: raise a new one anyway.\nCancel: do nothing.',
                              PALETTE_TITLE, adsk.core.MessageBoxButtonTypes.YesNoCancelButtonType,
                              adsk.core.MessageBoxIconTypes.QuestionIconType)
            if r == adsk.core.DialogResults.DialogCancel:
                _note('Nothing was changed.', '')
                return
            if r == adsk.core.DialogResults.DialogYes:
                reused = True
            else:
                df = None
        if df is None:
            _busy('Collecting the bodies…')
            info = _gather(comp)
            if not info['bodies']:
                _note('That component has no bodies to raise.', 'bad')
                return
            df = _make_fastener(folder, name, info)
    except Exception as e:
        _log('raise failed:\n' + traceback.format_exc())
        _note(f'Could not raise it: {e}', 'bad')
        return
    finally:
        _state['busy'] = ''
    where = _folder_path(folder)
    if mode != 'assembly':
        try:
            msg = _retire_original(home, df, name, where, reused)
        finally:
            _state['busy'] = ''
        _note(msg, 'ok')
        return
    _busy('Swapping it into the assembly…')

    def swap():
        try:
            swapped, skipped, problems = _swap_all(token, df)
            lead = (f'Swapped in the existing fastener "{name}" from {where}' if reused
                    else f'Raised "{name}" as a fastener into {where} and swapped it in')
            msg = f'{lead}: {swapped} instance{"" if swapped == 1 else "s"} in this assembly.'
            kind = 'ok'
            if skipped:
                msg += ' Not swapped: ' + '; '.join(skipped) + '.'
                kind = 'need'
            if problems:
                msg += ' Check: ' + '; '.join(dict.fromkeys(problems)) + '.'
                kind = 'need'
            _state['occ'] = None
            if not orig_df_id:
                msg += ' (The part existed only inside this assembly, so there was no file to rename.)'
            elif swapped:
                old = app.data.findFileById(orig_df_id)
                new_name = _rename_old(old) if old is not None else None
                if new_name:
                    msg += f' The old part file was renamed "{new_name}".'
                else:
                    msg += f' The old part file could not be renamed {OLD_SUFFIX}.'
                    kind = 'need'
            _note(msg, kind)
        except Exception as e:
            _log('swap failed:\n' + traceback.format_exc())
            _note(f'The fastener was made in {where}, but swapping it in failed: {e}', 'bad')
        finally:
            _state['busy'] = ''
            _push()

    _run_as_command(swap)


# --- picking (assembly mode) -------------------------------------------------------------------------------------------

def _occ_of(entity):
    occ = adsk.fusion.Occurrence.cast(entity)
    if occ is not None:
        return occ
    try:
        return entity.assemblyContext
    except Exception:
        return None


class _SelHandler(adsk.core.ActiveSelectionEventHandler):
    def notify(self, args):
        if not _state['picking'] or _sel['busy']:
            return
        try:
            for s in args.currentSelection:
                occ = _occ_of(s.entity)
                if occ is not None:
                    _state['occ'] = occ
                    _state['note'] = ''
                    _stop_pick(push=False)
                    break
            _sel['busy'] = True
            try:
                adsk.core.Application.get().userInterface.activeSelections.clear()
            finally:
                _sel['busy'] = False
            _push()
        except Exception:
            _log('pick failed:\n' + traceback.format_exc())


def _run_pick():
    ui = adsk.core.Application.get().userInterface
    if _sel['handler'] is None:
        h = _SelHandler()
        ui.activeSelectionChanged.add(h)
        _sel['handler'] = h
        _retained.append(h)
    _sel['busy'] = True
    try:
        ui.activeSelections.clear()
    except Exception:
        pass
    _sel['busy'] = False
    _state['picking'] = True
    _push()


def _stop_pick(push=True):
    _state['picking'] = False
    h = _sel['handler']
    if h is not None:
        try:
            adsk.core.Application.get().userInterface.activeSelectionChanged.remove(h)
        except Exception:
            pass
        _sel['handler'] = None
    if push:
        _push()


# --- hub browser ----------------------------------------------------------------------------------------------------

def _browse(fid):
    app = adsk.core.Application.get()
    items = []
    if not fid:
        projs = app.data.dataProjects
        for i in range(projs.count):
            p = projs.item(i)
            items.append({'k': 'project', 'id': p.rootFolder.id, 'name': p.name})
        items.sort(key=lambda x: x['name'].lower())
        path = app.data.activeHub.name
    else:
        f = app.data.findFolderById(fid)
        if f is None:
            return _browse('')
        for x in f.dataFolders.asArray():
            items.append({'k': 'folder', 'id': x.id, 'name': x.name})
        items.sort(key=lambda x: x['name'].lower())
        if _state['browse_for'] == 'file':
            files = []
            for x in f.dataFiles.asArray():
                if x.fileExtension == 'f3d':
                    files.append({'k': 'file', 'id': x.id, 'name': x.name})
            items += sorted(files, key=lambda x: x['name'].lower())
        path = _folder_path(f)
    up = ''
    if fid:
        try:
            f = app.data.findFolderById(fid)
            up = f.parentFolder.id if f.parentFolder is not None else ''
        except Exception:
            up = ''
    _state['browse_id'] = fid
    _state['browse_items'] = items
    _state['browse_path'] = path
    _state['browse_up'] = up


def _open_file(fid):
    app = adsk.core.Application.get()
    df = app.data.findFileById(fid)
    if df is None:
        _note('That file is no longer there.', 'bad')
        return
    _busy(f'Opening {df.name}…')
    try:
        app.documents.open(df, True)
    finally:
        _state['busy'] = ''
    _state['browse_for'] = None
    _detect()
    if _state['mode'] == 'assembly':
        _note('That is an assembly: pick the component to raise in it.', 'need')
    else:
        _note('', '')


# --- palette ---------------------------------------------------------------------------------------------------------

def _busy(msg):
    _state['busy'] = msg
    _push()
    adsk.doEvents()


def _note(msg, kind=''):
    _state['note'] = msg
    _state['note_kind'] = kind
    _push()


def _view():
    _detect()
    v = {k: _state.get(k) for k in ('mode', 'picking', 'folder_path', 'browse_for', 'browse_id', 'browse_items',
                                     'browse_path', 'busy', 'note', 'note_kind')}
    v['folder_set'] = bool(_state['folder_id'])
    v['trash_source'] = bool(_state.get('trash_source'))
    v['browse_up'] = _state.get('browse_up', '')
    src = None
    comp = _source_component()
    if comp is not None:
        try:
            n = len(_bodies_of(comp))
            src = {'name': _source_name(), 'bodies': n}
            if _state['mode'] == 'assembly':
                src['instances'] = len(_instances(comp))
                src['path'] = _state['occ'].fullPathName
        except Exception:
            src = None
    v['source'] = src
    try:
        cur = _folder_for_current()
        v['current_folder'] = _folder_path(cur) if cur else ''
    except Exception:
        v['current_folder'] = ''
    v['has_supplant'] = _supplant() is not None
    return v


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


def _push():
    try:
        _send('state', _view())
    except Exception:
        _log('push failed:\n' + traceback.format_exc())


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
            elif _state['busy']:
                return
            elif action == 'pick':
                if _state['picking']:
                    _stop_pick()
                else:
                    _run_pick()
            elif action == 'stoppick':
                _stop_pick()
            elif action == 'clearpick':
                _state['occ'] = None
                _push()
            elif action == 'browse':
                _state['browse_for'] = data.get('for') or _state['browse_for'] or 'folder'
                _browse(data.get('id') or '')
                _push()
            elif action == 'closebrowse':
                _state['browse_for'] = None
                _push()
            elif action == 'choosefolder':
                f = adsk.core.Application.get().data.findFolderById(data)
                if f is not None:
                    _set_folder(f)
                _state['browse_for'] = None
                _note('', '')
            elif action == 'usecurrent':
                f = _folder_for_current()
                if f is not None:
                    _set_folder(f)
                _note('', '')
            elif action == 'openfile':
                _open_file(data)
                _push()
            elif action == 'refresh':
                _push()
            elif action == 'trash':
                _state['trash_source'] = bool(data.get('on')) if isinstance(data, dict) else False
                _save_prefs()
                _push()
            elif action == 'raise':
                _raise()
                _push()
            elif action == 'close':
                if _palette is not None:
                    _palette.isVisible = False
                _on_closed()
        except Exception as e:
            _state['busy'] = ''
            _log('palette action failed:\n' + traceback.format_exc())
            _note(f'Something went wrong: {e}', 'bad')


def _on_closed():
    _stop_pick(push=False)
    _state['occ'] = None
    _state['browse_for'] = None
    _state['note'] = ''


class _ClosedHandler(adsk.core.UserInterfaceGeneralEventHandler):
    def notify(self, args):
        global _palette
        _palette = None
        _on_closed()


class _DocHandler(adsk.core.DocumentEventHandler):
    """Another document came to the front: re-read the mode."""
    def notify(self, args):
        try:
            if _palette is not None and _palette.isVisible and not _state['busy']:
                _state['occ'] = None
                _stop_pick(push=False)
                _push()
        except Exception:
            pass


def _open_palette():
    global _palette, _ph
    app = adsk.core.Application.get()
    if not _run_pending:
        _state['busy'] = ''                    # nothing is actually running: never come back stuck
    ui = app.userInterface
    _palette = ui.palettes.itemById(PALETTE_ID)
    if _palette is None:
        url = pathlib.Path(os.path.join(_res_folder(), 'index.html')).as_uri()
        _palette = ui.palettes.add(PALETTE_ID, PALETTE_TITLE, url, True, True, True, 380, 520, True)
        _palette.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateFloating
        _ph = None
    else:
        _palette.isVisible = True
    if _ph is None:
        _ph = _HTMLHandler()
        _palette.incomingFromHTML.add(_ph)
        _retained.append(_ph)
        ch = _ClosedHandler()
        _palette.closed.add(ch)
        _retained.append(ch)
    if _sel['doc_handler'] is None:
        dh = _DocHandler()
        app.documentActivated.add(dh)
        _sel['doc_handler'] = dh
        _retained.append(dh)
    _push()


# --- commands -------------------------------------------------------------------------------------------------------

class _RunCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        cmd = args.command
        cmd.isAutoExecute = True
        h = _RunExecute()
        cmd.execute.add(h)
        _retained.append(h)


class _RunExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        fn = _run_pending.pop('fn', None)
        if fn is not None:
            fn()


def _run_as_command(fn):
    """Run fn inside a dialog-less command, so the whole swap is one undo step."""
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
        cd = ui.commandDefinitions.addButtonDefinition(COMMAND_RUN_ID, PALETTE_TITLE, 'Swap in the raised fastener')
        _run_handler = _RunCreated()
        cd.commandCreated.add(_run_handler)
        _retained.append(_run_handler)
    _run_pending['fn'] = fn
    cd.execute()


class _CmdCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        try:
            # Whatever component is selected when the button is pressed is the one to raise.
            ui = adsk.core.Application.get().userInterface
            _state['occ'] = None
            for i in range(ui.activeSelections.count):
                occ = _occ_of(ui.activeSelections.item(i).entity)
                if occ is not None:
                    _state['occ'] = occ
                    break
            h = _CmdExecute()
            args.command.execute.add(h)
            _retained.append(h)
        except Exception:
            _log(traceback.format_exc())


class _CmdExecute(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            _open_palette()
        except Exception:
            adsk.core.Application.get().userInterface.messageBox(traceback.format_exc(), PALETTE_TITLE)


def register(ui, handlers):
    _load_folder()
    cd = ui.commandDefinitions.itemById(COMMAND_ID)
    if cd is None:
        cd = ui.commandDefinitions.addButtonDefinition(
            COMMAND_ID, PALETTE_TITLE,
            'Turn your own part into a Fusion fastener: it goes in the Fasteners folder of every assembly it is '
            'used in. In an assembly, the picked component is swapped for it everywhere, joints and all.',
            _res_folder())
    h = _CmdCreated()
    cd.commandCreated.add(h)
    handlers.append(h)
    _retained.append(h)
    ws = ui.workspaces.itemById('FusionSolidEnvironment')
    panel = (ws.toolbarPanels.itemById(PANEL_ID) if ws else None) or ui.allToolbarPanels.itemById(PANEL_ID)
    if panel is None:
        _log('Insert panel not found')
        return
    ctrl = panel.controls.itemById(COMMAND_ID)
    if ctrl is None:
        anchor = panel.controls.itemById(ANCHOR_ID)
        ctrl = panel.controls.addCommand(cd, ANCHOR_ID, False) if anchor else panel.controls.addCommand(cd)
    ctrl.isVisible = True


def unregister(ui):
    global _palette, _ph, _run_handler
    try:
        _stop_pick(push=False)
    except Exception:
        pass
    if _sel['doc_handler'] is not None:
        try:
            adsk.core.Application.get().documentActivated.remove(_sel['doc_handler'])
        except Exception:
            pass
        _sel['doc_handler'] = None
    try:
        ws = ui.workspaces.itemById('FusionSolidEnvironment')
        panel = (ws.toolbarPanels.itemById(PANEL_ID) if ws else None) or ui.allToolbarPanels.itemById(PANEL_ID)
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
        p = ui.palettes.itemById(PALETTE_ID)
        if p:
            p.deleteMe()
    except Exception:
        pass
    _palette = None
    _ph = None
    _run_handler = None
