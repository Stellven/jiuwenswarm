"""Release persistence around the existing Cockpit continuous-run controller."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
from pathlib import Path

from ..contract import atomic_json
from .contract import ACTIVE, GateError, campaign_id, read_object


@contextmanager
def lease(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise GateError('pending', 'campaign_busy') from None
        yield


class ReleaseCampaigns:
    def __init__(self, root):
        self.wave_root = Path(root)
        self.root = self.wave_root / '.release-campaigns'

    def claim(self):
        return lease(self.root / '.active.lock')

    def path(self, sha):
        campaign_id(sha)
        return self.root / (sha + '.json')

    def save(self, campaign):
        release = campaign.get('release_gate')
        if release:
            atomic_json(self.path(release['m2_sha']), campaign)

    def read(self, sha):
        path = self.path(sha)
        if not path.exists():
            return None
        campaign = read_object(path)
        if campaign['status'] in ACTIVE:
            try:
                with self.claim(), lease(self.wave_root / '.gui-wave.lock'):
                    campaign = read_object(path)
                    if campaign['status'] in ACTIVE:
                        campaign.update(status='failed', release_error='campaign_interrupted',
                                        error='Release campaign was interrupted before completion')
                        self.save(campaign)
            except GateError:
                pass
        return campaign

    def recent(self):
        paths = sorted(self.root.glob('*.json'), key=lambda path: path.stat().st_mtime, reverse=True)
        return [self.read(path.stem) for path in paths[:16]]
