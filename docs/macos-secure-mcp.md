# macOS Secure MCP user deployment

The native path uses the canonical Python Gateway with a user LaunchAgent on
Intel x86_64 and Apple silicon arm64. Use the native Python and uv architecture.
The Linux stage-2 ELF, Bubblewrap, cgroup and broker contract remains Linux-only.
A macOS service uses the generic adapters, loopback restricted MCP and the
existing bearer and Trusted Dispatch checks. Startup requires the operator's
GUI login domain. FileVault unlock and reboot without user login do not start
this service. The installer does not provision a tunnel or change its
credentials, routing, startup ordering or delay.

## Prepare a release

Prepare a clean checkout at the selected full commit, preferably named with
its SHA. Inside the checkout run:

```sh
uv venv --python 3.13 .venv
uv pip sync --python .venv/bin/python --require-hashes requirements-mcp.lock
uv pip check --python .venv/bin/python
```

Create an owner-only state directory (0700) for the installer and a separate
owner-only job directory (0700). Preserve the existing job-store path, job-ID
prefix and working-directory allowlist on upgrade. Write the configuration to a
0600, owner-owned file outside the release. Set `AEE_MCP_HOST=127.0.0.1`,
`AEE_MCP_PORT`, `AEE_MCP_SURFACE=restricted`, `AEE_MCP_REQUIRE_AUTH=true`,
`MCP_BRIDGE_API_KEY`, and an absolute `A3_JOB_STORE_DIR`. An existing
`AEE_TRUSTED_DISPATCH_POLICY` must name a valid private policy authorizing the
configured bearer. Where needed, explicitly set an absolute-directory
`PATH`. Values are read by the runner, never put into the plist or receipt.
The file uses literal single-line KEY=VALUE syntax with no shell expansion.

Use the same label and state directory for subsequent upgrades. Use a unique
label, dedicated loopback port, separate credentials and a scratch LaunchAgent
directory for qualification. Create that directory first with private
permissions. For login persistence use the operator's existing
`~/Library/LaunchAgents` directory. Example for a qualification environment:

```sh
scripts/install-aee-gateway.sh --dry-run --profile os-native \
  --release-dir "$release" --source-sha "$sha" --env-path "$gateway_env_path" \
  --port "$port" --launchd-label "$label" --state-dir "$installer_state" \
  --user-unit-dir "$qualification_units"
```

Change `--dry-run` to `--apply --start` to activate a validated release in the
current GUI session. Use `--apply --enable` to enable automatic startup the
next time the GUI domain loads a plist from the normal LaunchAgents directory.
Apply with neither flag writes an inactive definition for an unloaded service.
An unchanged active installation is idempotent. A managed update keeps a
previous generation and checks that the process answering `/health` has the
new label's PID. The definition binds the configured job-store path, device
and inode at startup. Maintenance acquires the same active lease and checks
the same sealed records as job admission. Before maintaining an active
service, drain the queue and coordinate admissions with upstream callers.
Keep the prior source/venv and its private configuration available for recovery.
The installer refuses to stop an active legacy definition without a recorded
store binding. Migrate that definition during a separately controlled offline
maintenance window. When an update fails, the installer checks whether it can
safely restore and restart the prior generation. An unsuccessful recovery
returns `ROLLBACK_FAILED` and preserves the prior definition in a recovery
receipt when the state directory is writable.

To revert a managed update, run `--rollback-last --profile os-native` with the
same label, state directory and unit directory. For a fresh installation use
`--uninstall --profile os-native` with those same arguments. Uninstall removes
only the managed service definition and active receipt, preserving job data
and operator configuration. Existing foreign labels and modified installer
definitions require an operator-managed migration. A separately configured
Secure MCP tunnel can be attached after local restricted MCP validation.

## Hermes package and lifecycle

Keep probe HOME, HERMES_HOME and working directory disposable. An installed
provider launcher whose dependency lookup requires a live profile cannot be
qualified just by making its real profile visible. Provision a supported,
non-editable native Hermes installation into a separate copied-interpreter
venv with no profile files, symlinks, `.pth` loader or system site-packages.
Use the package supported by the Hermes distributor and the same architecture
as the gateway host. The Python base runtime is a host dependency. The venv
is an operator-managed package, separate from Gateway and user profiles.

Set `AEE_HERMES_PROBE_MANIFEST` to an absolute JSON path outside the package
and `AEE_HERMES_PROBE_MANIFEST_SHA256` to the reviewed SHA-256 of that file.
Schema 1 includes absolute `root`, relative `python` (e.g. `bin/python`),
relative `entrypoint` (`bin/hermes`) and `files`, an exact map of every
regular package-relative path to its SHA-256, including the interpreter,
entrypoint, dependencies and `pyvenv.cfg`. Keep the package outside
writable agent workspaces. Launch selects that entrypoint and uses the same
verified interpreter for probes and native dispatch. Verification hashes opened
files through directory descriptors, checks file and directory identity around
reads, and does not cache trust between requests or across subprocess probes.
The optional `A3_ADAPTER_HERMES_BIN` must match the pinned entrypoint. A bad pin
or mutated/incomplete package fails closed. Darwin probes use a read-only
disposable profile, allow file contents only from that profile, the selected
CLI, its verified package and required runtime paths, and deny network and
file writes. Configure the actual CLI entrypoint for Darwin if a mise shim
would otherwise consult a live profile. The verified package must advertise the supported native
JSON event and argument contract. A Hermes tool pair may report its identifier as
`tool_call_id`, `tool_id` or `id`. If multiple fields are present they must
agree. Tool results still require explicit successful status and complete pairing.

The Darwin kqueue guard watches Gateway exit, pins the admitted working
directory by fd, and kills the owned process group on cancellation/timeout or
parent death. Descendants that create another session can escape a process
group. Only Linux's subreaper path guarantees the bounded reaping contract
for the Hermes Python oneshot fallback. Darwin rejects that fallback before
dispatch. Native Darwin adapters consume the process-group contract and
require qualification with the actual CLI, working directory and provider
before rollout. The same Codex sandbox and PR #26 approval-policy flags
apply to macOS constrained dispatch.
