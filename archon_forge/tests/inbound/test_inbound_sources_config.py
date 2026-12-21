"""archon_forge/inbound/sources_config.py: the ARCHON_WEBHOOK_SOURCES file for observe mode."""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "inbound"))
import sources_config as sc

MODULE = "/opt/archon/Archon/packages/adapters/dist/github-source-plugin.mjs"
REPO = {"host": "github.com", "path": "acme/widgets"}


def event(binding_id, selector, **more):
    return {
        "bindingId": binding_id,
        "hostId": "host-a",
        "runAsUserId": "2a568f73-e217-40ca-b17d-a784d19fd43a",
        "resource": f"sdlc:github.com/acme/widgets:{binding_id}",
        "overlap": "queue",
        "launch": {
            "cwd": "/opt/example/w",
            "workflowName": "archon-intake",
            "inputs": {},
        },
        "selector": {**selector, "repository": REPO},
        "inputMapping": {"number": {"source": "field", "field": "subject.number"}},
        **more,
    }


OPENED = event(
    "intake", {"kind": "issue.lifecycle", "actions": ["opened", "edited", "reopened"]}
)
LABEL = event(
    "labels",
    {
        "kind": "label.changed",
        "actions": ["added"],
        "predicates": [{"field": "label.name", "in": ["archon-triage"]}],
    },
)
CHECKS = event(
    "checks",
    {"kind": "check.changed", "actions": ["changed"]},
    wake={
        "workflow": "archon-merge-queue",
        "wait": "checks",
        "about": {"field": "check.revision"},
    },
)
REVIEW = event("review", {"kind": "review.changed", "actions": ["submitted"]})
COMMENT = event("comment", {"kind": "comment.changed", "actions": ["created"]})
FIRE = {"bindingId": "x-fire", "launch": {"cwd": "/opt/example/w", "workflowName": "w"}}
TIMER = {**FIRE, "bindingId": "x-timer", "schedule": {"intervalSeconds": 1800}}


def test_builds_the_entry_the_loader_reads():
    config = sc.build_sources_config(module=MODULE, bindings=[OPENED, LABEL, CHECKS])
    assert config == {
        "version": 1,
        "sources": [
            {
                "sourceInstanceId": "github-production",
                "module": MODULE,
                "observe": {"everySeconds": 60},
                "config": {
                    "version": 1,
                    "host": "github.com",
                    "bindings": [OPENED, LABEL, CHECKS],
                },
            }
        ],
    }


def test_never_names_a_webhook_secret_because_observe_labels_need_none():
    # github/source-plugin.ts:388-396 and :505: a source with webhookSecretEnv observes no
    # opened issue and no label.
    config = sc.build_sources_config(module=MODULE, bindings=[LABEL])
    assert "webhookSecretEnv" not in json.dumps(config)


@pytest.mark.parametrize("seconds", [14, 0, -1, 60.5, True, "60", None])
def test_every_seconds_is_an_integer_of_at_least_15(seconds):
    with pytest.raises(sc.ConfigError):
        sc.build_sources_config(module=MODULE, bindings=[LABEL], every_seconds=seconds)


def test_every_seconds_15_is_accepted():
    config = sc.build_sources_config(module=MODULE, bindings=[LABEL], every_seconds=15)
    assert config["sources"][0]["observe"] == {"everySeconds": 15}


@pytest.mark.parametrize("module", ["relative/plugin.mjs", "", "plugin.mjs"])
def test_the_module_path_must_be_absolute(module):
    with pytest.raises(sc.ConfigError):
        sc.build_sources_config(module=module, bindings=[LABEL])


def test_duplicate_binding_ids_and_non_event_bindings_are_refused():
    with pytest.raises(sc.ConfigError):
        sc.build_sources_config(module=MODULE, bindings=[LABEL, LABEL])
    with pytest.raises(sc.ConfigError):
        sc.build_sources_config(module=MODULE, bindings=[FIRE])


def test_source_instance_id_follows_the_loaders_pattern():
    for bad in ["", "-x", "a b", "a/b"]:
        with pytest.raises(sc.ConfigError):
            sc.build_sources_config(
                module=MODULE, bindings=[LABEL], source_instance_id=bad
            )


def test_generation_is_deterministic():
    one = sc.render(sc.build_sources_config(module=MODULE, bindings=[LABEL, CHECKS]))
    two = sc.render(sc.build_sources_config(module=MODULE, bindings=[LABEL, CHECKS]))
    assert one == two and one.endswith("\n")


