"""Athanor - a Fusion add-in toolkit.

Six tools, loaded from sub-folders of this add-in:

- Petrify      (Solid > Modify): turn an assembly into one solid body with the same mass.
- Say Mass     (Solid > Modify): give bodies a target mass by tuning material density.
- Supplant     (Solid > Assemble): replace a component and carry its joints over.
- Proliferate  (Solid > Assemble): duplicate a component at matching joints or constraints.
- Groma        (Solid > Construct): construction planes, axes and points the Creo way.
- Raise As Fastener (Insert): turn your own part into a Fusion fastener.

Athanor updates itself: see updater.py.
"""

import adsk.core
import adsk.fusion
import importlib
import importlib.util
import os
import sys
import traceback

ATHANOR_VERSION = '1.3.0'

_CONTENTS = os.path.dirname(os.path.abspath(__file__))

# Each tool lives in its own module, loaded under a unique sys.modules key.
_PETRIFY_KEY = 'athanor_petrify_core'
_SUPPLANT_KEY = 'athanor_supplant_core'
_PROLIFERATE_KEY = 'athanor_proliferate_cmd'
_GROMA_KEY = 'athanor_groma_core'
_RAISE_KEY = 'athanor_raise_core'
_UPDATER_KEY = 'athanor_updater'

handlers = []


def _log(msg):
    try:
        adsk.core.Application.get().log(f'[Athanor] {msg}')
    except Exception:
        pass


def _load_sub(key, rel):
    """Load (or reload, on add-in restart) a tool module from Contents/<rel>."""
    path = os.path.join(_CONTENTS, rel)
    mod = sys.modules.get(key)
    if mod is None:
        spec = importlib.util.spec_from_file_location(key, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        spec.loader.exec_module(mod)
    else:
        importlib.reload(mod)
    return mod


def _assemble_panel(ui):
    """Solid > Assemble panel; its ID differs between Fusion versions."""
    workspace = ui.workspaces.itemById('FusionSolidEnvironment')
    if not workspace:
        return None
    return (workspace.toolbarPanels.itemById('SolidAssemblePanel') or
            ui.allToolbarPanels.itemById('SolidAssemblePanel') or
            workspace.toolbarPanels.itemById('AssemblePanel') or
            ui.allToolbarPanels.itemById('AssemblePanel'))


def run(context):
    ui = None
    try:
        app = adsk.core.Application.get()
        ui = app.userInterface

        # Petrify and Say Mass (Solid > Modify panel)
        try:
            _load_sub(_PETRIFY_KEY, os.path.join('petrify', 'petrify_core.py')).register(ui, handlers)
        except Exception:
            _log('Petrify failed to load:\n' + traceback.format_exc())

        panel = _assemble_panel(ui)
        if not panel:
            _log('Assemble panel not found; Supplant and Proliferate not added')

        # Supplant (Solid > Assemble panel)
        try:
            supplant = _load_sub(_SUPPLANT_KEY, os.path.join('supplant', 'supplant_core.py'))
            if panel:
                supplant.register(ui, panel, handlers)
        except Exception:
            _log('Supplant failed to load:\n' + traceback.format_exc())

        # Proliferate (Solid > Assemble panel)
        try:
            proliferate = _load_sub(_PROLIFERATE_KEY, os.path.join('proliferate', 'proliferate_cmd.py'))
            if panel:
                proliferate.register(ui, panel, handlers)
        except Exception:
            _log('Proliferate failed to load:\n' + traceback.format_exc())

        # Groma (Solid > Construct panel; it finds the panel itself)
        try:
            _load_sub(_GROMA_KEY, os.path.join('groma', 'groma_core.py')).register(ui, handlers)
        except Exception:
            _log('Groma failed to load:\n' + traceback.format_exc())

        # Raise As Fastener (Insert panel; it finds the panel itself). Uses Supplant to swap instances.
        try:
            _load_sub(_RAISE_KEY, os.path.join('raise_fastener', 'raise_core.py')).register(ui, handlers)
        except Exception:
            _log('Raise As Fastener failed to load:\n' + traceback.format_exc())

        _log(f'v{ATHANOR_VERSION} loaded')

        # Check GitHub for a newer Athanor in the background; installs it and asks for a restart.
        try:
            _load_sub(_UPDATER_KEY, 'updater.py').start(ATHANOR_VERSION, _CONTENTS, _log)
        except Exception:
            _log('Updater failed to start:\n' + traceback.format_exc())
    except Exception:
        if ui:
            ui.messageBox('Athanor could not start:\n{}'.format(traceback.format_exc()), 'Athanor')


def stop(context):
    try:
        ui = adsk.core.Application.get().userInterface

        petrify = sys.modules.get(_PETRIFY_KEY)
        if petrify:
            try:
                petrify.unregister(ui)
            except Exception:
                pass

        for key in (_GROMA_KEY, _RAISE_KEY):
            mod = sys.modules.get(key)
            if mod:
                try:
                    mod.unregister(ui)
                except Exception:
                    pass

        upd = sys.modules.get(_UPDATER_KEY)
        if upd:
            try:
                upd.stop()
            except Exception:
                pass

        panel = _assemble_panel(ui)
        for key in (_SUPPLANT_KEY, _PROLIFERATE_KEY):
            mod = sys.modules.get(key)
            if mod and panel:
                try:
                    mod.unregister(ui, panel)
                except Exception:
                    pass

        handlers.clear()
    except Exception:
        pass
