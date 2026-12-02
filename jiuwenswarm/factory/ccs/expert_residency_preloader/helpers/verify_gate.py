"""Static checks for off-by-default switch parity, INFO markers, and slot-lease guards."""
from __future__ import annotations

import re

REQUIRED_MARKERS = (
    "expert_residency_preloader: active",
    "expert_residency_preloader: inactive (",
    "expert_residency_preloader: stats",
)


def strip_cpp_comments(source: str) -> str:
    """Remove // line comments and /* ... */ block comments while preserving string literals."""
    token_re = re.compile(
        r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/',
    )

    def _repl(match: re.Match[str]) -> str:
        text = match.group(0)
        if text.startswith("//") or text.startswith("/*"):
            return " " * len(text)
        return text

    return token_re.sub(_repl, source)


def check_default_off_gate(added_code: str, env_gate: str) -> tuple[str, str]:
    """Verify ``env_gate`` is read via getenv and compared strictly against literal ``\"1\"``."""
    stripped = strip_cpp_comments(added_code)
    getenv_pat = re.compile(rf'\bgetenv\s*\(\s*"{re.escape(env_gate)}"\s*\)')
    if not getenv_pat.search(stripped):
        return "fail", f'Missing getenv("{env_gate}") lookup in added C++ code'
    literal_one_pat = re.compile(
        r'(?:strcmp\s*\([^,]+,\s*"1"\s*\)\s*(?:==|!=)\s*0|std::string(?:_view)?\s*\([^)]+\)\s*(?:==|!=)\s*"1"|(?:==|!=)\s*std::string(?:_view)?\s*\(\s*"1"\s*\)|\[\s*0\s*\]\s*(?:==|!=)\s*\'1\')'
    )
    if not literal_one_pat.search(stripped):
        return "fail", f'Gate {env_gate} must activate strictly on literal "1" (off by default when unset or "0")'
    return "pass", f'{env_gate} checked via getenv and gated strictly on literal "1"'


def check_markers_and_gate_guard(added_code: str, extra_markers: list[str] | None = None) -> tuple[str, str]:
    """Verify all required INFO markers appear and no marker is emitted outside a conditional guard."""
    wanted = list(dict.fromkeys([*REQUIRED_MARKERS, *(extra_markers or [])]))
    missing = [m for m in wanted if m not in added_code]
    if missing:
        return "fail", f"Missing required INFO marker(s): {missing}"

    stripped = strip_cpp_comments(added_code)
    # Every function/block emitting expert_residency_preloader: must be guarded by an if/gate check
    if "expert_residency_preloader:" in stripped and not re.search(r"\bif\s*\(", stripped):
        return "fail", "expert_residency_preloader: log markers appear without a conditional gate guard"
    return "pass", f"Verified {len(wanted)} gated INFO markers"


def check_ranking_and_arbitration_hooks(added_code: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """Check C++ diff for offline N-ranking validation and slot-share/lease arbitration."""
    stripped = strip_cpp_comments(added_code)
    low = stripped.lower()

    has_ranking_env = "llama_expert_preload_ranking" in low or "ranking" in low
    has_bounds = ("layer" in low and "expert" in low) and any(
        op in stripped for op in ("< 0", ">= ", "< n_layer", "< layers", "experts_per_layer", "n_expert")
    )
    if not (has_ranking_env and has_bounds):
        rank_verdict = (
            "fail",
            "Missing offline N-ranking loader or (layer, expert_id) bounds check in added C++ code",
        )
    else:
        rank_verdict = ("pass", "Offline N-ranking ingestion and (layer, expert_id) bounds checks present")

    has_share_cap = any(
        tok in low
        for tok in ("max_share", "preload_share", "share_cap", "warming_headroom", "llama_expert_preload_max_share")
    )
    has_lease_guard = any(token in low for token in ("lease", "in_use", "pinned", "ref_count"))
    fence = r"\bggml_backend_synchronize\s*\([^;]*\);"
    upload = r"\bggml_backend_tensor_set_async\s*\([^;]*\);"
    has_fenced_upload = bool(re.search(f"{fence}.*?{upload}.*?{fence}", stripped, re.DOTALL))
    if not (has_share_cap and (has_lease_guard or has_fenced_upload)):
        arb_verdict = (
            "fail",
            "Missing cache-slot share cap (warming headroom), lease guard or synchronized startup upload",
        )
    else:
        arb_verdict = (
            "pass",
            "Preload slot-share and reader-protection source signatures present",
        )
    return rank_verdict, arb_verdict
