"""One operator-authorized continuation of a retained Bluezone campaign."""

from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable

from . import gui_wave_executor as wave, gui_wave_recovery as recovery
from .contract import atomic_json
from .gui_campaign_continuation import Stage, paused_stage, resume_paused_campaign
from .store import encoded

PROTOCOL = 'Q4_K_M / bluezone-varied-decode-v1'
CONFIRMATION = re.compile(r'([0-9]{1,12}):([a-f0-9]{64}):([a-f0-9]{64})')
SHA256 = re.compile(r'[a-f0-9]{64}')
PUBLIC_RECEIPT_FIELDS = (
    'schema', 'campaign_id', 'iteration', 'task_id', 'protocol', 'wave_id', 'pause_id', 'checkpoint',
    'receipt_id', 'status', 'accepted_at', 'release_id', 'released_at', 'finished_at', 'continuation', 'code',
)


@dataclass(frozen=True)
class RecoveryTarget:
    """A trusted runtime adapter supplied by the isolated app launcher.

    inspect is local and read-only. It verifies the retained request and the
    original Q4 protocol, returning the qualified runtime's immutable pin.
    execute_wave implements that protocol using the passed Factory custody and
    physical GPU lease. There is deliberately no modern wave executor default.
    """

    inspect: Callable[[Stage], str]
    execute_wave: Callable


@dataclass(frozen=True)
class RecoveryScope:
    root: Path
    campaign_id: str
    iteration: int
    task_id: str
    origin: str
    target_pin: str
    target: RecoveryTarget | None = None
    dry_run: bool = True


