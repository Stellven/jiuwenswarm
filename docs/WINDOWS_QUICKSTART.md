# Software Factory Cockpit on Windows

The desktop launcher serves the built Cockpit on a free `127.0.0.1` port. It opens a native window with pywebview when available and otherwise opens your default browser. On Windows the native window can use the Microsoft Edge WebView2 Runtime.

## Connect to remote services

Create `%USERPROFILE%\.factory-cockpit\config.json` and substitute the reachable service addresses.

```json
{
  "lab_url": "http://gpu-lab.example:19220",
  "studio_url": "https://studio.example",
  "model_url": "https://model.example/v1"
}
```

- `lab_url` points to the Lab Manager HTTP API. For authenticated Lab reads, set `FACTORY_LAB_TOKEN` or `FACTORY_LAB_TOKEN_FILE` in the launch environment.
- `studio_url` points to the HTTP base URL of the remote Studio. The desktop forwards Factory tab reads to Studio and queries the Lab Manager directly for Cockpit Lab views.
- `model_url` sets the local Factory runtime's OpenAI-compatible base URL (`FACTORY_AGENT_OPENAI_BASE_URL`). Remote Studio workers keep their own model configuration.

Launch the executable or override individual config values on the command line.

```powershell
.\FactoryCockpit.exe --lab-url http://gpu-lab.example:19220 --studio-url https://studio.example --model-url https://model.example/v1
```

Flags take precedence over the JSON file, followed by the `FACTORY_LAB_MANAGER_URL`, `COCKPIT_STUDIO_URL`, and `FACTORY_AGENT_OPENAI_BASE_URL` environment variables. Each endpoint is optional. The desktop uses Cockpit's read-only mode by default; pass `--allow-writes` to enable authenticated write sessions (guarded by an `HttpOnly` session cookie). Close the native window to stop the server, or press Ctrl+C in the launcher console when using a browser.

## Install & build the executable from source

On Windows, install Python 3.11+, Node.js, and Git. From the repository root, run the installer in PowerShell (see also `docs/INSTALL_GUIDE.md` for Linux laptop and target GPU machine `scripts/install_lab_agent.sh` setup):

```powershell
.\scripts\install_factory.ps1 -BuildExe
```

The script builds the React frontend, installs the Cockpit runtime into `.venv`, creates `.venv\Scripts\factory-cockpit.cmd`, and bundles `dist\FactoryCockpit.exe`. To rebuild the `.exe` reusing an existing frontend build, run `.\deploy\factory\build_windows_exe.ps1 -Python .\.venv\Scripts\python.exe -SkipFrontendBuild`.
