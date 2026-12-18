"""Bounds shared by Lab discovery, experiment admission and the command worker."""

STREAMING_LIMITS = {"n_predict": [1, 32], "prompt_max_chars": 512}
VARIANCE_LIMITS = {"n_predict": [1, 512], "repeats": [2, 20], "prompt_max_chars": 4096}


def validate_probe_params(probe: str, params: dict) -> None:
    if probe == "streaming_latency":
        limits = STREAMING_LIMITS
    elif probe == "repeat_variance":
        limits = VARIANCE_LIMITS
    else:
        return
    for key, value in params.items():
        if key == "prompt":
            maximum = limits["prompt_max_chars"]
            if not isinstance(value, str) or not value.strip() or len(value) > maximum:
                raise ValueError(f"{probe} prompt must be nonempty and at most {maximum} characters")
        elif key in ("n_predict", "repeats") and key in limits:
            low, high = limits[key]
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"{probe} {key} must be an integer from {low} to {high}")
        else:
            raise ValueError(f"Unsupported {probe} parameter {key!r}")
