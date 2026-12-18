# Install Software Factory and the Lab Agent

Use the same checkout revision on both machines. You need Python 3.11+ with
`venv` and `pip`. The laptop also needs Node.js and npm if the checkout lacks
a built frontend.

## A. Install the Lab Agent on the Linux GPU target

Use the target's private VPN IPv4 address in place of `100.64.1.23`. The
mailbox uses HTTP and carries bearer credentials, so keep it on the private
network or bind it to loopback and use an SSH tunnel.

### 1. Select a physical GPU and configure native Bluezone settings

On a single-GPU Bluezone host, bootstrap automatically selects the detected
device. On a multi-GPU Bluezone host, discover the available SM89 devices and
pin the intended physical GPU UUID:

```sh
nvidia-smi --query-gpu=name,uuid,compute_cap --format=csv,noheader
```

Export the required native Bluezone settings before running the installer:

```sh
export FACTORY_LAB_NATIVE_GPU_DEVICE="$GPU_UUID"
export FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH="$CUDA_LIBRARY_DIRECTORY"
export FACTORY_LAB_EXECUTION_MODE=native_x86_64
```

For benchmarks that compare against locally staged executables, also export:

```sh
export FACTORY_LAB_STOCK_BINARY="$STOCK_EXECUTABLE"
export FACTORY_LAB_NATIVE_BINARY="$CANDIDATE_EXECUTABLE"
```

When a benchmark delivers a sealed compiled release, the worker uses the
candidate executable packaged in that release rather than a locally staged
`FACTORY_LAB_NATIVE_BINARY`.

### 2. Install and configure shared GPU locks

```sh
bash scripts/install_lab_agent.sh --host 100.64.1.23
```

Run the start command printed by the installer and leave it running. It starts
the authenticated Lab mailbox and the existing Bluezone command worker. The
installer creates private role tokens and `<state>/config.json` in
`~/.local/state/factory-lab-agent` (or `--state-dir "$STATE"`).

GPU reservation lock files default to `~/.local/share/lab-loop/gpu-locks`.
Override the lock directory with `FACTORY_GPU_LOCK_DIR` or `--gpu-lock-dir`.
Every cooperating worker targeting the same physical GPU must share the same
lock directory and underlying `<GPU_UUID>.lock` file so exclusive GPU leases
coordinate across processes.

### 3. Configuration persistence, updates, and resets

For `bluezone-sm89` installations, `--init` saves only the five supported
native settings (`FACTORY_LAB_NATIVE_GPU_DEVICE`,
`FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH`, `FACTORY_LAB_EXECUTION_MODE`,
`FACTORY_LAB_STOCK_BINARY`, `FACTORY_LAB_NATIVE_BINARY`) in
`<state>/config.json` under `native_env`:

- **Runtime precedence**: non-empty environment variables set in the shell
  when starting the agent or running `--check` override saved `native_env`
  values; unset variables fall back to the saved values (and safe defaults
  such as `FACTORY_LAB_EXECUTION_MODE=native_x86_64` or single-GPU UUID).
- **Repeated installation**: re-running `install_lab_agent.sh` or `--init`
  from a clean shell preserves existing valid `native_env` settings, role
  tokens, and GPU lock inodes.
- **Updating settings**: export only the replacement variable(s) and re-run
  `install_lab_agent.sh` (or `--init`) to update those keys without losing the
  other saved settings.
- **Resetting settings**: pass `--reset-native-env` to `install_lab_agent.sh`
  or `--init` to clear previously saved `native_env` entries before applying
  any variables currently exported in the shell.

### 4. Verify the installation

Verify the saved state, GPU selection, and CUDA runtime without starting the
worker:

```sh
.venv/bin/python -m deploy.factory.lab_agent_bootstrap \
  --state-dir "$STATE" \
  --check
```

Expected preflight errors when prerequisites are missing:

- **Missing multi-GPU selection**: reports `Set FACTORY_LAB_NATIVE_GPU_DEVICE to one detected GPU UUID: ...` (exit code `2`).
- **Missing or invalid CUDA runtime**: reports a `FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH` / `libcudart.so` error (exit code `2`).
- **Missing NVIDIA tooling**: reports `Cannot query NVIDIA GPUs. Install the NVIDIA driver and put nvidia-smi on PATH, or use --cpu-only...` (exit code `2`).

Use `--cpu-only` to bring up the mailbox without GPU execution. GPU workloads
use the existing [Bluezone worker prerequisites](../deploy/lab_agent/README.md),
including the SM89 CUDA runtime and any required staged models and binaries.

## B. Install Cockpit on the laptop

**Linux or macOS**

```sh
bash scripts/install_factory.sh
```

Use `~/.local/bin/factory-cockpit` if that directory is outside your PATH.

**Windows PowerShell 5.1**

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_factory.ps1
```

Run `.\.venv\Scripts\factory-cockpit.cmd` from the checkout. Add `-BuildExe`
to the installer command if you want `dist\FactoryCockpit.exe`.

## C. Connect and open a campaign

Load only the Factory-role credential into your laptop shell over SSH. Replace
`engineer@gpu-target` and the Lab URL with your values. Keep the Lab and RSI
credentials on the target.

```sh
export FACTORY_LAB_TOKEN="$(ssh engineer@gpu-target cat .local/state/factory-lab-agent/tokens/factory.token)"
factory-cockpit --lab-url http://100.64.1.23:8790 --allow-writes
```

```powershell
$env:FACTORY_LAB_TOKEN = ssh engineer@gpu-target cat .local/state/factory-lab-agent/tokens/factory.token
.\.venv\Scripts\factory-cockpit.cmd --lab-url http://100.64.1.23:8790 --allow-writes
```

Cockpit opens at `http://127.0.0.1:5175`. Open **Lab** to check the connection.
On a configured Linux Factory coordinator, open **Software Factory → Cockpit**,
enter a prompt in the launcher, choose the target, model and budget, and submit.
The campaign executor needs model and reviewer endpoints, proof tooling, and
its existing [Bluezone launch inputs](../jiuwenswarm/factory/fresh_bluezone.py).
Windows Cockpit can connect to the Lab mailbox and inspect requests. Campaign
execution still requires the POSIX coordinator, which the Lab Agent installer
does not provision.
