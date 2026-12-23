"""The code host backend: a pass-through to the stock GitHub plugin.

An operation is forwarded unchanged: the same stdin goes to `<stock> op <OPERATION>` and the child's
stdout and exit code come back byte for byte. The stock plugin's own `metadata` is read once per run to
learn what it really supports; an operation it lacks is `unsupported_op`, never forwarded. One operation can be held
back: `pr.ready`, when the configuration sets `max_changes_in_ci` (`ci_slots.py`).

The child gets a short environment: the same allow-list Archon gives a plugin, plus the one token and the
server URL the stock plugin reads. Nothing else of ours reaches it. Its stderr comes back with the token
value replaced by [REDACTED].
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Mapping
from typing import Any

from . import ci_slots, protocol
from .config import Config
from .protocol import OUTCOME_UNKNOWN, OpError, Reply
from .transport import Http, UrllibHttp

# The names Archon itself lets through to a plugin, plus the two the stock plugin reads.
SAFE_ENV = {"PATH", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "TEMP", "TMP", "HOME", "USERPROFILE", "HOMEDRIVE",
            "HOMEPATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"}  # fmt: skip
CHILD_EXTRA = {"ARCHON_FORGE_TOKEN", "GITHUB_URL"}
METADATA_TIMEOUT = 10.0


class StockError(Exception):
    """The stock plugin could not be started or read. The text never holds the child's output."""


def child_env(env: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k.upper() in SAFE_ENV or k in CHILD_EXTRA}


def run_child(
    path: str, args: list[str], stdin: bytes, env: Mapping[str, str], timeout: float
) -> tuple[bytes, bytes, int]:
    """Run the stock plugin in this plugin's process group; on a timeout kill the child. Raises StockError or TimeoutError."""
    try:
        proc = subprocess.Popen(
            [path, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env(env),
        )  # no new session: the child stays in the group Archon kills when it cancels this plugin
    except OSError:
        raise StockError("the stock code host plugin could not be started") from None
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()  # the child only: its group is ours too
        proc.wait()  # not communicate(): a grandchild that holds the pipes would hold this call with them
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        raise TimeoutError from None
    return out, err, proc.returncode


class CodeHostBackend:
    def __init__(
        self, config: Config, env: Mapping[str, str], http: Http | None = None
    ):
        self._config = config
        self._http: Http = http if http is not None else UrllibHttp()
        self._path, self._timeout, self._env = (
            config.github_plugin,
            config.child_timeout,
            env,
        )
        self._metadata: dict[str, Any] | None = None
        self._spent = 0.0  # seconds the metadata read and the CI count took: out of the operation's own budget
        self.metadata_error: str | None = None

    def metadata(self) -> dict[str, Any]:
        """The stock plugin's metadata, read once. Raises StockError when it cannot be read or is not protocol 1."""
        if self._metadata is None:
            if not self._path:
                raise StockError("no stock code host plugin is configured")
            started = time.monotonic()
            try:
                out, _, code = run_child(
                    self._path, ["metadata"], b"", self._env, METADATA_TIMEOUT
                )
                self._spent = time.monotonic() - started
                meta = json.loads(out.decode("utf-8")) if code == 0 else None
            except TimeoutError:
                raise StockError(
                    "the stock code host plugin did not answer `metadata` in time"
                ) from None
            except (ValueError, UnicodeDecodeError):
                meta = None
            if not (
                isinstance(meta, dict)
                and meta.get("protocol") == protocol.PROTOCOL
                and isinstance(meta.get("capabilities"), list)
            ):
                raise StockError(
                    "the stock code host plugin's `metadata` is not a protocol 1 document"
                )
            self._metadata = meta
        return self._metadata

    @property
    def advertised(self) -> frozenset[str]:
        """What this backend can answer: the stock plugin's own capabilities, limited to the operations this
        backend owns. With no stock plugin, nothing. When the stock plugin cannot be read the answer is not
        known, so every owned operation passes the gate and `handle` reports the real failure."""
        from .router import CODE_HOST, ROUTES, SUBJECT_OPS

        owned = {op for op, backend in ROUTES.items() if backend == CODE_HOST} | set(
            SUBJECT_OPS
        )
        if not self._path:
            return frozenset()
        try:
            caps = {c for c in self.metadata()["capabilities"] if isinstance(c, str)}
        except StockError as error:
            self.metadata_error = str(error)
            return frozenset(owned)
        tokens = {
            c
            for c in caps
            if ":" in c and c.split(":", 1)[0] in owned and c.split(":", 1)[0] in caps
        }
        return frozenset((caps & owned) | tokens)

    def _redact(self, data: bytes) -> bytes:
        token = self._env.get("ARCHON_FORGE_TOKEN", "")
        if not token:
            return data
        text = data.decode("utf-8", "replace")
        for form in {token, json.dumps(token)[1:-1]}:
            text = text.replace(form, "[REDACTED]")
        return text.encode("utf-8")

    def _hold_ready(self, request: dict) -> Reply | None:
        """The answer when `pr.ready` must wait: too many pull requests in CI, or their number is not known."""
        limit = self._config.max_changes_in_ci
        if limit is None:
            return None
        started = time.monotonic()
        try:
            busy = ci_slots.others_in_ci(
                request,
                self._config,
                self._env.get("ARCHON_FORGE_TOKEN", ""),
                self._http,
                (self._timeout - self._spent) / 2,  # the rest is for the operation
            )
        except OpError as error:
            return protocol.failure(
                request,
                "pr.ready",
                kind="unavailable",
                message="nothing was written: the pull requests in CI could not be counted "
                f"({error.message}); try again",
            )
        self._spent += time.monotonic() - started
        if len(busy) < limit:
            return None
        numbers = ", ".join(f"#{n}" for n in sorted(busy))
        return protocol.failure(
            request,
            "pr.ready",
            kind="rate_limited",
            message=f"not now, nothing was written: {len(busy)} other pull request(s) of this account are being "
            f"checked ({numbers}) and the limit is {limit}; try again in 10 minutes",
        )

    def handle(self, op: str, raw: bytes, request: dict | None) -> Reply:
        shape = request or {}
        try:
            self.metadata()
            held = self._hold_ready(shape) if op == "pr.ready" else None
            if held is not None:
                return held
            out, err, code = run_child(
                self._path or "",
                ["op", op],
                raw,
                self._env,
                max(1.0, self._timeout - self._spent),
            )
        except StockError as error:
            return protocol.failure(
                shape, op, kind="forge_error", message=str(error)
            )  # nothing started: nothing written
        except TimeoutError:
            return protocol.failure(
                shape,
                op,
                kind="timeout",
                message="the stock code host plugin did not answer in time",
                outcome=OUTCOME_UNKNOWN,
            )
        err = self._redact(err)
        if code not in (0, 1):
            reply = protocol.failure(
                shape,
                op,
                kind="forge_error",
                message="the stock code host plugin failed",
                exit_code=code,
                outcome=OUTCOME_UNKNOWN,
            )
            return Reply(reply.stdout, reply.code, err)
        return Reply(out, code, err)