def test_load_bindings_takes_event_files_and_skips_the_rest(tmp_path):
    for name, body in {
        "b-labels.json": LABEL,
        "a-intake.json": OPENED,
        "c-fire.json": FIRE,
        "d-timer.json": TIMER,
    }.items():
        (tmp_path / name).write_text(json.dumps(body))
    (tmp_path / "notes.txt").write_text("ignored")
    bindings, skipped = sc.load_bindings(tmp_path)
    assert [b["bindingId"] for b in bindings] == ["intake", "labels"]  # file-name order
    assert skipped == ["c-fire.json", "d-timer.json"]


def wrapped(binding, **more):
    """An event file as `archon pack bindings` writes it since 0.19 (cli/src/commands/pack.ts:283-298)."""
    return {
        "version": 1,
        "pack": {
            "key": "sdlc",
            "repository": "github.com/acme/widgets",
            "binding": binding["bindingId"],
        },
        "binding": binding,
        **more,
    }


def trigger_file(binding_id, **more):
    """A 0.19+ timer, fire-only, run-ended or asks-settled file: it carries sourceInstanceId (pack.ts:144-156, :239-247)."""
    return {
        "version": 1,
        "sourceInstanceId": binding_id,
        "binding": {"bindingId": binding_id, "launch": {"workflowName": "w"}},
        "pack": {
            "key": "sdlc",
            "repository": "github.com/acme/widgets",
            "binding": binding_id,
        },
        **more,
    }


def test_load_bindings_unwraps_the_0_19_event_file_and_keeps_the_bare_one(tmp_path):
    for name, body in {
        "a-intake.json": wrapped(OPENED),
        "b-labels.json": LABEL,  # the bare binding, as 0.15 to 0.18 wrote it
        "c-fire.json": FIRE,
        "d-timer.json": TIMER,
        "e-fire-new.json": trigger_file("e-fire"),
        "f-run-ended-new.json": trigger_file(
            "f-ended", on={"runEnded": {"workflow": "w"}}
        ),
    }.items():
        (tmp_path / name).write_text(json.dumps(body))
    bindings, skipped = sc.load_bindings(tmp_path)
    assert bindings == [
        OPENED,
        LABEL,
    ]  # the binding alone: no version, pack or envelope
    assert skipped == [
        "c-fire.json",
        "d-timer.json",
        "e-fire-new.json",
        "f-run-ended-new.json",
    ]


def test_main_writes_only_the_binding_of_a_wrapped_file(tmp_path):
    bindings_dir = tmp_path / "bindings"
    bindings_dir.mkdir()
    (bindings_dir / "a.json").write_text(json.dumps(wrapped(LABEL)))
    out = tmp_path / "sources.json"
    assert (
        sc.main(
            ["--bindings-dir", str(bindings_dir), "--module", MODULE, "--out", str(out)]
        )
        == 0
    )
    written = json.loads(out.read_text())["sources"][0]["config"]["bindings"]
    assert written == [
        LABEL
    ]  # the plugin's binding schema is strict: no `pack` may reach it
    assert "pack" not in written[0]


@pytest.mark.parametrize(
    ("document", "says"),
    [
        (wrapped(FIRE), "selector"),  # an envelope whose binding is not an event binding
        ({**wrapped(LABEL), "binding": "labels"}, "selector"),
        ({**wrapped(LABEL), "binding": None}, "selector"),
        ({**wrapped(LABEL), "version": 2}, "version"),
        ({**wrapped(LABEL), "version": True}, "version"),
        ({**wrapped(LABEL), "version": "1"}, "version"),
        ({"version": 1, "binding": LABEL}, "pack"),
        ({"binding": LABEL}, "version"),
        ({**wrapped(LABEL), "pack": "sdlc"}, "pack"),
        (wrapped(LABEL, extra=1), "extra"),
        (wrapped(LABEL, selector=LABEL["selector"]), "selector"),
        ({k: v for k, v in LABEL.items() if k != "inputMapping"}, "inputMapping"),
        ({k: v for k, v in LABEL.items() if k != "selector"}, "selector"),
    ],
)  # fmt: skip
def test_load_bindings_refuses_an_event_file_in_neither_form(tmp_path, document, says):
    (tmp_path / "a-good.json").write_text(json.dumps(wrapped(OPENED)))
    (tmp_path / "b-bad.json").write_text(json.dumps(document))
    with pytest.raises(sc.ConfigError) as refused:
        sc.load_bindings(tmp_path)
    assert "b-bad.json" in str(refused.value)
    assert says in str(refused.value)


def test_main_refuses_an_event_file_in_neither_form_and_writes_nothing(
    tmp_path, capsys
):
    bindings_dir = tmp_path / "bindings"
    bindings_dir.mkdir()
    (bindings_dir / "a.json").write_text(json.dumps(wrapped(FIRE)))
    out = tmp_path / "sources.json"
    assert (
        sc.main(
            ["--bindings-dir", str(bindings_dir), "--module", MODULE, "--out", str(out)]
        )
        == 1
    )
    assert "a.json" in capsys.readouterr().err
    assert not out.exists()


