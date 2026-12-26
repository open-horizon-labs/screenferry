"""Vision Pro requests individual Linux app surfaces, never a generic display."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class SpatialRoute(unittest.TestCase):
    def test_explicit_roles_and_bound_data(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'spatial-route'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', '-I', str(Path(__file__).resolve().parents[1]),
                            '-x', 'c', '-', '-o', binary], check=True, text=True, input=r'''
#include <assert.h>
#include "ipados/SpatialRoute.h"
int main(void) {
    char line[256];
    const char *ticket="0123456789abcdef0123456789abcdef";
    assert(SFSpatialDisplay(line,sizeof line,"seat-1",0,NULL));
    assert(!strcmp(line,"TAILNET CONTROL seat-1 linux display,spatial\n"));
    assert(SFSpatialDisplay(line,sizeof line,"seat-1",SFTrackpad,NULL));
    assert(!strcmp(line,"TAILNET CONTROL seat-1 linux display,spatial,trackpad\n"));
    assert(SFSpatialDisplay(line,sizeof line,"seat-1",SFTrackpad,ticket));
    assert(!strcmp(line,"TAILNET DATA seat-1 linux 0123456789abcdef0123456789abcdef\n"));
    assert(!SFSpatialDisplay(line,sizeof line,"seat-1",SFKeyboard|SFTrackpad,NULL));
    assert(!SFSpatialDisplay(line,sizeof line,"seat-1",SFMouse,NULL));
    assert(!SFSpatialDisplay(line,sizeof line,"seat-1 linux",0,NULL));
    assert(!SFSpatialDisplay(line,sizeof line,"seat-1",0,"not-a-ticket"));
    assert(!SFSpatialDisplay(line,12,"seat-1",0,NULL));
    assert(!SFSpatialDisplay(line,12,"seat-1",0,ticket));
}
''')
            subprocess.run([binary], check=True)
