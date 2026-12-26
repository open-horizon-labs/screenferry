"""Start the stock camera portal on a private session bus, then run the meeting app.

Browsers only take PipeWire cameras through xdg-desktop-portal. fleet_meeting runs
this inside the meeting sandbox: the bus, permission store and portal are private
to the app, see only the graph named by PIPEWIRE_REMOTE and end with the sandbox.
The one backend is the stock GTK one, selected for the Access interface only,
which the camera portal requires: no screen sharing, file dialogs or secrets.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


PORTAL = '/usr/lib/xdg-desktop-portal'
STORE = '/usr/lib/xdg-permission-store'
ACCESS = '/usr/lib/xdg-desktop-portal-gtk'
# Ids browsers register with the portal. Any other app gets the stock consent dialog.
_BROWSERS = ('', 'google-chrome', 'chromium', 'firefox')
# No <servicedir>: nothing on this bus can be activated.
_BUS = '''<busconfig>
  <type>session</type>
  <listen>unix:path={}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
'''


def missing():
    return [tool for tool in ('dbus-daemon', 'gdbus', PORTAL, STORE, ACCESS) if not shutil.which(tool)]


def main(command):
    with tempfile.TemporaryDirectory(prefix='sfp-', dir=os.environ['XDG_RUNTIME_DIR']) as scratch:
        scratch = Path(scratch)
        config = scratch / 'bus.conf'
        config.write_text(_BUS.format(scratch / 'bus'))
        portals = scratch / 'config' / 'xdg-desktop-portal'
        portals.mkdir(parents=True)
        (portals / 'portals.conf').write_text('[preferred]\ndefault=none\norg.freedesktop.impl.portal.Access=gtk\n')
        bus = f"unix:path={scratch / 'bus'}"
        services = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=bus, XDG_CONFIG_HOME=str(scratch / 'config'),
                        XDG_DATA_HOME=str(scratch / 'data'), XDG_CURRENT_DESKTOP='none',
                        # Every connection the portal opens or hands out is held until
                        # the binder has granted it the camera.
                        PIPEWIRE_REMOTE=os.environ['PIPEWIRE_REMOTE'] + '-portal')

        def call(*argv):
            subprocess.run(['gdbus', *argv], env=services, check=True, timeout=10, stdout=subprocess.DEVNULL)

        daemons = [subprocess.Popen(['dbus-daemon', f'--config-file={config}', '--nofork', '--nopidfile'])]
        try:
            deadline = time.monotonic() + 5
            while not (scratch / 'bus').exists():
                if daemons[0].poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('private session bus did not start')
                time.sleep(.02)
            daemons.append(subprocess.Popen([STORE], env=services))
            call('wait', '--session', '--timeout', '5', 'org.freedesktop.impl.portal.PermissionStore')
            # --pipewire-camera is the consent for this one private source; the
            # browser still asks each site before using it.
            for app in _BROWSERS:
                call('call', '--session', '--dest', 'org.freedesktop.impl.portal.PermissionStore',
                     '--object-path', '/org/freedesktop/impl/portal/PermissionStore',
                     '--method', 'org.freedesktop.impl.portal.PermissionStore.SetPermission',
                     'devices', 'true', 'camera', app, "['yes']")
            daemons.append(subprocess.Popen([ACCESS], env=services))
            call('wait', '--session', '--timeout', '10', 'org.freedesktop.impl.portal.desktop.gtk')
            daemons.append(subprocess.Popen([PORTAL], env=services))
            call('wait', '--session', '--timeout', '10', 'org.freedesktop.portal.Desktop')
            return subprocess.call(command, env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=bus))
        finally:
            for daemon in reversed(daemons):
                daemon.terminate()
            for daemon in daemons:
                daemon.wait()


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
