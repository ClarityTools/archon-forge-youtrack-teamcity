# archon-forge-youtrack-teamcity

A forge plugin for [Archon](https://archon.diy) that lets Archon's workflows, such as the
[Archon software factory](https://github.com/dynamous-community/archon-software-factory), use YouTrack for work items
and TeamCity for checks, while pull requests stay on GitHub.

| Operations | Answered from |
| --- | --- |
| `workitem.*`, `repo.label.ensure`, `repo.labels.list` | YouTrack |
| `checks.state`, `checks.commit`, `checks.logs`, `checks.rerun` | TeamCity |
| `pr.*`, `resolve`, `actor.self`, `attachment.put` | GitHub, passed through to Archon's stock GitHub plugin |

It speaks Archon's forge protocol at contract 0.20.2 (one JSON request on stdin, one JSON answer on stdout) and needs
only the Python 3.11+ standard library. Writes that close tickets or merge pull requests are off until the
configuration switches them on.

## Install

Clone a release tag to a fixed directory:

```sh
git clone --branch v0.1.0 https://github.com/ClarityTools/archon-forge-youtrack-teamcity.git /opt/archon-forge
```

Archon runs a forge plugin written in Python from its own configuration, `~/.archon/config.yaml`:

```yaml
forge:
  plugins:
    - plugin: github
      command: /absolute/path/to/python3
      args:
        - /opt/archon-forge/archon_forge/plugin.py
        - --config
        - /absolute/path/to/forge.json
```

The plugin takes the name `github` because it stands in for the stock GitHub plugin and passes pull request
operations to it, so keep the stock plugin where Archon's scan does not find it. `forge.json` names the YouTrack
origin and project, the TeamCity server and build types, and the token files.
[`archon_forge/README.md`](archon_forge/README.md) describes every key, what the plugin refuses by default, and
what is not yet proven against live services.

Then check it:

```sh
archon forge check --json --data '{"host":"github.com"}'
```

## Update

`archon plugin update` does not manage this plugin, because Archon runs it from configuration rather than from a
release install. Move the clone to the newer tag, restart a running `archon serve`, then run `archon forge check`
again:

```sh
git -C /opt/archon-forge fetch --tags
git -C /opt/archon-forge checkout v0.2.0
```

The configuration keeps pointing at the same `plugin.py`, so nothing else changes. To go back, check out the
previous tag.

## Status

Tested against a fake YouTrack, a fake TeamCity and a fake stock plugin. It has not yet run against a live YouTrack
or a live GitHub. [`archon_forge/README.md`](archon_forge/README.md) lists what a live check must confirm.

## Develop

```sh
python3 -m pip install "pytest>=8"
python3 -m pytest archon_forge/tests -q -p no:cacheprovider
```

## License

MIT. See [LICENSE](LICENSE).
