from jiuwenswarm.factory import redact


def test_redact_does_not_flag_gpu_us_per_token_floats():
    text = '{"op":"MUL_MAT","gpu_us":7133.632088,"gpu_us_per_token":792.6257875555556}'
    assert redact.contains_secret(text.encode()) is False
    assert redact.sanitize({'purpose': text}) == {'purpose': text}


def test_redact_still_scrubs_real_tokens():
    for sample in (
        'token=AbCdEfGhIjKlMnOpQrSt',
        '"access_token":"secret1234567890abcd"',
        'api_key=1234567890abcdef',
    ):
        assert redact.contains_secret(sample.encode()) is True
        assert '<redacted>' in redact.sanitize(sample)