class Refused(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class CampaignRecovery:
    def __init__(self, scope: RecoveryScope, operator_token: str = ''):
        self.scope = scope
        wave.wave_id(scope.campaign_id, scope.iteration)
        if not scope.root.is_absolute() or not scope.target_pin:
            raise ValueError('Recovery requires an absolute retained root and an explicit runtime pin')
        self._key = operator_token.encode()
        self._mutex = threading.Lock()
        self._submitting = False
        self._worker_pin = self._environment_pin() if self._key and scope.target else None

    @property
    def identity(self):
        return dict(campaign_id=self.scope.campaign_id, iteration=self.scope.iteration,
                    task_id=self.scope.task_id, protocol=PROTOCOL)

    @property
    def _path(self):
        return self.scope.root / '.campaigns' / f'{self.scope.campaign_id}.cockpit-recovery.json'

    def _mac(self, value):
        return hmac.digest(self._key, value.encode(), 'sha256').hex()

    def _environment_pin(self):
        # Bind the selected host settings without publishing reviewer commands,
        # endpoints or credentials. The worker uses the dedicated process env.
        worker = {key: value for key, value in wave.worker_environment().items()
                  if key.startswith(('FACTORY_', 'OPENAI_')) or key == 'PATH'}
        if key_file := worker.get('FACTORY_REVIEW_API_KEY_FILE'):
            worker['reviewer_key_file_digest'] = recovery.file_digest(Path(key_file).expanduser().absolute())
        return self._mac(encoded(worker))

    def _receipt(self):
        try:
            receipt = recovery.object_file(self._path)
        except FileNotFoundError:
            if self._path.is_symlink():
                raise Refused('receipt_unreadable', 'The host recovery receipt needs reconciliation.') from None
            return None
        except (TypeError, ValueError, OSError):
            raise Refused('receipt_unreadable', 'The host recovery receipt needs reconciliation.') from None
        if (receipt.get('schema') != 'factory.cockpit-recovery/1'
                or any(receipt.get(key) != value for key, value in self.identity.items())):
            raise Refused('scope_changed', 'A host recovery receipt already exists for this campaign.')
        if not SHA256.fullmatch(str(receipt.get('confirmation_sha256', ''))):
            raise Refused('receipt_unreadable', 'The host recovery receipt needs reconciliation.')
        return receipt

    @staticmethod
    def _public(receipt):
        return {key: receipt[key] for key in PUBLIC_RECEIPT_FIELDS if key in receipt}

    def status(self):
        receipt = self._receipt()
        if receipt is not None:
            return self._public(receipt)
        if not self._key:
            return {'status': 'unavailable'}
        return dict(self.identity, status='ready' if self.scope.target else 'unavailable',
                    dry_run=self.scope.dry_run)

    def _validate_runtime(self, stage):
        target = self.scope.target
        if target is None or not self._key:
            raise Refused('runtime_unavailable', 'The pinned Q4 recovery runtime is unavailable.')
        # The dedicated app applies the normal wave worker defaults at startup.
        # Reject drift before entering native recovery.
        worker_env = wave.worker_environment()
        if (os.environ.get('COCKPIT_OPERATOR_TOKEN')
                or any(os.environ.get(key) != worker_env[key] for key in
                ('FACTORY_ACTOR_MODEL', 'FACTORY_PLANNER_MODEL', 'FACTORY_SCHEDULER_MODEL'))
                or self._environment_pin() != self._worker_pin):
            raise Refused('worker_changed', 'The recovery worker or reviewer settings changed.')
        if target.inspect(stage) != self.scope.target_pin:
            raise Refused('runtime_changed', 'The Q4 runtime does not match the authorized target.')

    def _checkpoint(self, stage):
        self._validate_runtime(stage)
        return self._mac(encoded([str(self.scope.root), self.identity, self.scope.origin, self.scope.dry_run,
                                  stage.report['checkpoint'],
                                  recovery.file_digest(stage.directory / 'wave-request.json'),
                                  self.scope.target_pin, self._worker_pin]))

    def preview(self):
        receipt = self._receipt()
        if receipt is not None:
            return self._public(receipt)
        try:
            stage = paused_stage(self.scope.root, self.scope.campaign_id, self.scope.iteration, self.scope.task_id)
            checkpoint = self._checkpoint(stage)
        except Refused:
            raise
        except Exception:
            raise Refused('pause_unavailable', 'The retained Factory pause is unavailable or ineligible.') from None
        batch = stage.batches[-1]
        expires = int(time.time()) + 120
        challenge = f'{expires}:{checkpoint}'
        return dict(self.identity, status='preview', wave_id=stage.directory.name, pause_id=batch.pause['obs_id'],
                    checkpoint=checkpoint, confirmation=f'{challenge}:{self._mac(challenge)}', expires_at=expires,
                    iterations=stage.campaign['iterations_k'], deliveries_per_iteration=stage.request['deliveries_per_run'],
                    dry_run=self.scope.dry_run)

    def apply(self, confirmation):
        if not self._key:
            raise Refused('observer', 'Recovery requires an operator session.')
        confirmation_sha = hashlib.sha256(confirmation.encode()).hexdigest()
        with self._mutex:
            receipt = self._receipt()
            if receipt is not None:
                if receipt['confirmation_sha256'] == confirmation_sha:
                    return self._public(receipt)
                raise Refused('already_requested', 'Recovery was already requested for this campaign.')
            if self._submitting:
                raise Refused('already_submitting', 'A recovery request is being checked. Refresh its status.')
            if self.scope.dry_run:
                raise Refused('preview_only', 'This recovery service runs in preview-only mode.')
            if self.scope.target is None:
                raise Refused('runtime_unavailable', 'The pinned Q4 recovery runtime is unavailable.')
            match = CONFIRMATION.fullmatch(confirmation)
            if not match:
                raise Refused('invalid_confirmation', 'Preview the current pause before confirming.')
            expires, checkpoint, mac = match.groups()
            if not hmac.compare_digest(mac, self._mac(f'{expires}:{checkpoint}')):
                raise Refused('invalid_confirmation', 'Preview the current pause before confirming.')
            self._check_expiry(expires)

            ready = threading.Event()
            response = {}
            thread = threading.Thread(target=self._restore, args=(expires, checkpoint, confirmation_sha, response, ready),
                                      name=f'cockpit-recovery-{self.scope.campaign_id}', daemon=False)
            self._submitting = True
            try:
                thread.start()
            except RuntimeError:
                self._submitting = False
                raise Refused('worker_unavailable', 'The host recovery worker could not start.') from None
        if not ready.wait(timeout=30):
            raise Refused('ack_pending', 'The host has yet to acknowledge recovery. Refresh its status.')
        if 'error' in response:
            raise response['error']
        return response['receipt']

    @staticmethod
    def _check_expiry(expires):
        if time.time() >= int(expires):
            raise Refused('expired', 'The preview expired. Preview the current pause again.')

    def _restore(self, expires, checkpoint, confirmation_sha, response, ready):
        receipt = None

        def authorize(stage):
            self._check_expiry(expires)
            if self._receipt() is not None:
                raise Refused('already_requested', 'Recovery was already requested for this campaign.')
            if not hmac.compare_digest(self._checkpoint(stage), checkpoint):
                raise Refused('stale_checkpoint', 'The recovery checkpoint changed. Preview the current pause again.')

        def claimed(stage):
            nonlocal receipt
            receipt_id = 'recovery-' + checkpoint
            candidate = dict(self.identity, schema='factory.cockpit-recovery/1', status='accepted',
                             receipt_id=receipt_id, checkpoint=checkpoint, wave_id=stage.directory.name,
                             pause_id=stage.batches[-1].pause['obs_id'], confirmation_sha256=confirmation_sha,
                             accepted_at=time.time())
            atomic_json(self._path, candidate)
            receipt = candidate
            return receipt_id

        def released(release_id):
            receipt.update(status='pause_released', release_id=release_id, released_at=time.time())
            atomic_json(self._path, receipt)
            response['receipt'] = self._public(receipt)
            ready.set()

        # The native operation rechecks the checkpoint inside the pause
        # transaction after the receipt has been durably claimed.
        def verify(stage):
            if receipt is None:
                authorize(stage)
            else:
                self._check_expiry(expires)
                if not hmac.compare_digest(self._checkpoint(stage), checkpoint):
                    raise Refused('stale_checkpoint', 'The recovery checkpoint changed before release.')

        try:
            result = resume_paused_campaign(self.scope.root, self.scope.campaign_id, self.scope.iteration,
                                            self.scope.task_id, runtime=self.scope.target, authorize=verify,
                                            claimed=claimed, released=released, validate_runtime=self._validate_runtime)
            outcome = result['action']
            if outcome == 'campaign_inactive' and result.get('campaign_status') in {'completed', 'stopped_gracefully'}:
                receipt.update(status=result['campaign_status'])
            else:
                receipt.update(status='continuation_blocked', continuation=outcome)
            receipt['finished_at'] = time.time()
            atomic_json(self._path, receipt)
        except Exception as exc:
            if receipt is not None:
                receipt.update(status='release_failed' if 'release_id' not in receipt else 'continuation_failed',
                               code=exc.code if isinstance(exc, Refused) else 'native_recovery_failed',
                               finished_at=time.time())
                try:
                    atomic_json(self._path, receipt)
                    response.setdefault('receipt', self._public(receipt))
                except OSError:
                    response.setdefault('error', Refused('receipt_unconfirmed', 'Refresh the host recovery status.'))
            else:
                response['error'] = exc if isinstance(exc, Refused) else Refused(
                    'checkpoint_blocked', 'The checkpoint changed, is ineligible, or another worker owns its lease.')
        finally:
            with self._mutex:
                self._submitting = False
            ready.set()
