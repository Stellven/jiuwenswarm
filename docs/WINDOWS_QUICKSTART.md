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

Flags take precedence over the JSON file, followed by the `FACTORY_LAB_MANAGER_URL`, `COCKPIT_STUDIO_URL`, and `FACTORY_AGENT_OPENAI_BASE_URL` environment variables. Each endpoint is optional. The desktop uses Cockpit's read-only mode. Launch and manage GPU jobs through the remote Studio or Lab operator interface. Close the native window to stop the server, or press Ctrl+C in the launcher console when using a browser.

## Build the executable from source

On Windows, install Python 3.12, Node.js, Git, and uv. From the repository root, run the commands below in PowerShell.

```powershell
uv sync --extra dev
.\deploy\factory\build_windows_exe.ps1 -Python .\.venv\Scripts\python.exe
```

The script builds the React frontend and bundles it into `dist\FactoryCockpit.exe`. Use `-SkipFrontendBuild` to reuse an existing frontend build. To launch from the checkout after building the frontend, run `uv run python -m deploy.factory.cockpit_desktop` from the repository root.
