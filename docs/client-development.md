# Client development and publishing

These instructions are for contributors and release maintainers. For package
installation and usage, see the [client README](../client/README.md).
This document lives outside the `client/` package root and is not included in
the PyPI distributions.

## Development setup

From the repository root, install the Pixi environment. The client is included
as an editable dependency, so local source changes are immediately available:

```sh
pixi install
```

Run the commands below from the repository root.

## Tests

Run the client test suite against the Marga simulator:

```sh
pixi run just test-marga-sim
```

Run the unit tests that need neither the simulator nor a Red Pitaya:

```sh
pixi run just test-client-offline
```

Set `MARCOS_RP_HOST` to run the server tests against a Red Pitaya:

```sh
MARCOS_RP_HOST=192.168.1.189 pixi run just test-marcos-server
```

The tests use the shared `TEST_CONFIG` in
[`client/tests/test_base.py`](../client/tests/test_base.py). Its default
configuration targets the localhost simulator with `GradBoard.OCRA1`.

## Publishing to PyPI

The distribution name is `marcos-client` (the import name is `marcos_client`).
The PyPI organization is [marcos-mri](https://pypi.org/org/marcos-mri/).
Organization ownership is managed on PyPI: it does not change the package name,
the `pip install` command, or the upload endpoint.

### One-time setup

1. Sign in to PyPI with an account authorized to manage the organization.
   Under **Your organizations > marcos-mri > Manage > Projects**, create
   `marcos-client`. If you already own that project under your personal account,
   use **Transfer existing project** instead. See PyPI's
   [organization project instructions](https://docs.pypi.org/organization-accounts/actions/project-actions/).
2. Open the project's
   [Publishing settings](https://pypi.org/manage/project/marcos-client/settings/publishing/)
   and add a GitHub Trusted Publisher with these exact values:

   | Field | Value |
   | --- | --- |
   | PyPI project | `marcos-client` |
   | GitHub owner | `marcos-mri` |
   | Repository | `marcos` |
   | Workflow filename | `publish-client.yml` |
   | Environment | `pypi` |

   The workflow filename is just the filename, not the `.github/workflows/` path.
   The GitHub owner identifies the repository, not the PyPI organization, even
   though both are named `marcos-mri`.
3. In the repository's [GitHub environment settings](https://github.com/marcos-mri/marcos/settings/environments),
   ensure the `pypi` environment allows deployments only from `main`. Add required
   reviewers if releases should require approval. Its name must match the
   Trusted Publisher configuration above.

No PyPI API token or GitHub publishing secret is needed. The
[publishing workflow](../.github/workflows/publish-client.yml) obtains short-lived
credentials through GitHub OIDC.

If creating the project through a
[pending Trusted Publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
instead, configure the same values at
[account Publishing](https://pypi.org/manage/account/publishing/), including the
project name `marcos-client`. This does not reserve the name. After the first
successful upload, transfer the newly created project to the `marcos-mri`
organization if it was created under your personal account.

### Releasing

Validate the distributions locally:

```sh
pixi run just check-client
```

Pull requests run the build, metadata checks, and simulator tests without
publishing. After the one-time setup, merging a change to `version` in
[`client/pyproject.toml`](../client/pyproject.toml) into `main` publishes that
version once the checks pass. Introducing that file on `main` also triggers
publication, so the initial merge can publish without a manual run.

To retry an unpublished version, run **Publish marcos-client to PyPI** from the
repository's
[Actions page](https://github.com/marcos-mri/marcos/actions/workflows/publish-client.yml)
using **Run workflow** with branch `main`. A manual run requests publication even
without a version change. Only run it when ready to release: PyPI does not allow
overwriting an existing distribution file, so a new release needs a new version.
If environment reviewers are configured, approve the deployment before upload.

The entire client README becomes the package description on PyPI. Keep it
focused on installation and usage, use absolute URLs for repository links, and
keep contributor and release instructions in this document.

## Source layout

- [`experiment.py`](../client/src/marcos_client/experiment.py): high-level API
  for compiling and running sequences.
- [`marcos_config.py`](../client/src/marcos_client/marcos_config.py): explicit
  server and gradient-board configuration.
- [`server_comms.py`](../client/src/marcos_client/server_comms.py): low-level
  communication with a MaRCoS server.
- [`server_ops.py`](../client/src/marcos_client/server_ops.py): typed server
  operation definitions.
- [`marcompile.py`](../client/src/marcos_client/marcompile.py): sequence compiler.
- [`grad_board.py`](../client/src/marcos_client/grad_board.py): gradient-board
  interfaces.
- [`examples/`](../client/examples/): example pulse sequences and CSV plotting
  tools.
- [`tests/`](../client/tests/): simulator and hardware integration tests with
  their fixtures.
