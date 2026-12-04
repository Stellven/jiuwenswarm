"""Optional infer-check compatibility entry point; importing needs only stdlib.

Run with ``python -m benchmarks.ifbench.infer_check_launcher ...`` or by file
path. External infer-check/httpx are imported only when main() is invoked.
"""

import math
import os
import sys

_VALID_SIMPLE_MODES = {"passthrough", "strip", "minimal-to-low"}


def _parse_reasoning_effort_mode(value):
    if value is None:
        return "passthrough"
    if not isinstance(value, str) or not value.strip():
        raise ValueError("IFBENCH_INFER_CHECK_REASONING_EFFORT must be a nonempty string")
    mode = value.strip()
    if mode in _VALID_SIMPLE_MODES:
        return mode
    if mode.startswith("set:") and len(mode) > 4 and mode[4:].strip():
        return "set:" + mode[4:].strip()
    raise ValueError(
        "Unsupported reasoning_effort mode "
        f"{value!r}; expected passthrough, strip, minimal-to-low, or set:<value>"
    )


def _extract_launcher_args(argv):
    """Strip launcher-specific flags before forwarding argv to infer-check."""
    if argv is None:
        return None, None
    forwarded = []
    mode_override = None
    idx = 0
    while idx < len(argv):
        token = argv[idx]
        if token == "--reasoning-effort-mode":
            if idx + 1 >= len(argv):
                raise ValueError("--reasoning-effort-mode requires a value")
            mode_override = argv[idx + 1]
            idx += 2
        elif token.startswith("--reasoning-effort-mode="):
            mode_override = token.split("=", 1)[1]
            idx += 1
        else:
            forwarded.append(token)
            idx += 1
    return forwarded, mode_override


def main(argv=None, *, timeout_s=None, reasoning_effort_mode=None):
    """Forward infer-check CLI arguments with configurable timeout, seed, and reasoning_effort.

    IFBENCH_INFER_CHECK_TIMEOUT defaults to 600 seconds.
    IFBENCH_INFER_CHECK_SEED defaults to 1234; set to "none" to avoid injecting a seed.
    IFBENCH_INFER_CHECK_REASONING_EFFORT (or ``--reasoning-effort-mode``) defaults to
    ``passthrough`` (no Muse-specific rewriting). Supported modes:
      - ``passthrough``: leave ``reasoning_effort`` untouched (default)
      - ``strip``: remove ``reasoning_effort`` for non-reasoning / strict OpenAI engines
      - ``minimal-to-low``: Muse workaround rewriting ``"minimal"`` to ``"low"``
      - ``set:<value>``: explicitly set ``reasoning_effort`` to ``<value>``
    Patches exist only for this CLI invocation, including when upstream raises SystemExit.
    """
    if timeout_s is None:
        raw = os.environ.get("IFBENCH_INFER_CHECK_TIMEOUT", "600")
        try:
            timeout_s = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("IFBENCH_INFER_CHECK_TIMEOUT must be finite and positive") from exc
    if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s) or timeout_s <= 0):
        raise ValueError("infer-check timeout must be finite and positive")

    raw_seed = os.environ.get("IFBENCH_INFER_CHECK_SEED", "1234")
    if isinstance(raw_seed, str) and raw_seed.strip().lower() in {"none", "null", "off", ""}:
        seed = None
    else:
        try:
            seed = int(raw_seed)
        except ValueError as exc:
            raise ValueError("IFBENCH_INFER_CHECK_SEED must be an integer or 'none'") from exc

    raw_argv = sys.argv[1:] if argv is None else list(argv)
    forwarded_argv, cli_mode = _extract_launcher_args(raw_argv)
    mode = _parse_reasoning_effort_mode(
        reasoning_effort_mode
        if reasoning_effort_mode is not None
        else (cli_mode if cli_mode is not None else os.environ.get("IFBENCH_INFER_CHECK_REASONING_EFFORT", "passthrough"))
    )

    # These dependencies belong to the optional live toolchain, not ifbench.
    try:
        import httpx
        from infer_check.backends.openai_compat import OpenAICompatBackend
        from infer_check.cli import main as infer_main
    except ImportError as exc:
        raise RuntimeError(
            "Live infer-check requires its optional dependencies; install "
            "infer-check==0.2.6 in the Python environment running this launcher."
        ) from exc

    original_init = OpenAICompatBackend.__init__
    original_post_chat = OpenAICompatBackend._post_chat
    original_argv = sys.argv

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self._client.timeout = httpx.Timeout(float(timeout_s))

    async def post_chat(self, payload):
        payload = dict(payload)
        if seed is not None:
            payload.setdefault("seed", seed)
        if mode == "strip":
            payload.pop("reasoning_effort", None)
        elif mode == "minimal-to-low":
            if payload.get("reasoning_effort") == "minimal":
                payload["reasoning_effort"] = "low"
        elif mode.startswith("set:"):
            payload["reasoning_effort"] = mode[4:]
        return await original_post_chat(self, payload)

    try:
        OpenAICompatBackend.__init__ = init
        OpenAICompatBackend._post_chat = post_chat
        if argv is not None or cli_mode is not None:
            sys.argv = [original_argv[0], *forwarded_argv]
        result = infer_main()
        return 0 if result is None else result
    finally:
        OpenAICompatBackend.__init__ = original_init
        OpenAICompatBackend._post_chat = original_post_chat
        sys.argv = original_argv


if __name__ == "__main__":
    raise SystemExit(main())
