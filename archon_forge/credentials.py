"""The tracker token: read from a file named in the configuration, checked before use.

Archon hands a plugin one token, `ARCHON_FORGE_TOKEN`, and the stock GitHub plugin needs it. The tracker
needs a second secret and the contract has no channel for it, so it comes from a file: a regular file (no
symlink), owned by the user running the plugin, not readable by group or others, in a directory that group and
others cannot write, short, one line of printable ASCII. Every token the plugin holds, the tracker's and TeamCity's,
is read here and nowhere else. The token is returned to the caller and goes into one Authorization header. It is never put in an
argument list, a log line, an error text or an answer.
"""

from __future__ import annotations

from .fileguard import OWNER_ONLY, FileProblem, read_checked
from .protocol import OpError

MAX_BYTES = 4096
TRACKER = "the tracker token file"


def _refuse(reason: str, what: str) -> OpError:
    return OpError("no_credential", f"{what} is not usable: {reason}")


def read_token(path: str, what: str = TRACKER) -> str:
    """The token in the file at `path`. `what` names the file in an error ("the TeamCity token file"), never a path."""
    try:
        data = read_checked(path, max_bytes=MAX_BYTES, forbid_mode=OWNER_ONLY)
    except FileProblem as problem:
        raise _refuse(str(problem), what) from None
    try:
        token = data.decode("ascii").strip()
    except UnicodeDecodeError:
        raise _refuse(
            "it holds characters that are not printable ASCII", what
        ) from None
    if not token or not token.isprintable() or any(c.isspace() for c in token):
        raise _refuse("it is empty or holds whitespace inside the token", what)
    return token