def test_load_bindings_refuses_a_file_that_is_not_json_or_an_empty_folder(tmp_path):
    with pytest.raises(sc.ConfigError):
        sc.load_bindings(tmp_path)
    (tmp_path / "bad.json").write_text("{")
    with pytest.raises(sc.ConfigError):
        sc.load_bindings(tmp_path)


@pytest.mark.parametrize(
    ("binding", "served"),
    [
        (OPENED, True),
        (LABEL, True),
        (CHECKS, True),
        (REVIEW, False),
        (COMMENT, False),
        (event("closed", {"kind": "issue.lifecycle", "actions": ["closed"]}), False),
        (
            event("nolabel", {"kind": "label.changed", "actions": ["removed"]}),
            False,
        ),
        (
            event(
                "otherhost",
                {"kind": "label.changed", "actions": ["added"]},
            )
            | {"selector": {"kind": "label.changed", "actions": ["added"], "repository": {"host": "gitlab.com", "path": "a/b"}}},
            False,
        ),
        (
            event(
                "pr-wake",
                {"kind": "pr.lifecycle", "actions": ["opened"]},
                wake={"workflow": "w", "wait": "x", "about": {"field": "check.revision"}},
            ),
            False,
        ),
    ],
)  # fmt: skip
def test_classify_mirrors_what_the_github_source_observes(binding, served):
    verdict = sc.classify(binding)
    assert verdict.observed is served
    assert verdict.reason


def test_classify_says_which_actions_of_an_opened_binding_are_not_observed():
    verdict = sc.classify(OPENED)
    assert (
        verdict.observed and "edited" in verdict.reason and "reopened" in verdict.reason
    )


def test_main_writes_the_file_and_refuses_to_overwrite_without_force(tmp_path, capsys):
    bindings_dir = tmp_path / "bindings"
    bindings_dir.mkdir()
    (bindings_dir / "a.json").write_text(json.dumps(LABEL))
    out = tmp_path / "sources.json"
    args = ["--bindings-dir", str(bindings_dir), "--module", MODULE, "--out", str(out)]
    assert sc.main(args) == 0
    written = json.loads(out.read_text())
    assert written["sources"][0]["config"]["bindings"] == [LABEL]
    assert sc.main(args) == 1
    assert "exists" in capsys.readouterr().err
    assert sc.main(args + ["--force", "--every-seconds", "30"]) == 0
    assert json.loads(out.read_text())["sources"][0]["observe"]["everySeconds"] == 30


def test_main_exits_nonzero_for_unserved_bindings_unless_allowed(tmp_path, capsys):
    bindings_dir = tmp_path / "bindings"
    bindings_dir.mkdir()
    (bindings_dir / "a.json").write_text(json.dumps(REVIEW))
    args = [
        "--bindings-dir",
        str(bindings_dir),
        "--module",
        MODULE,
        "--out",
        str(tmp_path / "s.json"),
    ]
    assert sc.main(args) == 2
    err = capsys.readouterr().err
    assert "NOT OBSERVED" in err and "--allow-unobserved" in err
    # Nothing is written, so the next run needs no --force once the binding is fixed.
    assert not (tmp_path / "s.json").exists()
    assert sc.main(args + ["--allow-unobserved"]) == 0
    assert "NOT OBSERVED" in capsys.readouterr().err
    assert (tmp_path / "s.json").exists()


def _run_main(tmp_path, *documents):
    bindings_dir = tmp_path / "bindings"
    bindings_dir.mkdir(exist_ok=True)
    for index, document in enumerate(documents):
        (bindings_dir / f"{chr(97 + index)}.json").write_text(json.dumps(document))
    out = tmp_path / "sources.json"
    code = sc.main(
        ["--bindings-dir", str(bindings_dir), "--module", MODULE, "--out", str(out)]
    )
    return code, out


def _without(binding, key):
    return {k: v for k, v in binding.items() if k != key}


@pytest.mark.parametrize(
    ("document", "says"),
    [
        (_without(LABEL, "bindingId"), "bindingId"),
        (wrapped(LABEL) | {"binding": _without(LABEL, "bindingId")}, "bindingId"),
        (LABEL | {"bindingId": ""}, "bindingId"),
        (LABEL | {"bindingId": 7}, "bindingId"),
        (LABEL | {"selector": "label.changed"}, "selector"),
        (wrapped(LABEL) | {"binding": LABEL | {"selector": ["x"]}}, "selector"),
        (LABEL | {"inputMapping": "number"}, "inputMapping"),
        (LABEL | {"selector": LABEL["selector"] | {"actions": "added"}}, "actions"),
        (LABEL | {"selector": LABEL["selector"] | {"predicates": {"field": "x"}}}, "predicates"),
        (LABEL | {"selector": LABEL["selector"] | {"predicates": ["label.name"]}}, "predicates"),
        (LABEL | {"selector": LABEL["selector"] | {"repository": "github.com/a/b"}}, "repository"),
        (CHECKS | {"wake": "checks"}, "wake"),
        (CHECKS | {"wake": CHECKS["wake"] | {"about": "check.revision"}}, "about"),
    ],
)  # fmt: skip
def test_main_refuses_a_malformed_binding_naming_the_file_and_writes_nothing(
    tmp_path, capsys, document, says
):
    code, out = _run_main(tmp_path, LABEL, document)
    err = capsys.readouterr().err
    assert code == 1
    assert "b.json" in err and says in err
    assert "Traceback" not in err
    assert not out.exists()


