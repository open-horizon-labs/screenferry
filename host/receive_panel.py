"""The Linux launcher's Receive tab. Its state is independent of tablet scans."""

import os
from pathlib import Path
import subprocess
import threading
import time

from gi.repository import GLib, Gtk, Pango

from blurcam_settings import settings_button
import clipferry_windows
import receiver


class _InstalledApps(Gtk.Box):
    """A searchable catalog, separate from the live window IDs."""
    def __init__(self, selected):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.selected = selected
        self.choice = None
        self.search = Gtk.SearchEntry(placeholder_text='Search installed apps')
        self.add(self.search)
        self.scroll = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN, min_content_height=124)
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.add(self.scroll)
        self.rows = Gtk.TreeView(headers_visible=False, enable_search=False, activate_on_single_click=True)
        self.rows.get_accessible().set_name('Installed apps')
        cell = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END, ypad=5)
        self.rows.append_column(Gtk.TreeViewColumn('App', cell, text=0))
        self.rows.set_has_tooltip(True)
        self.rows.connect('query-tooltip', self._tooltip)
        self.scroll.add(self.rows)
        self.empty = Gtk.Label(label='No matching apps. Try another name.', xalign=0)
        self.add(self.empty)
        self.summary = Gtk.Box(spacing=8)
        self.name = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.summary.pack_start(self.name, True, True, 0)
        change = Gtk.Button.new_with_mnemonic('_Change app…')
        change.connect('clicked', self._browse)
        self.summary.add(change)
        self.add(self.summary)
        self.rows.connect('row-activated', self._choose)
        self.search.connect('changed', self._filter)
        self.search.connect('activate', self._choose_first)
        self.show_all()
        self.set_no_show_all(True)
        self.hide()

    def populate(self, apps):
        store = Gtk.ListStore(str, str, str)
        for app in apps:
            store.append((app['name'], app['id'], app['name'].casefold()))
        model = store.filter_new()
        self.terms = []
        model.set_visible_func(lambda m, it, _: all(term in m[it][2] for term in self.terms))
        self.rows.set_model(model)
        self.show()
        self._browse()

    def _browse(self, *_):
        self.choice = None
        self.summary.hide()
        self.search.show()
        self.scroll.show()
        self.empty.hide()
        self.search.grab_focus()
        self.selected()

    def _filter(self, entry):
        model = self.rows.get_model()
        if model is None:
            return
        self.terms = entry.get_text().casefold().split()
        model.refilter()
        self.rows.get_vadjustment().set_value(0)
        empty = model.get_iter_first() is None
        self.scroll.set_visible(not empty)
        self.empty.set_visible(empty)

    @staticmethod
    def _tooltip(rows, x, y, keyboard, tooltip):
        found, _, _, model, path, it = rows.get_tooltip_context(x, y, keyboard)
        if found:
            tooltip.set_text(model[it][0])
            rows.set_tooltip_row(tooltip, path)
        return found

    def _choose_first(self, *_):
        if self.rows.get_model().get_iter_first() is not None:
            self._choose(self.rows, 0, None)

    def _choose(self, rows, path, _column):
        name, self.choice, _ = rows.get_model()[path]
        self.name.set_text(name)
        self.name.set_tooltip_text(name)
        self.search.hide()
        self.scroll.hide()
        self.summary.show()
        self.selected()

    def clear(self):
        self.choice = None
        self.hide()
        self.rows.set_model(None)
        self.search.set_text('')


