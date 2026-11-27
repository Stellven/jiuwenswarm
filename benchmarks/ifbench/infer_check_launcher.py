"""Optional infer-check compatibility entry point; importing needs only stdlib.

Run with ``python -m benchmarks.ifbench.infer_check_launcher ...`` or by file
path. External infer-check/httpx are imported only when main() is invoked.
"""

import math
import os
import sys


def main(argv=None, *, timeout_s=None):
    """Forward infer-check CLI arguments with a long timeout and Muse reasoning.

    IFBENCH_INFER_CHECK_TIMEOUT defaults to 600 seconds; missing payload seeds
    use IFBENCH_INFER_CHECK_SEED (default 1234, matching the Muse contract).
    Patches exist only for
    this CLI invocation, including when the upstream CLI raises SystemExit.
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
    try:
        seed = int(os.environ.get("IFBENCH_INFER_CHECK_SEED", "1234"))
    except ValueError as exc:
        raise ValueError("IFBENCH_INFER_CHECK_SEED must be an integer") from exc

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
        payload.setdefault("seed", seed)
        if payload.get("reasoning_effort") == "minimal":
            payload["reasoning_effort"] = "low"
        return await original_post_chat(self, payload)

    try:
        OpenAICompatBackend.__init__ = init
        OpenAICompatBackend._post_chat = post_chat
        if argv is not None:
            sys.argv = [original_argv[0], *argv]
        result = infer_main()
        return 0 if result is None else result
    finally:
        OpenAICompatBackend.__init__ = original_init
        OpenAICompatBackend._post_chat = original_post_chat
        sys.argv = original_argv


if __name__ == "__main__":
    raise SystemExit(main())
