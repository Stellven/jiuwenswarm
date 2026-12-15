"""Read and independently verify a retained Bluezone handoff for the RSI operator."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .contract import campaign_id, read_object
from .evidence import release_receipt, wave_evidence


def verify(directory, sha):
    cid = campaign_id(sha)
    wave = f'gui-wave-{cid}-iter1'
    if directory.name != wave:
        raise ValueError('Wave directory does not match the requested M2 SHA')
    stored = read_object(directory / 'release-rsi-handoff.json')
    if stored.get('schema') != 'factory.bluezone-rsi-handoff/2':
        raise ValueError('Unsupported Bluezone RSI handoff schema')
    identity = stored['evidence']['identity']
    verified = wave_evidence(directory, identity, cid)
    receipt = release_receipt(verified, sha)
    if receipt['reason'] != 'rsi_decision_missing':
        raise ValueError('Expected a verified flat release handoff')
    return {
        'm2_sha': sha, 'campaign_id': cid, 'wave_id': wave,
        'rsi_handoff_sha256': receipt['rsi_handoff_sha256'],
        'leaderboard_sha256': receipt['artifacts']['leaderboard'],
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('wave', type=Path)
    parser.add_argument('m2_sha')
    args = parser.parse_args()
    print(json.dumps(verify(args.wave, args.m2_sha)))
