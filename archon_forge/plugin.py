"""Entry point for a config that names a script: `command: python3`, `args: [<this file>, --config, <file>]`.

The repository root goes on the path so the package imports without `-m` and without a working directory.
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from archon_forge.cli import main

raise SystemExit(main())
