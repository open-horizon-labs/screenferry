"""Route explicitly chosen windows to one dedicated tablet output."""

from dataclasses import replace
import re
import subprocess
import time

from spatial_workspace import CompositorBusy, _Hyprland, _app_icon, _app_target, _applications, _label, _launch_detached, _quote


def _local(name):
    return name != 'FALLBACK' and not name.startswith(('SCREENFERRY-', 'DAYLIGHT-'))


def _windows(hypr):
    # Placement includes covered windows. A fullscreen sibling disappearing
    # must not turn an old client into a candidate for a new launch.
    try:
        return hypr.windows(relations=False, placement=True)
    except RuntimeError as exc:
        if not isinstance(exc, CompositorBusy) and not isinstance(exc.__cause__, (OSError, ValueError)):
            raise
        time.sleep(.05)
        return hypr.windows(relations=False, placement=True)


def choices():
    """Running windows in focus order, then installed desktop entries. No GTK import."""
    return _choices(_windows(_Hyprland('')), _applications())


def _choices(windows, catalog, owned=()):
    by_class = {key.removesuffix('.desktop').casefold(): app for key, app in catalog.items()}
    for app in catalog.values():
        if startup := app.get_startup_wm_class():
            by_class.setdefault(startup.casefold(), app)
    rows = []
    for w in sorted(windows.values(), key=lambda w: w.rank):
        if w.key not in owned and (not w.main or not _local(w.output)):
            continue
        app = by_class.get(w.name.casefold())
        label = _label(app.get_display_name()) if app else w.name
        workspace = w.workspace.removeprefix('name:')
        detail = w.title if w.key in owned else f'{w.title} · Workspace {workspace}'
        rows.append(('window:' + w.key, label, detail, app.get_icon() if app else None))
    rows.extend(('app:' + key, _label(app.get_display_name()), 'New window', app.get_icon())
                for key, app in sorted(catalog.items(), key=lambda item: item[1].get_display_name().casefold()))
    return rows


def _place(hypr, w, output, workspace, single):
    # _window checks stableId, address and source monitor in this same Lua
    # invocation. Move first: if anything later fails close() can find it.
    code = _app_target(output) + f'''
assert(target.active_workspace.addressable_name=={_quote(workspace)})
if w.monitor.name~=target.name then
    hl.dispatch(d.move({{window=w,monitor=target.name,follow=false}}))
    assert(w.monitor and w.monitor.name==target.name)
end
hl.dispatch(d.fullscreen_state({{window=w,internal=0,client=0,layout_aware=false}}))
if w.floating then hl.dispatch(d.float({{window=w,action="off"}})) end
'''
    if single:
        code += 'hl.dispatch(d.fullscreen_state({window=w,internal=2,client=0,layout_aware=false}))'
    try:
        hypr._window(w, code)
    except CompositorBusy:
        # Only a full listen queue guarantees no dispatcher ran.
        time.sleep(.05)
        hypr._window(w, code)


