"""The command line: `metadata` and `op <OPERATION>`. Stdout carries only the answer."""

from __future__ import annotations

import json
import os
import sys
import traceback
from collections.abc import Mapping, Sequence
from typing import Any, BinaryIO, TextIO

from . import config as config_module
from . import protocol, router
from .codehost import StockError
from .config import Config, ConfigError

USAGE = "usage: archon_forge [--config PATH] (metadata | op OPERATION)"
DEFAULT_IDENTITY = {"name": "forge-tracker", "version": "1", "forge": "tracker"}


def metadata_document(
    config: Config, backends: Mapping[str, router.Backend]
) -> dict[str, Any]:
    """The plugin metadata. Identity, version and token names come from the stock plugin when there is one:
    the host checks a `resolve` answer against them, and a pass-through returns the stock plugin's own."""
    document: dict[str, Any] = {
        "protocol": protocol.PROTOCOL,
        **DEFAULT_IDENTITY,
        "hosts": list(config.hosts),
        "capabilities": sorted(router.advertised_capabilities(backends)),
        "token_env": [],
    }
    if config.github_plugin:
        stock = backends[router.CODE_HOST].metadata()  # type: ignore[attr-defined]
        for key in ("name", "version", "forge"):
            document[key] = stock[key]
        document["token_env"] = list(stock.get("token_env", []))
        if "pr.merge" in document["capabilities"] and isinstance(
            stock.get("mutationConditions"), dict
        ):
            document["mutationConditions"] = stock["mutationConditions"]
    return document


def _parse(argv: Sequence[str]) -> tuple[str | None, list[str]] | None:
    args, path = list(argv), None
    if args[:1] == ["--config"] and len(args) >= 2:
        path, args = args[1], args[2:]
    if args == ["metadata"] or (len(args) == 2 and args[0] == "op" and args[1]):
        return path, args
    return None


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    stderr: TextIO | None = None,
    env: Mapping[str, str] | None = None,
    transport: Any = None,
    ci_http: Any = None,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    stdin, stdout = stdin or sys.stdin.buffer, stdout or sys.stdout.buffer
    stderr, env = stderr or sys.stderr, os.environ if env is None else env
    parsed = _parse(argv)
    if parsed is None:
        stderr.write(USAGE + "\n")
        return 2
    path, args = parsed
    raw = stdin.read() if args[0] == "op" else b""
    try:
        config = config_module.load(path, env)
    except ConfigError as error:
        return _config_failed(args, raw, error, stdout, stderr)
    backends = router.build(config, transport=transport, env=env, ci_http=ci_http)
    if args[0] == "metadata":
        try:
            stdout.write(protocol.encode(metadata_document(config, backends)) + b"\n")
        except StockError as error:
            stderr.write(f"cannot build the plugin metadata: {error}\n")
            return 1
        return 0
    try:
        reply = router.dispatch(backends, args[1], raw, config.allowed_operations)
    except Exception as error:  # noqa: BLE001  (stdout must still carry a valid answer)
        # The type and the frames only: an exception's text could carry a request's content.
        stderr.write(
            f"internal error: {type(error).__name__}\n{''.join(traceback.format_tb(error.__traceback__))}"
        )
        request = _safe_request(raw)
        reply = protocol.failure(
            request,
            args[1],
            kind="forge_error",
            message="the plugin failed while handling the request",
            outcome=protocol.OUTCOME_UNKNOWN,
        )
    stdout.write(reply.stdout)
    if reply.stderr:
        stderr.write(reply.stderr.decode("utf-8", "replace"))
    return reply.code


def _safe_request(raw: bytes) -> dict:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _config_failed(
    args: list[str], raw: bytes, error: ConfigError, stdout: BinaryIO, stderr: TextIO
) -> int:
    stderr.write(f"forge plugin configuration error: {error}\n")
    if args[0] == "metadata":
        return 1
    request = _safe_request(raw)
    stdout.write(
        protocol.failure(
            request,
            args[1],
            kind="forge_error",
            message=f"the plugin's configuration is not usable: {error}",
        ).stdout
    )
    return 1