def test_main_refuses_a_duplicate_binding_id_and_writes_nothing(tmp_path, capsys):
    code, out = _run_main(tmp_path, LABEL, wrapped(LABEL))
    assert code == 1
    assert "duplicate" in capsys.readouterr().err
    assert not out.exists()


def test_main_writes_nothing_when_the_file_cannot_be_written(tmp_path, capsys):
    bindings_dir = tmp_path / "bindings"
    bindings_dir.mkdir()
    (bindings_dir / "a.json").write_text(json.dumps(LABEL))
    out = tmp_path / "missing-dir" / "sources.json"
    code = sc.main(
        ["--bindings-dir", str(bindings_dir), "--module", MODULE, "--out", str(out)]
    )
    assert code == 1
    assert "sources_config:" in capsys.readouterr().err
    assert not out.exists()
    assert not out.parent.exists()


def test_a_replaced_file_is_swapped_whole(tmp_path):
    code, out = _run_main(tmp_path, LABEL)
    assert code == 0
    assert sc.main(
        [
            "--bindings-dir", str(tmp_path / "bindings"), "--module", MODULE,
            "--out", str(out), "--force", "--every-seconds", "30",
        ]
    ) == 0  # fmt: skip
    assert json.loads(out.read_text())["sources"][0]["observe"]["everySeconds"] == 30
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "bindings",
        "sources.json",
    ]


def _mode(path):
    return path.stat().st_mode & 0o777


def test_a_new_output_gets_the_mode_a_plain_write_gives(tmp_path):
    previous = os.umask(0o022)
    try:
        code, out = _run_main(tmp_path, LABEL)
    finally:
        os.umask(previous)
    assert code == 0
    assert _mode(out) == 0o644  # 0o666 & ~umask, not the 0o600 of a temporary file


def test_a_replaced_output_keeps_its_mode(tmp_path):
    code, out = _run_main(tmp_path, LABEL)
    assert code == 0
    out.chmod(0o640)
    previous = os.umask(0o077)
    try:
        assert (
            sc.main(
                [
                    "--bindings-dir",
                    str(tmp_path / "bindings"),
                    "--module",
                    MODULE,
                    "--out",
                    str(out),
                    "--force",
                ]
            )
            == 0
        )
    finally:
        os.umask(previous)
    assert _mode(out) == 0o640


def test_a_binding_file_that_is_not_utf8_is_refused_naming_it(tmp_path, capsys):
    bindings_dir = tmp_path / "bindings"
    bindings_dir.mkdir()
    (bindings_dir / "a.json").write_text(json.dumps(LABEL))
    (bindings_dir / "b.json").write_bytes(b'{"bindingId": "\xff\xfe"}')
    with pytest.raises(sc.ConfigError, match="b.json"):
        sc.load_bindings(bindings_dir)
    out = tmp_path / "sources.json"
    code = sc.main(
        ["--bindings-dir", str(bindings_dir), "--module", MODULE, "--out", str(out)]
    )
    err = capsys.readouterr().err
    assert code == 1 and "b.json" in err and "Traceback" not in err
    assert not out.exists()


def test_a_binding_file_that_cannot_be_read_is_refused_naming_it(tmp_path):
    bindings_dir = tmp_path / "bindings"
    bindings_dir.mkdir()
    (bindings_dir / "a.json").write_text(json.dumps(LABEL))
    (
        bindings_dir / "b.json"
    ).mkdir()  # a folder the *.json glob matches: reading it is an OSError
    with pytest.raises(sc.ConfigError, match="b.json"):
        sc.load_bindings(bindings_dir)


def test_a_utf8_binding_file_reads_as_utf8(tmp_path):
    label = LABEL | {
        "selector": LABEL["selector"]
        | {"predicates": [{"field": "label.name", "in": ["prêt"]}]}
    }
    (tmp_path / "a.json").write_bytes(
        json.dumps(label, ensure_ascii=False).encode("utf-8")
    )
    bindings, _skipped = sc.load_bindings(tmp_path)
    assert bindings[0]["selector"]["predicates"][0]["in"] == ["prêt"]
