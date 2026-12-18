# Install Software Factory and the Lab Agent

Use the same checkout revision on both machines. You need Python 3.11+ with
`venv` and `pip`. The laptop also needs Node.js and npm if the checkout lacks
a built frontend.

## A. Install the Lab Agent on the Linux GPU target

Use the target's private VPN IPv4 address in place of `100.64.1.23`. The
mailbox uses HTTP and carries bearer credentials, so keep it on the private
network or bind it to loopback and use an SSH tunnel.

```sh
bash scripts/install_lab_agent.sh --host 100.64.1.23
```

Run the start command printed by the installer and leave it running. It starts
the authenticated Lab mailbox and the existing Bluezone command worker. The
installer creates the GPU locks and private role tokens in
`~/.local/state/factory-lab-agent`. You can run
`.venv/bin/python -m deploy.factory.lab_agent_bootstrap --check` to check that
installation without starting it.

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
