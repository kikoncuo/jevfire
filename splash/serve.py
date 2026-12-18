"""`splash serve` with the label-score route (label_scores.py): runs Splash's own launcher, and swaps only the
server's `-m server.server` for the same module run after the add-on patched judgments."""

import os
import runpy
import sys

ADDON = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("SPLASH_ROOT", "/opt/homebrew/opt/splash/libexec")
sys.path.insert(0, ROOT + "/install")
sys.path.insert(0, ROOT)
real_execve = os.execve
CODE = (
    "import sys, runpy; sys.path.insert(0, %r); import label_scores; from server.dialects import scoring; "
    "scoring.post_judgments = label_scores.wrap(scoring.post_judgments); "
    "runpy.run_module('server.server', run_name='__main__', alter_sys=True)"
) % ADDON


def execve(path, argv, env):
    if "server.server" in argv:
        i = argv.index("-m")
        argv = argv[:i] + ["-c", CODE] + argv[i + 2 :]
    return real_execve(path, argv, env)


os.execve = execve
sys.argv = ["splash"] + sys.argv[1:]
runpy.run_path(ROOT + "/install/launcher.py", run_name="__main__")
