"""Athanor auto-update.

On every Fusion start, a background thread asks GitHub for the newest version tag of the public
Danecca-Ltd/Athanor repository. If it is newer than the running version, it downloads that tag,
installs the new Athanor.bundle over this one, and tells the user to restart Fusion.

- Runs in a background thread, so Fusion's start-up is never held up; any failure is only logged.
- The new bundle is staged beside this one first and swapped in with renames, so an interrupted
  download or copy leaves the working install untouched.
- Never updates a development copy: a bundle inside a git working copy, or one containing a file
  named NO_AUTOUPDATE, is left alone.

Release = push a tag vX.Y.Z to the repository (the version files must match it).
"""

import json
import os
import re
import shutil
import ssl
import tempfile
import threading
import traceback
import urllib.request
import zipfile

import adsk.core

OWNER = 'Danecca-Ltd'
REPO = 'Athanor'
EVENT_ID = 'AthanorUpdateInstalled'
TIMEOUT = 20

_state = {'version': '', 'bundle': '', 'log': None, 'event': None, 'handler': None, 'thread': None}


def _log(msg):
    try:
        if _state['log']:
            _state['log']('Update: ' + msg)
    except Exception:
        pass


def _parse(v):
    out = []
    for p in v.lstrip('v').split('.'):
        try:
            out.append(int(p))
        except ValueError:
            out.append(0)
    return tuple(out)


def _ssl_ctx():
    ctx = ssl.create_default_context()
    try:
        import certifi                      # present in some Fusion Python builds; covers a stale system store
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    return ctx


def _get(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Athanor-Fusion-Add-in',
                                               'Accept': 'application/vnd.github+json'})
    return urllib.request.urlopen(req, timeout=TIMEOUT, context=_ssl_ctx())


def latest_tag():
    """(version, tag) of the highest vX.Y.Z tag on GitHub."""
    with _get(f'https://api.github.com/repos/{OWNER}/{REPO}/tags?per_page=100') as r:
        tags = json.loads(r.read().decode('utf-8'))
    names = [t.get('name', '') for t in tags if re.match(r'^v?\d+\.\d+\.\d+$', t.get('name', ''))]
    if not names:
        return None, None
    best = max(names, key=_parse)
    return best.lstrip('v'), best


def _is_dev_copy(bundle):
    if os.path.exists(os.path.join(bundle, 'NO_AUTOUPDATE')):
        return True
    # The bundle itself or the repository folder holding it (not further up: a home-folder dotfiles repo must not
    # switch updates off).
    return any(os.path.exists(os.path.join(d, '.git')) for d in (bundle, os.path.dirname(bundle)))


def install(tag, bundle):
    """Download tag's Athanor.bundle and swap it in for `bundle`."""
    tmp = tempfile.mkdtemp(prefix='athanor_update_')
    try:
        zpath = os.path.join(tmp, 'update.zip')
        with _get(f'https://api.github.com/repos/{OWNER}/{REPO}/zipball/{tag}') as r, open(zpath, 'wb') as f:
            shutil.copyfileobj(r, f)
        name = os.path.basename(bundle.rstrip('/\\'))           # Athanor.bundle
        out = os.path.join(tmp, 'x')
        with zipfile.ZipFile(zpath) as zf:
            names = zf.namelist()
            if not names:
                raise RuntimeError('the download is empty')
            prefix = names[0].split('/')[0] + '/' + name + '/'  # GitHub zips have one root folder
            members = [m for m in zf.infolist() if m.filename.startswith(prefix) and '__pycache__' not in m.filename]
            if not members:
                raise RuntimeError(f'{name} is not in the download')
            for m in members:
                zf.extract(m, out)
        new = os.path.join(out, prefix.rstrip('/'))
        if not os.path.isfile(os.path.join(new, 'Contents', 'Athanor.py')):
            raise RuntimeError('the downloaded bundle is incomplete')

        staging, backup = bundle + '.new', bundle + '.old'
        for left in (staging, backup):
            if os.path.isdir(left):
                shutil.rmtree(left, ignore_errors=True)
        shutil.copytree(new, staging)                           # slow part: the live install is untouched
        os.replace(bundle, backup)
        try:
            os.replace(staging, bundle)
        except Exception:
            if not os.path.isdir(bundle) and os.path.isdir(backup):
                os.replace(backup, bundle)
            raise
        shutil.rmtree(backup, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _worker():
    try:
        bundle = _state['bundle']
        if _is_dev_copy(bundle):
            _log('development copy, not checking for updates')
            return
        version, tag = latest_tag()
        if not tag:
            return
        if _parse(version) <= _parse(_state['version']):
            _log(f'up to date (v{_state["version"]})')
            return
        _log(f'installing v{version} over v{_state["version"]}')
        install(tag, bundle)
        _log(f'v{version} installed')
        adsk.core.Application.get().fireCustomEvent(EVENT_ID, json.dumps({'version': version}))
    except Exception:
        _log('check failed (will try again next start):\n' + traceback.format_exc())


class _Installed(adsk.core.CustomEventHandler):
    def notify(self, args):
        try:
            v = json.loads(args.additionalInfo or '{}').get('version', '')
            adsk.core.Application.get().userInterface.messageBox(
                f'An update for Athanor (v{v}) has been installed.\n\nRestart Fusion to pick it up.',
                'Athanor')
        except Exception:
            pass


def start(version, contents_dir, log=None):
    """Called from Athanor.run(): check for an update in the background."""
    _state['version'] = version
    _state['bundle'] = os.path.dirname(os.path.abspath(contents_dir))
    _state['log'] = log
    app = adsk.core.Application.get()
    try:
        app.unregisterCustomEvent(EVENT_ID)
    except Exception:
        pass
    ev = app.registerCustomEvent(EVENT_ID)
    h = _Installed()
    ev.add(h)
    _state['event'], _state['handler'] = ev, h
    t = threading.Thread(target=_worker, name='AthanorUpdate', daemon=True)
    _state['thread'] = t
    t.start()


def stop():
    try:
        if _state['event'] is not None and _state['handler'] is not None:
            _state['event'].remove(_state['handler'])
        adsk.core.Application.get().unregisterCustomEvent(EVENT_ID)
    except Exception:
        pass
    _state['event'] = _state['handler'] = None