class ReceivePanel(Gtk.Box):
    def __init__(self, *, open_app=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.open_app = open_app
        self.app_picker = None
        self.cancel = None
        self.viewing = False
        self.settings = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add(self.settings)
        self.kind = Gtk.ComboBoxText()
        if open_app is None:
            self.kind.append('linux', 'Linux desktop over SSH')
            self.kind.append('fleet', 'Linux fleet workspace over Tailscale')
            self.kind.append('fleet-windows', 'Windows fleet VM over Tailscale')
            self.kind.append('kvm', 'Physical computers')
            self.kind.append('windows', 'Windows VM over SSH')
            self.kind.append('macos', 'macOS desktop')
        self.kind.append('windows-app', 'Windows application window')
        self.kind.append('macos-app', 'macOS application window')
        self.kind.set_active(0)
        self.host = Gtk.Entry(placeholder_text='user@host or SSH alias')
        self.domain = Gtk.Entry(placeholder_text='VM domain name')
        self.output = Gtk.ComboBoxText()
        self.field('_Session', self.kind)
        self.physical = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.kvm_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.kvm_list.get_accessible().set_name('Physical computers')
        self.kvm_list.get_style_context().add_class('frame')
        self.kvm_search = Gtk.Button.new_with_mnemonic('Find on _Tether')
        self.kvm_clip = Gtk.Button.new_with_mnemonic('_Clipferry…')
        self.kvm_clip.connect('clicked', self.open_kvm_clip)
        self.kvm_search.set_halign(Gtk.Align.END)
        self.physical.add(self.kvm_list)
        self.physical.add(self.kvm_search)
        self.physical.show_all()
        self.physical.set_no_show_all(True)
        self.settings.add(self.physical)
        self._kvms = []
        self._kvm_refresh = None
        self._kvm_deadline = 0
        self.direct = Gtk.CheckButton.new_with_mnemonic('Connect directly to the guest over SS_H')
        self.direct.set_no_show_all(True)
        self.settings.add(self.direct)
        self.ssh = self.field('SSH _host', self.host)
        self.guest_aliases = Gtk.ComboBoxText.new_with_entry()
        self.guest = self.guest_aliases.get_child()
        self.guest.set_placeholder_text('Choose or type the Windows SSH alias')
        self.guest_row = self.field('SSH _guest', self.guest_aliases)
        self.vm = self.field('Remote _VM', self.domain)
        self.fleet_settings = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.settings.add(self.fleet_settings)
        self.destinations = []
        self._request = None
        self._renew_request = None
        self._renewed = None
        self._expiry = None
        self._suggestion = None
        self.offers = Gtk.ComboBoxText()
        self.offers.get_accessible().set_name('Tether suggestions')
        self.offers.get_cells()[0].set_property('ellipsize', Pango.EllipsizeMode.END)
        self.offers.append_text('Enter a destination below')
        self.offers.set_active(0)
        self.search = Gtk.Button.new_with_mnemonic('Find on _Tether')
        discovery = Gtk.Box(spacing=8)
        discovery.pack_start(self.offers, True, True, 0)
        discovery.add(self.search)
        self.fleet_settings.add(discovery)
        self.fleet_host = Gtk.Entry(placeholder_text='machine.tailnet.ts.net')
        self.workspace = Gtk.Entry(placeholder_text='Workspace ID')
        self.field('_MagicDNS host', self.fleet_host, self.fleet_settings)
        self.field('_Workspace', self.workspace, self.fleet_settings)
        self.use = Gtk.ComboBoxText()
        self.use.append('display', 'Display on this computer')
        self.use.append('keyboard', 'Keyboard for an existing screen')
        self.use.append('mouse', 'Pointer for an existing screen')
        self.use.set_active_id('display')
        self.use_row = self.field('_Receive as', self.use, self.fleet_settings)
        self.resume = Gtk.CheckButton.new_with_mnemonic('_Resume a disconnected workspace here')
        self.resume.set_tooltip_text('For this connection only, if this screen is empty and exactly one workspace can resume.')
        self.resume.set_no_show_all(True)
        self.fleet_settings.add(self.resume)
        self.input_window = None
        self.media_window = None
        self._displayed_media = None
        self.keyboard = Gtk.CheckButton.new_with_mnemonic('_Keyboard')
        self.mouse = Gtk.CheckButton.new_with_mnemonic('M_ouse')
        self.inputs = Gtk.Box(spacing=14)
        self.input_direction = Gtk.Label(xalign=0)
        self.inputs.add(self.input_direction)
        self.inputs.add(self.keyboard)
        self.inputs.add(self.mouse)
        self.fleet_settings.show_all()
        self.app_list = Gtk.ComboBoxText()
        self.app_list.get_cells()[0].set_property('ellipsize', Pango.EllipsizeMode.END)
        self.app_row = self.field('Application _window', self.app_list)
        self.app_row.set_no_show_all(True)
        self.catalog = _InstalledApps(self._app_selected)
        self.settings.add(self.catalog)
        self._launch_inputs = None
        self.watch = Gtk.CheckButton.new_with_mnemonic('_Watch an agent · F8 takes control, F9 returns it')
        self.watch.set_no_show_all(True)
        self.watch.connect('toggled', self._watch_changed)
        self.settings.add(self.watch)
        self.low_bandwidth = Gtk.CheckButton.new_with_mnemonic('Low _bandwidth')
        self.low_bandwidth.set_tooltip_text(
            'For this session only. Keeps text at native resolution, but motion may be less smooth. '
            'Uses HEVC when available.')
        self.text_clarity = Gtk.CheckButton.new_with_mnemonic('Text c_larity')
        self.text_clarity.set_tooltip_text(
            'For this session only. Sharpen colored text with software 4:4:4 encoding when available. '
            'Uses more CPU on the host. Otherwise, picture quality stays at the default.')
        quality = Gtk.Box(spacing=12)
        for choice, other in ((self.low_bandwidth, self.text_clarity), (self.text_clarity, self.low_bandwidth)):
            choice.connect('toggled', self._quality_changed, other)
            choice.set_no_show_all(True)
            quality.add(choice)
        self.settings.add(quality)
        self.settings.add(self.inputs)
        self.inputs.show_all()
        self.inputs.set_no_show_all(True)
        self.clipboard = Gtk.CheckButton.new_with_mnemonic('Clipferry: send _text to Windows')
        self.clipboard.set_tooltip_text('Send this computer’s clipboard text to Windows and sync Ctrl+C / Ctrl+Shift+C / Ctrl+X back.')
        self.clip_paste = Gtk.ComboBoxText()
        self.clip_paste.append('standard', 'Ctrl+Shift+V pastes (standard Windows)')
        self.clip_paste.append('terminal', 'Ctrl+Shift+V keeps Shift (browser terminals / Claude)')
        self.clip_paste.append('ctrl-alt-v', 'Ctrl+Alt+V loads clipboard (Ctrl+V & Ctrl+Shift+V native)')
        self.clip_paste.append('ctrl-v', 'Ctrl+V pastes from this computer (Ctrl+Shift+V stays in Windows)')
        self.clip_paste.set_active_id('standard')
        self.clip_paste.set_tooltip_text('Choose how this computer’s clipboard shortcut interacts with Windows Ctrl+V and Ctrl+Shift+V.')
        self.clip_check = Gtk.Button.new_with_mnemonic('Chec_k paste')
        self.clip_status = Gtk.Label(xalign=0, wrap=True, max_width_chars=48)
        self.clip_request = None
        self.clip_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        clip_actions = Gtk.Box(spacing=8)
        clip_actions.pack_start(self.clipboard, True, True, 0)
        clip_actions.add(self.clip_check)
        self.clip_box.add(clip_actions)
        self.clip_box.add(self.clip_paste)
        self.clip_box.add(self.clip_status)
        self.settings.add(self.clip_box)
        self.clip_box.show_all()
        self.clip_box.set_no_show_all(True)
        self.clipboard.connect('toggled', self.update_clipboard)
        self.clip_paste.connect('changed', self.update_clipboard)
        self.clip_check.connect('clicked', self.check_clipboard)
        self.app_request = None
        self.app_views = {}
        self.displays = self.field('Remote _display', self.output)
        self.devices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add(self.devices)
        self.devices.add(Gtk.Separator())
        heading = Gtk.Box(spacing=8)
        self.device_title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        heading.pack_start(self.device_title, True, True, 0)
        self.stop_media = Gtk.Button.new_with_mnemonic('_Stop sharing')
        self.stop_media.connect('clicked', self._stop_media)
        heading.add(self.stop_media)
        heading.add(self.kvm_clip)
        self.kvm_clip.set_no_show_all(True)
        self.devices.add(heading)
        self.device_buttons = {}
        self.device_states = {}
        routes = Gtk.Grid(column_spacing=12, row_spacing=5)
        self.devices.add(routes)
        for row, role in enumerate(('mic', 'speaker', 'camera')):
            button = Gtk.Button()
            button.connect('clicked', self.open_media, role)
            state = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END, max_width_chars=24)
            routes.attach(button, 0, row, 1, 1)
            routes.attach(state, 1, row, 1, 1)
            self.device_buttons[role] = button
            self.device_states[role] = state
        self.media = self.device_buttons['mic']
        self.blurcam = Gtk.Button.new_with_mnemonic('Register _BlurCam')
        self.blurcam.set_tooltip_text('Save the local BlurCam provider. This does not open or share the camera.')
        self.blurcam.connect('clicked', lambda *_: self.check_blurcam(True))
        self.blur_state = Gtk.Label(xalign=0, wrap=True, max_width_chars=26)
        routes.attach(self.blurcam, 0, 3, 1, 1)
        self.blur_settings = settings_button()
        routes.attach(self.blur_settings, 0, 4, 1, 1)
        routes.attach(self.blur_state, 1, 3, 1, 2)
        self.blur_request = None
        self.blurcam.connect('map', lambda *_: self.check_blurcam(False))
        self.devices.show_all()
        for widget in (self.devices, self.stop_media, self.media, self.device_buttons['camera'],
                       self.device_states['camera'], self.blurcam, self.blur_settings, self.blur_state):
            widget.set_no_show_all(True)
        for group in (self.ssh, self.guest_row, self.vm, self.displays, self.fleet_settings):
            group.set_no_show_all(True)
        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=48)
        self.status.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.add(self.status)
        self.action = Gtk.Button.new_with_mnemonic('_Find displays')
        self.action.get_style_context().add_class('suggested-action')
        actions = Gtk.Box(spacing=8)
        actions.pack_start(self.action, True, True, 0)
        self.find_apps = Gtk.Button.new_with_mnemonic('Find _apps')
        self.find_apps.set_no_show_all(True)
        self.find_apps.connect('clicked', self._switch_apps)
        actions.add(self.find_apps)
        self.add_app = Gtk.Button.new_with_mnemonic('Open an _app window…')
        self.add_app.set_no_show_all(True)
        self.add_app.connect('clicked', self.choose_app)
        actions.add(self.add_app)
        self.hide_controls = Gtk.Button.new_with_mnemonic('_Hide controls')
        self.hide_controls.set_no_show_all(True)
        self.hide_controls.set_tooltip_text('Keep viewers running. Reopen Screenferry to return to these controls.')
        self.hide_controls.connect('clicked', lambda *_: self.get_toplevel().hide())
        actions.add(self.hide_controls)
        self.add(actions)
        self.kind.connect('changed', self.session_changed)
        self.direct.connect('toggled', self.session_changed)
        self.app_list.connect('changed', self._app_selected)
        self.use.connect('changed', self.use_changed)
        self.search.connect('clicked', self.discover)
        self.offers.connect('changed', self.choose)
        self.kvm_search.connect('clicked', self.discover)
        self._kvm_selection = self.kvm_list.connect('row-selected', self._select_kvm)
        for entry in (self.fleet_host, self.workspace):
            entry.connect('changed', self.destination_changed)
            entry.connect('activate', self.submit)
        for button in (self.keyboard, self.mouse):
            button.connect('toggled', self._input_changed)
        for entry in (self.host, self.guest, self.domain):
            entry.connect('changed', self.destination_changed)
            entry.connect('activate', self.submit)
        self.action.connect('clicked', self.submit)
        self.connect('map', self.discover)
        self.connect('unmap', self._cancel_discovery)
        self.connect('destroy', self.shutdown)
        self.reset()

    def field(self, title, widget, parent=None):
        label = Gtk.Label(label=title, xalign=0, use_underline=True)
        label.set_mnemonic_widget(widget)
        label.set_width_chars(13)
        group = Gtk.Box(spacing=8)
        group.add(label)
        group.pack_start(widget, True, True, 0)
        group.show_all()
        (parent if parent is not None else self.settings).add(group)
        return group

    @property
    def kvm(self):
        return self.kind.get_active_id() == 'kvm'

    @property
    def windows(self):
        return self.kind.get_active_id() == 'windows'

    @property
    def application(self):
        return self.kind.get_active_id().endswith('-app')

    @property
    def fleet(self):
        if self.application:
            return not self.direct.get_active()
        return self.kind.get_active_id() in ('fleet', 'fleet-windows')

    @property
    def fleet_target(self):
        if self.application:
            return self.kind.get_active_id().removesuffix('-app')
        return 'windows' if self.kind.get_active_id() == 'fleet-windows' else 'linux'

    def _input_changed(self, *_):
        if self.application:
            self.update_clipboard()
        else:
            self.reset()

    def _cancel_discovery(self, *_):
        if self.app_request is not None:
            self.reset()
        self._request = self._renew_request = None
        self._renewed = None
        self.search.set_sensitive(True)
        self.kvm_search.set_sensitive(True)
        if self._kvm_refresh:
            GLib.source_remove(self._kvm_refresh)
            self._kvm_refresh = None

    def session_changed(self, sender):
        self._cancel_discovery()
        if sender is self.kind:
            self._show_kvms([])
            self.host.set_text('')
        self.guest_aliases.remove_all()
        self.guest.set_text('')
        if self.kind.get_active_id() == 'windows-app' and self.direct.get_active():
            # Offer names, never inherit a clipboard permission or open an SSH
            # connection. A broken optional mapping must not block manual SSH.
            try:
                aliases = sorted({route.alias for route in clipferry_windows.routes()})
            except (OSError, ValueError):
                aliases = []
            for alias in aliases:
                self.guest_aliases.append_text(alias)
        self._show_offers([])
        self.destination_changed()
        self.use_changed()
        self.discover()

    def use_changed(self, *_):
        display = self.windows or (self.fleet and not self.application and self.use.get_active_id() == 'display')
        self.keyboard.set_active(display)
        self.mouse.set_active(display)
        # The viewer checks the exact guest mapping off the GTK thread.
        paste = display and (self.windows or self.fleet_target == 'windows')
        self.clipboard.set_active(paste)
        self.clip_paste.set_active_id('standard')
        self.resume.set_active(False)
        self.low_bandwidth.set_active(False)
        self.text_clarity.set_active(False)
        self.reset()

    def destination_changed(self, *_):
        self._suggestion = None  # Edits make this a manual destination.
        self._renew_request = None
        self._renewed = None
        self._discard_stale_picker()
        self.offers.set_active(0)
        # Keep display opt-outs while typing or accepting a suggestion.
        self.resume.set_active(False)
        self.reset()

    def _clear_missing_suggestion(self):
        # A live display has its own lifetime. Recheck before offering reconnect.
        if self.cancel or not self._suggestion:
            return
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        if not any((host, workspace) == self._suggestion and end > now for host, workspace, end in self.destinations):
            self.fleet_host.set_text('')
            self.workspace.set_text('')
            self.status.set_text('Suggestion expired. Find it again or enter a destination.')

    def _show_offers(self, destinations):
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        self.destinations = [row for row in destinations if row[2] > now]
        self.offers.remove_all()
        self.offers.append_text('Choose a suggestion' if self.destinations else 'Enter a destination below')
        for host, workspace, _ in self.destinations:
            self.offers.append_text(f'{workspace} on {host}')
        self.offers.set_active(0)
        self._clear_missing_suggestion()
        if self._expiry:
            GLib.source_remove(self._expiry)
            self._expiry = None
        if self.destinations:
            self._schedule_expiry(min(end for _, _, end in self.destinations))

    def _renew_suggestion(self, *, restore=None):
        suggestion = restore or self._suggestion
        if not suggestion or not self.fleet or self.cancel or self._request or self._renew_request:
            return
        target = self.fleet_target
        self._renew_request = token = object()

        def finish(destinations):
            if self._renew_request is not token or self.in_destruction() or not self.get_parent():
                return
            self._renew_request = None
            if self.cancel or self._request or not self.fleet or self.fleet_target != target or not destinations:
                return
            now = time.clock_gettime(time.CLOCK_BOOTTIME)
            fresh = [row for row in destinations if row[2] > now]
            if not any((h, w) == suggestion for h, w, _ in fresh):
                return
            if restore is not None:
                if self._suggestion is not None or self.has_destination():
                    return
                status = self.status.get_text()
                self._show_offers(fresh)
                self.fleet_host.set_text(restore[0])
                self.workspace.set_text(restore[1])
                self.destination_changed()
                self._suggestion = restore
                self.status.set_text(status)
            elif self._suggestion == suggestion:
                self._renewed = None
                self._show_offers(fresh)

        def work():
            from fleet_tether import fleet_offers
            GLib.idle_add(finish, fleet_offers(target))

        threading.Thread(target=work, daemon=True).start()

    def _schedule_expiry(self, deadline):
        # GLib timers pause during suspend. Recheck boot time at least once a second.
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        remaining = deadline - now
        if remaining > 0:
            if (self._suggestion and not self.cancel and not self._request
                    and not self._renew_request and self.fleet and self.get_mapped()):
                selected_end = next((end for h, w, end in self.destinations if (h, w) == self._suggestion), 0)
                if 0 < selected_end - now <= 8 and self._renewed != selected_end:
                    self._renewed = selected_end
                    self._renew_suggestion()
            self._expiry = GLib.timeout_add(min(1000, int(remaining * 1000) + 1), self._schedule_expiry, deadline)
        else:
            self._expiry = None
            self._show_offers(self.destinations)
            if (not self.destinations and not self.cancel and not self._request
                    and not self.action.get_sensitive()
                    and not self.status.get_text().startswith('Disconnected from ')):
                self.status.set_text('Suggestions expired. Find them again or enter a destination.')
        return False

    def open_kvm_clip(self, *_):
        selected = self.kvm_list.get_selected_row()
        if selected and self.kvm:
            subprocess.Popen(['/usr/bin/python3', str(Path(__file__).with_name('clipferry.py')),
                              '--kvm', selected.host], stdin=subprocess.DEVNULL)

    def _select_kvm(self, *_):
        if self.kvm and not self.cancel:
            self._discard_stale_picker()
            selected = self.kvm_list.get_selected_row()
            enabled = bool(selected and selected.usb)
            self.keyboard.set_active(enabled)
            self.mouse.set_active(enabled)
            self.reset()

    def _show_kvms(self, devices):
        if devices == self._kvms:
            return
        selected = self.kvm_list.get_selected_row()
        previous = (selected.host, selected.usb) if selected else None
        # Rebuilding a list is not a new selection. Preserve an explicit
        # keyboard/mouse opt-out when another appliance comes or goes.
        with self.kvm_list.handler_block(self._kvm_selection):
            for row in self.kvm_list.get_children():
                row.destroy()
            self._kvms = devices
            for host, usb in devices:
                row = Gtk.ListBoxRow()
                row.host, row.usb = host, usb
                row.set_tooltip_text(host)
                line = Gtk.Box(spacing=12, margin=8)
                line.add(Gtk.Label(label=host.split('.')[0], xalign=0, hexpand=True,
                                   ellipsize=Pango.EllipsizeMode.END))
                line.add(Gtk.Label(label='USB ready' if usb else 'View only · USB not ready'))
                row.add(line)
                self.kvm_list.add(row)
                row.show_all()
                if (previous and host == previous[0]) or (not previous and len(devices) == 1):
                    self.kvm_list.select_row(row)
        if previous not in devices:
            self._select_kvm()

    def _discover_kvms(self):
        import kvm_tether
        self._cancel_discovery()
        self._request = request = object()
        self.kvm_search.set_sensitive(False)
        if not self._kvms:
            self.status.set_text('Looking for physical computers on Tether…')

        def refresh():
            self._kvm_refresh = None
            self.discover()

        def finish(devices):
            if self._request is not request or not self.get_mapped() or self.cancel:
                return
            self._request = None
            self.kvm_search.set_sensitive(True)
            self._kvm_deadline = time.clock_gettime(time.CLOCK_BOOTTIME) + 30
            self._show_kvms(devices or [])
            self.reset()
            if devices is None:
                self.status.set_text('Tailscale unavailable. Check the connection and try again.')
            self._kvm_refresh = GLib.timeout_add_seconds(15, refresh)

        def work():
            GLib.idle_add(finish, kvm_tether.offers())

        threading.Thread(target=work, daemon=True).start()

    def discover(self, sender=None):
        if not self.get_mapped() or self.cancel or self._request or self._renew_request:
            return
        if self.kvm:
            self._discover_kvms()
            return
        if not self.fleet:
            return
        self._request = request = object()
        self._renewed = None
        self.search.set_sensitive(False)
        target = self.fleet_target
        name = receiver.APP_TARGETS[target] + ' host' if self.application else receiver.FLEET_TARGETS[target]
        manual = sender is self.search
        empty = not (self.fleet_host.get_text() or self.workspace.get_text())
        if manual or empty:
            self.status.set_text(f'Looking for {name}s on Tether…')

        def finish(destinations):
            if self._request is not request or self.in_destruction() or not self.get_mapped():
                return
            self._request = None
            self.search.set_sensitive(True)
            if self.cancel:
                return
            self._show_offers(destinations or [])
            if empty and not (self.fleet_host.get_text() or self.workspace.get_text()) and len(self.destinations) == 1:
                self.offers.set_active(1)  # Same boot-time expiry check as an explicit choice.
            if manual or (empty and (self._suggestion or not self.has_destination())):
                if destinations is None:
                    self.status.set_text('Tether unavailable. Try again or enter a MagicDNS name and workspace ID.')
                elif self.destinations:
                    self.status.set_text('Check the suggested host and workspace before connecting.')
                else:
                    self.status.set_text(f'No {name}s found. Enter a MagicDNS name and workspace ID.')

        def work():
            from fleet_tether import fleet_offers
            GLib.idle_add(finish, fleet_offers(target))

        threading.Thread(target=work, daemon=True).start()

    def choose(self, *_):
        index = self.offers.get_active()
        if index > 0:
            host, workspace, end = self.destinations[index - 1]
            # A click after suspend may arrive before GLib dispatches the timer.
            if end <= time.clock_gettime(time.CLOCK_BOOTTIME):
                self._show_offers(self.destinations)
                return
            self.fleet_host.set_text(host)
            self.workspace.set_text(workspace)
            self.destination_changed()
            self._suggestion = host, workspace

    def update_clipboard(self, *_):
        self.clip_request = None
        windows_app = self.kind.get_active_id() == 'windows-app' and bool(
            self.app_list.get_active_id() or self.catalog.choice)
        supported = (self.windows or windows_app
                     or (self.kind.get_active_id() == 'fleet-windows'
                         and self.use.get_active_id() == 'display'))
        self.clip_box.set_visible(supported and not (windows_app and self.watch.get_active()))
        enabled = supported and self.keyboard.get_active()
        self.clipboard.set_sensitive(enabled)
        if not enabled:
            self.clipboard.set_active(False)
        selected = enabled and self.clipboard.get_active()
        self.clip_paste.set_sensitive(selected)
        if not selected:
            self.clip_paste.set_active_id('standard')
        if self.fleet:
            configured = self.has_destination()
        elif windows_app:
            configured = bool(self.guest.get_text().strip())
        else:
            configured = bool(self.host.get_text().strip() and self.domain.get_text().strip())
        self.clip_check.set_sensitive(selected and configured)
        mode = self.clip_paste.get_active_id() or 'standard'
        if not enabled:
            self.clip_status.set_text('Off. Select Keyboard to enable paste.')
        elif not selected:
            self.clip_status.set_text('Off. Ctrl+V uses the Windows clipboard.')
        elif not configured:
            self.clip_status.set_text('Enter a destination to check paste.')
        else:
            hint = {
                'standard': 'Ctrl+Shift+V sends text and pastes (Ctrl+V). Ctrl+V stays in Windows.',
                'terminal': 'Ctrl+Shift+V sends text and keeps Shift for browser terminals. Ctrl+V stays in Windows.',
                'ctrl-alt-v': 'Ctrl+Alt+V loads Windows clipboard. Both Ctrl+V and Ctrl+Shift+V stay in Windows.',
                'ctrl-v': 'Ctrl+V sends text once. Ctrl+Shift+V stays in Windows.',
            }[mode]
            self.clip_status.set_text(f'{hint} Connecting checks paste without copying.')

    def paste_state(self, state):
        mode = self.clip_paste.get_active_id() or 'standard'
        ready_text = {
            'standard': 'Ready. Ctrl+Shift+V sends text once. Ctrl+V stays in Windows.',
            'terminal': 'Ready. Ctrl+Shift+V sends text and keeps Shift. Ctrl+V stays in Windows.',
            'ctrl-alt-v': 'Ready. Ctrl+Alt+V loads clipboard. Ctrl+V and Ctrl+Shift+V stay in Windows.',
            'ctrl-v': 'Ready. Ctrl+V pastes from this computer. Ctrl+Shift+V stays in Windows.',
        }[mode]
        self.clip_status.set_text({
            'checking': 'Checking Windows paste…',
            'ready': ready_text,
            'locked': clipferry_windows.DESKTOP_HINT + ' Then check paste again.',
            'busy': 'Windows clipboard busy. Try again.',
            'unmapped': 'No guest mapped for this destination in screenferry/clipboard.toml.',
            'paused': 'Paused. Paste will be checked when the display returns.',
            'disconnected': 'Paste disconnected. Reconnect the viewer.',
        }.get(state, 'Paste unavailable. Check guest SSH and the signed-in Windows broker.'))

    def check_clipboard(self, *_):
        if not self.clip_check.is_sensitive() or self.cancel:
            return
        if self.fleet and not self.current_destination():
            return
        direct_app = self.kind.get_active_id() == 'windows-app' and not self.fleet
        if direct_app:
            destination = (self.guest.get_text().strip(), None)
        else:
            host, vm = ((self.fleet_host, self.workspace) if self.fleet else (self.host, self.domain))
            destination = host.get_text().strip(), vm.get_text().strip()
        self.clip_request = token = object()
        self.clip_check.set_sensitive(False)
        self.paste_state('checking')

        def done(state):
            if self.clip_request is token:
                self.clip_request = None
                self.clip_check.set_sensitive(True)
                self.paste_state(state)

        def check():
            try:
                if direct_app:
                    route = next((r for r in clipferry_windows.routes() if r.alias == destination[0]), None)
                else:
                    route = clipferry_windows.clipboard_guest(*destination)
                state = {b'r': 'ready', b'l': 'locked', b'b': 'busy'}.get(
                    clipferry_windows.clipboard_status(route), 'unavailable') if route else 'unmapped'
            except (OSError, ValueError):
                state = 'unavailable'
            GLib.idle_add(done, state)

        threading.Thread(target=check, daemon=True).start()

    def check_blurcam(self, register):
        if self.blur_request is not None:
            return
        self.blur_request = token = object()
        self.blurcam.set_sensitive(False)
        self.blur_state.set_text('Checking local provider…')

        def done(registered, message):
            if self.blur_request is not token:
                return
            self.blur_request = None
            self.blurcam.set_sensitive(not registered)
            self.blurcam.set_label('BlurCam registered' if registered else 'Register _BlurCam')
            self.blur_state.set_text(message)
            if (register and registered and self.media_window and self.media_window.phase == 'idle'
                    and not self.media_window.selected()):
                self.media_window.reset()

        def check():
            from fleet_endpoint import blurcam_registration
            try:
                registered, message = blurcam_registration(register=register)
            except (OSError, ValueError, subprocess.SubprocessError):
                registered, message = False, 'Check local BlurCam and PipeWire.'
            GLib.idle_add(done, registered, message)

        threading.Thread(target=check, daemon=True).start()

    def reset(self, *_):
        self.output.remove_all()
        if self.app_request is not None:
            self.app_request = None
            self.settings.set_sensitive(True)
        self._launch_inputs = None
        self.catalog.clear()
        self.app_row.hide()
        self.app_list.remove_all()
        self.find_apps.set_visible(self.kind.get_active_id() == 'windows-app')
        self.find_apps.set_label('Find _apps')
        self.watch.hide()
        self.watch.set_active(False)
        self.direct.set_visible(self.application)
        self.use_row.set_visible(not self.application)
        self.physical.set_visible(self.kvm)
        self.inputs.set_visible(self.kvm or self.windows or (self.fleet and not self.application and
                                                             self.use.get_active_id() == 'display'))
        selected = self.kvm_list.get_selected_row()
        self.inputs.set_sensitive(not self.kvm or bool(selected and selected.usb))
        self.kvm_clip.set_visible(self.kvm and selected is not None)
        self.input_direction.set_text('Send input' if self.kvm else 'Send to ' + (
            receiver.APP_TARGETS[self.fleet_target] if self.application else
            'Windows' if self.windows or self.fleet_target == 'windows' else 'Linux'))
        self.update_clipboard()
        self.displays.hide()
        direct_windows = self.kind.get_active_id() == 'windows-app' and not self.fleet
        self.ssh.set_visible(not self.fleet and not direct_windows and not self.kvm)
        self.guest_row.set_visible(direct_windows)
        self.host.set_placeholder_text('SSH account running the VM, not the Windows login'
                                       if self.windows else 'user@host or SSH alias')
        self.fleet_settings.set_visible(self.fleet)
        self.resume.set_visible(self.kind.get_active_id() == 'fleet' and self.use.get_active_id() == 'display')
        quality = self.windows or (self.fleet and self.fleet_target == 'windows' and
                                   (self.application or self.use.get_active_id() == 'display'))
        self.low_bandwidth.set_visible(quality)
        self.text_clarity.set_visible(quality)
        self.vm.set_visible(self.windows)
        self.update_media()
        if self.kvm:
            self.kvm_list.set_visible(bool(self._kvms))
            self.action.set_label('_Connect')
            self.action.set_sensitive(selected is not None)
            if not self._kvms:
                self.status.set_text('No physical computers found. Check KVMferry and Tailscale SSH.')
            elif not selected:
                self.status.set_text('Choose a computer. Keyboard and mouse are on by default when USB is ready.')
            elif not selected.usb:
                self.status.set_text('View only. Connect the NanoKVM’s USB cable to the computer to enable input.')
            elif self.keyboard.get_active() or self.mouse.get_active():
                self.status.set_text('Input goes to the selected computer while the viewer has focus.')
            else:
                self.status.set_text('View only. Select Keyboard or Mouse to control the computer.')
            return
        if self.application:
            self.action.set_sensitive(self.has_destination() if self.fleet else bool(self._app_host()))
            self.find_apps.set_sensitive(self.action.get_sensitive())
            self.action.set_label('_Find windows')
            if direct_windows and len(self.guest_aliases.get_model()) and not self._app_host():
                self.status.set_text('Choose a known Windows guest or type its SSH address. Clipboard stays off.')
            else:
                self.status.set_text('Use the signed-in guest’s SSH address, not the hypervisor.' if not self.fleet else
                                     'Find an open window or start an installed app.' if self.fleet_target == 'windows' else
                                     'Choose a running window without taking over a display.')
            return
        if self.fleet:
            self.action.set_sensitive(self.has_destination())
            self.resume.set_sensitive(self.action.get_sensitive())
            use = self.use.get_active_id()
            if use != 'display':
                self.action.set_label('_Choose a screen…')
                self.status.set_text('Use a pointer surface here to control another screen. No video opens here.'
                                     if use == 'mouse' else 'Type on another device’s screen. No video opens here. '
                                     'Keys stay local until you start sharing.')
                return
        else:
            self.action.set_sensitive(bool(self.host.get_text().strip()) and
                                      (not self.windows or bool(self.domain.get_text().strip())))
        if self.fleet or self.windows:
            self.action.set_label('_Connect')
            sharing = self.keyboard.get_active() or self.mouse.get_active()
            name = receiver.FLEET_TARGETS['windows' if self.windows else self.fleet_target]
            self.status.set_text(f'Control the {name} while the viewer has focus.' if sharing else
                                 'View only. Select Keyboard or Mouse to control the remote screen.')
            return
        self.action.set_label('_Find displays')
        self.status.set_text({
            'linux': 'Connect as the user running Hyprland. Choose a screen before sharing input.',
            'macos': 'Connect as the signed-in Mac user. For Tart, enter the guest’s SSH host.',
        }[self.kind.get_active_id()])

    def has_destination(self):
        return bool(self.fleet_host.get_text().strip() and self.workspace.get_text().strip())

    def current_destination(self):
        if self._suggestion:
            now = time.clock_gettime(time.CLOCK_BOOTTIME)
            if not any((h, w) == self._suggestion and end > now for h, w, end in self.destinations):
                self._show_offers(self.destinations)
                return False
        return self.has_destination()

    def _discard_stale_picker(self):
        # Unstarted selections never follow edits. A running share stays
        # pinned to its own destination and must remain reachable for Stop.
        window = self.media_window
        if window and window.phase in ('idle', 'scanning'):
            client = window.client
            if client.target == 'kvm':
                row = self.kvm_list.get_selected_row()
                if not self.kvm or not row or row.host != client.host:
                    window.destroy()
                return
            if (not self.fleet or self.fleet_target != client.target or
                    self.fleet_host.get_text().strip() != client.host or
                    self.workspace.get_text().strip() != client.workspace):
                window.destroy()

    def _external_media(self):
        from fleet_media_window import read_live_status
        status = read_live_status()
        if not status or status['pid'] == os.getpid():
            return None
        return status

    def _stop_media(self, *_):
        if self.media_window and self.media_window.phase in ('connecting', 'live'):
            self.media_window.stop_sharing()
            return
        from fleet_media_window import send_instance_command
        current = self._external_media()
        if (current and self._displayed_media
                and all(current[k] == self._displayed_media[k] for k in ('pid', 'host', 'workspace', 'target', 'roles'))
                and send_instance_command('STOP', owner_pid=current['pid'])):
            GLib.timeout_add(150, self._refresh_media_later)
        else:
            self.update_media()
            self.status.set_text('Could not confirm Stop. Check the current share in Mediaferry.')

    def _refresh_media_later(self):
        if not self.in_destruction():
            self.update_media()
        return False

    def update_media(self, *_):
        window = self.media_window
        external = None if window and window.phase not in ('idle', 'scanning') else self._external_media()
        self._displayed_media = external
        if external:
            window = None
        kvm = self.kvm_list.get_selected_row() if self.kvm else None
        visible = bool(window or external or kvm or (self.fleet and not self.application))
        self.media.set_visible(visible)
        self.stop_media.set_visible(bool((window and window.phase in ('connecting', 'live')) or external))
        client = window.client if window else None
        if client:
            target = client.target
            where = f'{client.workspace} on {client.host}'
        elif external and external['workspace'] and external['host']:
            target = external['target'] or self.fleet_target
            where = f'{external["workspace"]} on {external["host"]}'
        elif kvm:
            target = 'kvm'
            where = 'Mediaferry · ' + kvm.host.split('.')[0]
        else:
            target = self.fleet_target
            where = 'Mediaferry · Local devices'
        system = 'NanoKVM' if target == 'kvm' else 'Windows' if target == 'windows' else 'Linux'
        self.device_title.set_markup(f'<b>{GLib.markup_escape_text(where)}</b>')
        self.device_title.set_tooltip_text(where)
        selected = window.selected() if window and window.devices else {}
        ext_roles = set(external['roles']) if external else set()
        ext_devices = external['devices'] if external else {}
        labels = {'mic': f'Microphone to {system}…', 'speaker': f'{system} sound here…',
                  'camera': f'Camera to {system}…'}
        for role, button in self.device_buttons.items():
            state = self.device_states[role]
            button.set_label(labels[role])
            button.set_sensitive(bool(window or external or kvm or self.has_destination()))
            if role == 'camera':
                button.set_tooltip_text('Choose a camera for the attached computer.' if target == 'kvm' else
                                        'The host must configure a camera route to this Windows VM.'
                                        if target == 'windows' else 'Choose a camera for this Linux workspace.')
                button.set_visible(visible)
                state.set_visible(visible)
                for widget in (self.blurcam, self.blur_settings, self.blur_state):
                    widget.set_visible(visible and target != 'kvm')
            if role in selected:
                phase = {'idle': 'Selected', 'connecting': 'Connecting', 'live': 'Live', 'stopping': 'Stopping'}
                text = f'{phase[window.phase]} · {selected[role]["label"]}'
            elif role in ext_roles:
                phase = 'Connecting' if external['phase'] == 'connecting' else 'Live'
                device = ext_devices.get(role) or 'Active'
                text = f'{phase} · {device}'
            elif window and window.phase == 'scanning':
                text = 'Checking…'
            elif window and window.devices is not None and not window.devices.get(role):
                text = 'Unavailable'
            elif kvm and not kvm.usb and not (window or external):
                text = 'USB not ready'
            else:
                text = 'Off · Choose ' + {'mic': 'input', 'speaker': 'output', 'camera': 'camera'}[role]
            state.set_text(text)
            state.set_tooltip_text(text)
        # Set the destination-specific rows before mapping the provider probe.
        self.devices.set_visible(visible)

    def _media_destination(self):
        # A viewer pins its destination. Otherwise recheck the suggestion at
        # each action: a wake-up click can beat the pending GLib expiry timer.
        if self.kvm:
            row = self.kvm_list.get_selected_row()
            if row and (self.viewing or time.clock_gettime(time.CLOCK_BOOTTIME) < self._kvm_deadline):
                return not self.media_window or self.media_window.client.host == row.host
            if not self.cancel:
                self._show_kvms([])
                self.discover()
        if self.fleet and (self.viewing or self.current_destination()):
            return True
        if self.media_window:
            self.media_window.destroy()
        return False

    def open_media(self, _button=None, role='mic'):
        from fleet_media_window import INSTANCE_ERROR, MediaWindow, present_instance
        external = self._external_media()
        if self.media_window and (not external or self.media_window.phase not in ('idle', 'scanning')):
            self.media_window.present_window()
            self.media_window.focus_role(role)
            return
        if external and not (self.kvm or (self.fleet and self.has_destination())):
            self.update_media()
            if not present_instance():
                self.status.set_text(INSTANCE_ERROR)
            return
        if not self._media_destination():
            return
        from fleet_client import Tailnet
        from fleet_media_control import MediaController
        try:
            if self.kvm:
                from kvm_media import Client
                client = Client(self.kvm_list.get_selected_row().host)
            else:
                client = Tailnet(self.fleet_host.get_text().strip(), self.workspace.get_text().strip(), self.fleet_target)
        except ValueError as exc:
            self.status.set_text(str(exc))
            return

        def closed(_):
            self.media_window = None
            if not self.in_destruction():
                self.update_media()

        opened = present_instance(client)
        if opened is not None:
            self.update_media()
            if not opened:
                self.status.set_text(INSTANCE_ERROR)
            elif self.media_window:
                self.media_window.destroy()
            return

        # Independent toplevel: hiding the launcher for a viewer must not
        # hide the live capture indicator or block access to Stop.
        self.media_window = window = MediaWindow(client, MediaController(client),
                                                 available=self._media_destination, on_end=self._discard_stale_picker)
        window.connect('destroy', closed)
        if not window.owns_controls():
            window.destroy()
            self.status.set_text(INSTANCE_ERROR)
            return
        window.status.connect('notify::label', self.update_media)
        for choice in window.choices.values():
            choice.connect('changed', self.update_media)
        self.update_media()
        window.show_all()
        window.present()
        if self.kvm:
            window.discover()
        window.focus_role(role)

    def open_input(self, host, workspace, role):
        from fleet_client import Tailnet
        from fleet_keyboard import InputWindow
        try:
            client = Tailnet(host, workspace, self.fleet_target)
        except ValueError as exc:
            self.status.set_text(str(exc))
            return

        def closed(_):
            self.input_window = None

        self.input_window = window = InputWindow(client, pointing=role == 'mouse')
        window.set_transient_for(self.get_toplevel())
        window.set_destroy_with_parent(True)
        window.set_modal(True)
        window.connect('destroy', closed)
        window.show_all()
        window.present()

    def _viewer_controls(self):
        active = bool(self.viewing or self.app_views)
        self.hide_controls.set_visible(active)
        if not active and not self.get_toplevel().get_visible():
            self.get_toplevel().present()

    def choose_app(self, *_):
        # Keep the live desktop's destination, controls and paste grant locked.
        # Only the chosen app goes back to the launcher, which owns its lifetime.
        if self.app_picker:
            self.app_picker.present()
            return
        def closed(_):
            self.app_picker = None

        window = self.app_picker = Gtk.Window(title='Open an app window', transient_for=self.get_toplevel(),
                                              destroy_with_parent=True, default_width=480, border_width=16)

        window.connect('destroy', closed)
        picker = ReceivePanel(open_app=self._open_app)
        window.add(picker)
        if self.kind.get_active_id() == 'macos':
            picker.kind.set_active_id('macos-app')
            picker.direct.set_active(True)
            picker.host.set_text(self.host.get_text())
        elif self.windows:
            # A VM's SSH address belongs to its hypervisor, not its guest.
            picker.direct.set_active(True)
        elif self.kind.get_active_id() == 'fleet-windows':
            if self._suggestion:
                picker._show_offers([row for row in self.destinations if row[:2] == self._suggestion])
                if picker.destinations:
                    picker.offers.set_active(1)
            else:
                picker.fleet_host.set_text(self.fleet_host.get_text())
                picker.workspace.set_text(self.workspace.get_text())
        window.show_all()
        window.present()

    def _app_selected(self, *_):
        if not self.application:
            return
        selected = self.app_list.get_active_id() is not None
        self.watch.set_visible(selected and self.fleet)
        self.watch.set_active(False)
        self._watch_changed()

    def _watch_changed(self, *_):
        if not self.application:
            return
        watching = self.watch.get_active()
        installed = self.catalog.get_visible()
        selected = bool(self.catalog.choice if installed else self.app_list.get_active_id()) and not watching
        keyboard, mouse, clipboard, paste = self._launch_inputs or (True, True, self.fleet_target == 'windows', None)
        self.mouse.set_active(selected and mouse)
        self.keyboard.set_active(selected and keyboard)
        self.inputs.set_visible(selected)
        self.clipboard.set_active(selected and clipboard)
        self.clip_paste.set_active_id(paste or 'standard')
        self.update_clipboard()
        if installed:
            self.action.set_label('_Start or open app')
            self.action.set_sensitive(selected)
        else:
            self.action.set_label('_Watch window' if watching else '_Open window' if selected else '_Find windows')
        if watching:
            self.status.set_text('Starts view only. Closing while in control leaves the agent paused.')
        elif installed and selected:
            self.status.set_text('Opens an existing window if available. Uncheck Keyboard and Mouse for view only.')
        elif selected:
            self.status.set_text('Uncheck Keyboard and Mouse for view only.' if self._launch_inputs else
                                 'Keyboard and mouse enabled for this window. Uncheck both for view only.')
        elif installed:
            self.status.set_text('Choose an app. This list expires after 2 minutes.')

    def _app_host(self):
        if self.fleet:
            return self.fleet_host.get_text().strip()
        return (self.guest if self.fleet_target == 'windows' else self.host).get_text().strip()

    @staticmethod
    def _quality_changed(choice, other):
        if choice.get_active():
            other.set_active(False)

    def _take_quality(self):
        selected = self.low_bandwidth.get_active(), self.text_clarity.get_active()
        self.low_bandwidth.set_active(False)
        self.text_clarity.set_active(False)
        return selected

    def _switch_apps(self, *_):
        if self.app_request is not None:
            self.reset()
            self.status.set_text('Stopped waiting. Use Find windows to check what’s open.')
        elif self.find_apps.is_sensitive():
            self._query_apps(installed=not self.catalog.get_visible())

    def _app_inputs(self):
        keyboard = self.keyboard.get_active()
        clipboard = self.fleet_target == 'windows' and keyboard and self.clipboard.get_active()
        paste = (self.clip_paste.get_active_id() or 'standard') if clipboard else None
        return keyboard, self.mouse.get_active(), clipboard, paste

    def _query_apps(self, *, installed=False, launch=None):
        if self.fleet and not self.current_destination():
            return
        host = self._app_host()
        workspace = self.workspace.get_text().strip() if self.fleet else None
        target = self.fleet_target
        grants = self._app_inputs() if launch else None
        self.reset()
        request = self.app_request = object()
        self.action.set_sensitive(False)
        self.find_apps.set_label('_Cancel')
        if launch:
            self.settings.set_sensitive(False)
            self.status.set_text('Starting app… Cancel stops waiting, not the app.')
        else:
            self.status.set_text('Looking for installed apps…' if installed else 'Looking for windows…')

        def listed(items, error):
            if self.app_request is not request:
                return
            self.app_request = None
            self.settings.set_sensitive(True)
            self.action.set_sensitive(True)
            self.find_apps.set_label('Find _apps')
            if self.fleet and not self.current_destination():
                return
            if error is not None:
                self.status.set_text(f'{error} Use Find apps again to retry.' if launch else error)
            elif installed and items:
                self.catalog.populate(items)
                self.find_apps.set_label('_Find windows')
            elif installed:
                self.status.set_text('No installed apps found. Try Find windows instead.')
            elif not items:
                self.status.set_text('App started. Use Find windows to refresh when its window appears.' if launch else
                                     'No shareable windows. Check that the guest is unlocked.')
            else:
                self._launch_inputs = grants
                self.app_list.append_text('Choose a window')
                for item in items:
                    label = item['app'] + (' — ' + item['title'] if item['title'] else '')
                    self.app_list.append(item['id'], label)
                self.app_list.set_active(0)
                self.app_row.show()
                if launch and len(items) == 1:
                    self.app_list.set_active(1)
                    self._application_action()
                else:
                    self.status.set_text('App started. Choose which window to open.' if launch else
                                         'Choose a window, or find windows again to refresh.')

        def lookup():
            if self.app_request is not request:
                return
            try:
                if launch:
                    items = receiver.launch_app(host, workspace, target, launch)
                elif installed:
                    items = receiver.installed_apps(host, workspace, target)
                else:
                    items = receiver.app_windows(host, workspace, target)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                GLib.idle_add(listed, None, str(exc))
            else:
                GLib.idle_add(listed, items, None)

        threading.Thread(target=lookup, daemon=True).start()

    def _application_action(self):
        if self.fleet and not self.current_destination():
            return
        if self.catalog.get_visible():
            if token := self.catalog.choice:
                self._query_apps(launch=token)
            return
        token = self.app_list.get_active_id()
        if not token:
            self._query_apps()
            return

        keyboard, mouse, clipboard, paste_mode = self._app_inputs()
        workspace = self.workspace.get_text().strip() if self.fleet else None
        selection = (self._app_host(), workspace, self.fleet_target, token, keyboard, mouse,
                     self.app_list.get_active_text(), clipboard, paste_mode, *self._take_quality(),
                     self.watch.get_active())
        if self.open_app:
            self.open_app(*selection)
            self.get_toplevel().destroy()
            return
        self._launch_inputs = None
        self.app_list.set_active(0)
        self.status.set_text('Choose another window or find windows again to refresh.')
        self._open_app(*selection)

    def _open_app(self, host, workspace, target, token, keyboard, mouse, label,
                  clipboard=False, paste_mode=None, low_bandwidth=False, text_clarity=False, show=False):
        cancel = threading.Event()
        row = Gtk.Box(spacing=8)
        state = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, max_width_chars=38)
        state.set_text(f'Opening {label}…')
        stop = Gtk.Button(label='Cancel')
        row.pack_start(state, True, True, 0)
        row.add(stop)
        self.add(row)
        self.app_views[cancel] = row
        row.show_all()
        self._viewer_controls()

        def disconnect(_):
            cancel.set()
            stop.set_sensitive(False)

        disconnect_id = stop.connect('clicked', disconnect)

        def ready():
            if not cancel.is_set():
                state.set_text(f'F8 take · F9 return · {label} on {host}' if show else
                               receiver.app_label(label, host, keyboard, mouse))
                state.set_tooltip_text(state.get_text())
                stop.set_label('Disconnect')

        def finished(error):
            if not self.app_views.pop(cancel, None):
                return
            self._viewer_controls()
            if error and not cancel.is_set() and self.cancel:
                # A failed app must not replace the desktop's connection state.
                state.set_text(f'{label}: {error}')
                state.set_tooltip_text(state.get_text())
                stop.disconnect(disconnect_id)
                stop.set_label('Dismiss')
                stop.connect('clicked', lambda *_: row.destroy())
            else:
                row.destroy()
                if error and not cancel.is_set():
                    self.status.set_text(f'{label}: {error}')

        def view():
            error = None
            try:
                on_paste = (lambda s: GLib.idle_add(self.paste_state, s)) if clipboard and not self.cancel else None
                receiver.connect_app(host, workspace, target, token, keyboard, mouse, cancel,
                                     lambda: GLib.idle_add(ready),
                                     clipboard=clipboard, on_paste=on_paste, paste_mode=paste_mode,
                                     low_bandwidth=low_bandwidth, text_clarity=text_clarity, show=show)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                error = str(exc)
            GLib.idle_add(finished, error)

        threading.Thread(target=view).start()

    def shutdown(self, *_):
        self.clip_request = self.blur_request = self.app_request = None
        self._cancel_discovery()
        for cancel in self.app_views:
            cancel.set()
        self.app_views.clear()
        if self.app_picker:
            self.app_picker.destroy()
        if self.input_window:
            self.input_window.destroy()
        if self.media_window:
            self.media_window.destroy()
        if self._expiry:
            GLib.source_remove(self._expiry)
            self._expiry = None
        if self.cancel:
            self.cancel.set()
            self.cancel = None

    def submit(self, sender=None):
        if not self.action.get_sensitive() or self.input_window:
            return
        if self.cancel:
            self.cancel.set()
            self.action.set_sensitive(False)
            self.status.set_text('Disconnecting…')
            return
        if self.application:
            if not self.catalog.get_visible() or sender is self.action:
                self._application_action()
            return
        windows, fleet, kvm = self.windows, self.fleet, self.kvm
        keyboard = not (fleet or windows or kvm) or self.keyboard.get_active()
        mouse = not (fleet or windows or kvm) or self.mouse.get_active()
        if kvm:
            selected = self.kvm_list.get_selected_row()
            if not selected or time.clock_gettime(time.CLOCK_BOOTTIME) >= self._kvm_deadline:
                self._show_kvms([])
                self.discover()
                return
            self._cancel_discovery()
            host = selected.host
            keyboard, mouse = selected.usb and keyboard, selected.usb and mouse
            target = label = 'physical computer'
        elif fleet:
            if not self.current_destination():
                return
            host = self.fleet_host.get_text().strip()
            target = self.workspace.get_text().strip()
            role = self.use.get_active_id()
            if role != 'display':
                self.open_input(host, target, role)
                return
            fleet_target = self.fleet_target
            resume = self.resume.get_active()
            self.resume.set_active(False)  # One connection attempt, even on refusal or cancellation.
            label = receiver.fleet_label(target, keyboard, mouse, fleet_target)
        else:
            host = self.host.get_text().strip()
            target = self.domain.get_text().strip() if windows else self.output.get_active_text()
            label = receiver.fleet_label(target, keyboard, mouse, 'windows') if windows else target
        low_bandwidth, text_clarity = self._take_quality()
        clipboard = self.clip_box.get_visible() and self.clipboard.get_active()
        paste_mode = (self.clip_paste.get_active_id() or 'standard') if clipboard else None
        self.clip_request = None
        if clipboard:
            self.paste_state('checking')
        self.cancel = cancel = threading.Event()
        self.settings.set_sensitive(False)
        self.status.set_text(f'Connecting to {label} on {host}…' if target else f'Looking for displays on {host}…')
        self.action.set_label('_Cancel' if target else '_Find displays')
        self.action.set_sensitive(bool(target))

        def connected():
            if self.cancel is cancel and not cancel.is_set():
                self.viewing = True
                self.add_app.show()
                self._viewer_controls()
                # On tiling desktops the launcher can cover the viewer or take
                # half the workspace. Reopening Screenferry still offers Send.
                if self.get_mapped():
                    self.get_toplevel().hide()
                self.action.set_label('_Disconnect')
                self.status.set_text(f'Connected to {label} on {host}. F11 toggles full screen. Close the viewer to disconnect.')

        def paste_changed(state):
            if self.cancel is cancel and not cancel.is_set() and clipboard:
                self.paste_state(state)

        def on_paste(state):
            GLib.idle_add(paste_changed, state)

        def finish(names, error):
            if self.cancel is not cancel:
                return
            self.cancel = None
            self.viewing = False
            self.add_app.hide()
            self.settings.set_sensitive(True)
            self.update_clipboard()
            self.action.set_sensitive(True)
            if names:
                for name in names:
                    self.output.append_text(name)
                self.output.set_active(0)
                self.displays.show()
                self.status.set_text('Your keyboard and pointer control the remote desktop while the viewer has focus.')
                self.action.set_label('_Connect')
            else:
                if kvm:
                    self.reset()
                    self.discover()
                elif error and not windows:
                    self.reset()
                elif target:
                    self.action.set_label('_Connect')
                if fleet:
                    suggestion = self._suggestion
                    self._clear_missing_suggestion()
                    self.status.set_text(f'Disconnected from {label} on {host}.' + (f' {error}' if error else ''))
                    if suggestion and self._suggestion is None:
                        self._renew_suggestion(restore=suggestion)
                else:
                    self.status.set_text(error or 'Disconnected.')
                self._viewer_controls()

        def work():
            error = names = None
            try:
                if kvm:
                    receiver.connect_kvm(host, keyboard, mouse, cancel, lambda: GLib.idle_add(connected))
                elif fleet:
                    receiver.connect_fleet(host, target, keyboard, mouse, cancel, lambda: GLib.idle_add(connected),
                                           target=fleet_target, resume=resume, clipboard=clipboard,
                                           on_paste=on_paste, paste_mode=paste_mode,
                                           reconnect=(fleet_target == 'windows'), low_bandwidth=low_bandwidth,
                                           text_clarity=text_clarity)
                elif target:
                    receiver.connect(host, target, windows, cancel, lambda: GLib.idle_add(connected),
                                     keyboard=keyboard, mouse=mouse, clipboard=clipboard,
                                     on_paste=on_paste, paste_mode=paste_mode, low_bandwidth=low_bandwidth,
                                     text_clarity=text_clarity)
                else:
                    names = receiver.displays(host)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                error = str(exc) if not cancel.is_set() else None
            GLib.idle_add(finish, names, error)

        threading.Thread(target=work, daemon=not target).start()
