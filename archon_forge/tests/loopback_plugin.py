"""TEST ONLY: `plugin.py` with the tests' loopback origin rule (`loopback_rule.py`), for the tests that run the plugin as a
child process against a fake YouTrack on 127.0.0.1. No configuration or documentation names this file."""

import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE))

import loopback_rule

loopback_rule.install()

from archon_forge.cli import main

raise SystemExit(main())
