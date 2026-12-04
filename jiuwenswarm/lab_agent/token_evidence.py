"""Native llama-server token evidence shared by the runner and receiving Manager."""


def _integer(value):
    return type(value) is int and value >= 0


def token_evidence_errors(answer, limit, *, exact_count=None):
    """Verify emitted IDs, native bytes and a completed response against the sealed bounds."""
    errors = []
    count = answer.get('tokens_predicted')
    if not _integer(limit) or limit == 0 or not _integer(count) or not 0 < count <= limit:
        errors.append(f'response/tokens_predicted: observed {count!r}, required a positive count within {limit!r}')
    if exact_count is not None and (not _integer(exact_count) or not _integer(count) or count != exact_count):
        errors.append(f'response/tokens_predicted: observed {count!r}, required exactly {exact_count!r}')
    stop = answer.get('stop_type')
    if answer.get('stop') is not True or stop not in ('limit', 'word', 'eos'):
        errors.append('response/stop_type: missing final completion or recognized stop reason')
    elif stop == 'limit' and (not _integer(count) or count != limit):
        errors.append('response/stop_type: limit stop inconsistent with the configured generation limit')
    ids = answer.get('tokens')
    pieces = answer.get('completion_probabilities')
    if not isinstance(ids, list) or not ids or len(ids) != count or not all(_integer(i) for i in ids):
        errors.append('response/tokens: missing or inconsistent native generation IDs')
    elif not isinstance(pieces, list) or len(pieces) != len(ids):
        errors.append('response/completion_probabilities: no per-token bytes to establish nonempty output pieces')
    else:
        rendered = bytearray()
        for i, row in zip(ids, pieces):
            token = row if isinstance(row, dict) else {}
            octets = token.get('bytes')
            if type(token.get('id')) is not int or token['id'] != i or not isinstance(octets, list) or not octets or not all(
                    _integer(b) and b < 256 for b in octets):
                errors.append('response/completion_probabilities: empty bytes, malformed bytes or token ID mismatch')
                break
            rendered.extend(octets)
        else:
            try:
                content = rendered.decode('utf-8')
            except UnicodeDecodeError:
                content = None
            if not isinstance(content, str) or content != answer.get('content'):
                errors.append('response/content: generated text differs from concatenated native token bytes')
    return errors
