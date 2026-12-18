import os
from types import SimpleNamespace

from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter
from jiuwenswarm.factory.store import Store


def test_scheduler_runs_prioritize_active_and_wave_runs_over_cc_ingest(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    wave = tmp_path / 'gui-wave-example' / 'factory-1'
    maintenance = tmp_path / '.cc-factory'
    with Store(wave) as store:
        store.create_task(dict(task_id='wave-old', objective='Run wave', created=20))
        store.create_task(dict(task_id='wave-new', objective='Run wave', created=30, target='bluezone-sm89'))
    os.utime(wave / 'factory.sqlite', (30, 30))
    with Store(maintenance) as store:
        store.create_task(dict(task_id='ccingest-old', objective='Ingest capsule', created=40))
        store.create_task(dict(task_id='ccingest-new', objective='Ingest capsule', created=50))

    active = dict(run_id='crun-active', task_id='active', created_at=10, controller_running=True,
                  target={}, target_profile='bluezone-sm89')
    scheduler = SimpleNamespace(listing=lambda: {'runs': [active], 'active_controllers': ['crun-active']})
    factory = FactoryLoopAdapter(scheduler_service=scheduler, extra_store_dirs=[wave, maintenance]).collect()

    rows = factory['scheduler_runs']
    assert [row['task_id'] for row in rows] == ['active', 'wave-new', 'wave-old', 'ccingest-new', 'ccingest-old']
    assert [row['target'] for row in rows] == ['bluezone-sm89', 'bluezone-sm89', None, 'cc-factory', 'cc-factory']