class TabletApps:
    def __init__(self, output: str, tokens: list[str]):
        self.output = output
        self._tokens = tokens
        self._hypr = _Hyprland(output)
        self._homes = {}
        self._prompts = {}
        self._parked = False

    def _screen(self):
        m = next((m for m in self._hypr.monitors if m['name'] == self.output), None)
        if not m or m.get('specialWorkspace', {}).get('name'):
            raise RuntimeError('The tablet workspace is no longer visible.')
        return m['id'], m['activeWorkspace']['address']

    def _landing(self):
        # restore() uses primary as its fallback if a home monitor disappears.
        # Never point it back at the output that is about to be removed.
        screens = [m for m in self._hypr.monitors if m['name'] != self.output and _local(m['name'])
                   and re.fullmatch(r'[A-Za-z0-9_.:-]+', m['name'])]
        if not screens:
            raise RuntimeError('No desktop display is available to return the apps to.')
        return min(screens, key=lambda m: (m['name'].startswith('HEADLESS-'), not m['focused']))

    def _launch(self, key, app, deadline):
        aliases = {key.removesuffix('.desktop').casefold()}
        if startup := app.get_startup_wm_class():
            aliases.add(startup.casefold())
        landing = self._landing()
        if not landing['focused']:
            self._hypr._eval(f'hl.dispatch(hl.dsp.focus({{monitor={_quote(landing["name"])}}}))')
        before = self._hypr.client_ids
        if time.monotonic() < deadline:
            try:
                _launch_detached(key)
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(f'Could not start {app.get_display_name()}.') from exc
            while time.monotonic() < deadline:
                windows = _windows(self._hypr)
                matches = [w for w in windows.values() if w.key not in before and w.main
                           and w.name.casefold() in aliases and (_local(w.output) or w.output == self.output)]
                if len(matches) == 1:
                    return matches[0].key, windows
                if matches:
                    break
                if self._homes or self._parked:
                    self.tick(windows)
                time.sleep(.05)
        # A successful GIO launch may merely refocus an existing window. Do
        # not take it, a different new window, or guess between siblings.
        raise RuntimeError(f'Could not identify a new {app.get_display_name()} window. Choose an open window instead.')

    def start(self, *, pick_apps=False):
        windows = _windows(self._hypr)
        self._target = self._screen()
        if any(w.output == self.output for w in windows.values()):
            raise RuntimeError('The tablet display already contains other windows.')
        if pick_apps:
            if self._tokens:
                raise RuntimeError('Cannot choose apps on both the host and the tablet.')
            self._parked = True
        elif not self._tokens or len(set(self._tokens)) != len(self._tokens):
            raise RuntimeError('Choose one or more distinct windows or apps.')
        catalog = _applications() if any(t.startswith('app:') for t in self._tokens) else {}
        selected = []
        launches = []
        for token in self._tokens:
            kind, _, key = token.partition(':')
            w = windows.get(key)
            if kind == 'window' and w and w.main and _local(w.output):
                selected.append(key)
            elif kind == 'app' and key in catalog:
                launches.append(key)
            else:
                raise RuntimeError('A selected window or application is no longer available.')

        # Resolve every launch before moving anything. Each has a fresh
        # inventory; app activation cannot consume another app's reservation.
        deadline = time.monotonic() + 10
        for key in launches:
            new, windows = self._launch(key, catalog[key], deadline)
            selected.append(new)
        landing = self._landing()
        self._before = self._hypr.client_ids
        if self._screen() != self._target or any(w.output == self.output and w.key not in selected
                                                 for w in windows.values()):
            raise RuntimeError('The tablet workspace changed during launch.')
        try:
            for key in selected:
                w = windows.get(key)
                if not w or not w.main or not (_local(w.output) or w.output == self.output):
                    raise RuntimeError('A selected window moved or closed during launch.')
                home = w
                if w.output == self.output:
                    home = replace(w, output=landing['name'], workspace=landing['activeWorkspace']['address'], at=None)
                self._homes[key] = home
                _place(self._hypr, w, self.output, self._target[1], len(selected) == 1)
            self.tick()
            if len(self._homes) != len(selected):
                raise RuntimeError('A selected window moved or closed during launch.')
        except RuntimeError:
            self.close()
            raise

    @property
    def empty(self):
        return not self._homes

    def is_last(self, key):
        return len(self._homes) == 1 and key in self._homes

    def catalog(self):
        rows = _choices(_windows(self._hypr), _applications(), self._homes)
        result = {'here': [], 'windows': [], 'apps': []}
        for token, name, detail, icon in rows:
            kind, key = token.split(':', 1)
            group = 'apps' if kind == 'app' else 'here' if key in self._homes else 'windows'
            row = dict(id=key, name=name, detail=detail)
            if icon and (png := _app_icon(icon)):
                row['icon'] = png
            result[group].append(row)
        for group in result.values():
            seen = {}
            for row in group:
                label = row['name'], row['detail']
                if label in seen:
                    # Titles are only labels, never selectors.
                    for item in (seen[label], row):
                        item['detail'] = f'{label[1]} · {item["id"]}'
                seen[label] = row
        return result

    def bring(self, key, launch=False):
        windows = _windows(self._hypr)
        if launch:
            app = _applications().get(key)
            if not app:
                raise RuntimeError('That application is no longer available.')
            key, windows = self._launch(key, app, time.monotonic() + 10)
        w = windows.get(key)
        if (not w or not w.main or key in self._homes or self._screen() != self._target
                or not (_local(w.output) or (launch and w.output == self.output))):
            raise RuntimeError('That window moved or closed. Choose another window.')
        home = w
        if w.output == self.output:
            landing = self._landing()
            home = replace(w, output=landing['name'], workspace=landing['activeWorkspace']['address'], at=None)
        self._homes[key] = home
        try:
            _place(self._hypr, w, self.output, self._target[1], len(self._homes) == 1)
            self.tick()
            if key not in self._homes:
                raise RuntimeError('That window closed while moving.')
        except RuntimeError:
            self._return({key: home})
            raise
        self._parked = False

    def put(self, key):
        if key not in self._homes:
            raise RuntimeError('That window is no longer on the tablet.')
        windows = _windows(self._hypr)
        if self._screen() != self._target or key not in windows or windows[key].output != self.output:
            raise RuntimeError('That window moved or closed.')
        home = self._homes[key]
        pending = {key: home}
        for w in windows.values():
            if w.output != self.output or w.key in self._homes or w.name != windows[key].name:
                continue
            if any(windows[k].name == w.name for k in self._homes if k != key and k in windows):
                raise RuntimeError('Close the extra dialog before putting this window away.')
            pending[w.key] = self._prompts.get(w.key) or replace(
                w, output=home.output, workspace=home.workspace, at=None)
            self._prompts[w.key] = pending[w.key]
        self._return(pending)
        self._parked = not self._homes
        self.tick()

    def tick(self, windows=None):
        if windows is None:
            windows = _windows(self._hypr)
        screen = self._screen()
        if screen != self._target:
            # Omarchy may renumber a live workspace after monitor hotplug.
            # A new number alone is safe only if the output and every
            # selected window still identify that same visible selection.
            if (not self._homes or screen[0] != self._target[0] or not screen[1].isdecimal() or not self._target[1].isdecimal()
                    or any(key not in windows or windows[key].output != self.output
                           or windows[key].workspace != screen[1] for key in self._homes)):
                raise RuntimeError('The tablet switched workspaces.')
            self._target = screen
        for key in list(self._homes):
            w = windows.get(key)
            if not w and key in self._hypr.client_ids:
                raise RuntimeError('A selected window can no longer be managed.')
            if not w or w.output != self.output:
                del self._homes[key]
            elif w.workspace != self._target[1]:
                raise RuntimeError('A selected app left the tablet workspace.')
        if not self._homes and not self._parked:
            raise RuntimeError('The last selected app closed or left the tablet.')

        # Without the spatial plugin there is no parent edge. Let newly
        # mapped floating prompts stay above their app on the tablet, never
        # import a same-class window from elsewhere (even with the same PID).
        for w in windows.values():
            if w.output != self.output or w.key in self._homes:
                continue
            homes = {(home.output, home.workspace) for key, home in self._homes.items()
                     if windows[key].name == w.name}
            if not w.floating or w.key in self._before or not homes:
                raise RuntimeError('Another window opened on the tablet display.')
            # Return prompts already on this output with their app, but never
            # guess between two same-class windows from different workspaces.
            if len(homes) == 1 and w.key not in self._prompts:
                output, workspace = homes.pop()
                self._prompts[w.key] = replace(w, output=output, workspace=workspace, at=None)
        single = len(self._homes) == 1
        for key in self._homes:
            w = windows[key]
            if w.fullscreen != (2 if single else 0) or (not single and w.floating):
                _place(self._hypr, w, self.output, self._target[1], single)

    def close(self):
        self._return({**self._homes, **self._prompts})

    def _return(self, pending):
        # A failed dispatch can be a lost reply *after* the move. Resample
        # before retrying, and attempt every other return even on failure.
        for attempt in range(2):
            if not pending:
                return
            windows = _windows(self._hypr)
            self._hypr.primary = self._landing()['name']
            failure = None
            for key, home in sorted(pending.items(), key=lambda pair: (pair[0] in self._prompts, pair[1].fullscreen)):
                w = windows.get(key)
                # A return can also fail between moving home and restoring
                # the original floating and fullscreen state.
                if w and (w.output == self.output or (attempt and w.output in (home.output, self._hypr.primary))):
                    try:
                        if key in self._prompts:
                            self._hypr.restore(w, home, child=True)
                        else:
                            self._hypr.restore(w, home)
                    except RuntimeError as exc:
                        failure = exc
                        continue
                del pending[key]
                self._homes.pop(key, None)
                self._prompts.pop(key, None)
            if failure and attempt == 0:
                time.sleep(.05)
        if failure:
            raise failure
