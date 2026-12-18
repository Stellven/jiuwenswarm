"""The isolated worker keeps one durable result for each admitted request."""
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


def pin_request(request):
    from jiuwenswarm.factory.release import digest_of

    packet = {key: value for key, value in request.items() if key != 'job_id'}
    return {**packet, 'job_id': digest_of(packet)}


def experiment_request(*, wave=1, config_sha256='c' * 64):
    return pin_request({
        'schema': 'rsi.engine-experiment/2',
        'case_id': 'b' * 64,
        'factory_id': 'fixture',
        'proposal_sha256': '1' * 64,
        'parent_report_sha256': '2' * 64,
        'config_sha256': config_sha256,
        'recipe': {
            'flash_attention': True,
            'speculation': {'mode': 'ngram-mod', 'batch': 8, 'lookup': 4, 'exact': True},
        },
        'cross_run_decision': {
            'wave': wave,
            'parent_recipe': {'flash_attention': False, 'speculation': None},
            'parent_report_sha256': '4' * 64,
            'execution_constraints': {
                'parent_winner': {'flash_attention': 'off', 'speculation': 'disabled'},
                'dimension_shape': {'C': 2, 'D': 1, 'R': 2},
            },
            'excluded_recipes': [{'flash_attention': False, 'speculation': None}],
            'strategy': 'expand',
        },
    })


class EngineExperimentSchedulerTest(unittest.TestCase):
    def test_source_candidate_requires_a_new_tree_and_preserves_all_recipe_choices(self):
        from jiuwenswarm.factory import engine_experiment, scheduler

        request = experiment_request()
        decision = request['cross_run_decision']
        source = dict(parent_head_tree='a' * 40, head_tree='b' * 40,
                      cc_sha256='c' * 64, bundle_sha256='d' * 64)
        parent = scheduler.engine_recipe_choices(request['recipe'])
        decision.update(
            source=source, strategy='source-candidate', parent_recipe=dict(request['recipe']),
            excluded_recipes=[], execution_constraints={
                'parent_winner': dict(parent, source_tree=source['parent_head_tree']),
                'dimension_shape': {'C': 2, 'D': 1, 'R': 1},
            },
        )
        request = pin_request(request)
        ack = scheduler.admit_engine_experiment(request)
        assert ack == engine_experiment.validate_request(request)
        assert ack['selected']['candidate'] == dict(parent, source_tree=source['head_tree'])
        source['cc_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'job ID'):
            engine_experiment.validate_request(request)
        request['recipe']['flash_attention'] = False
        with self.assertRaisesRegex(ValueError, 'fixed runtime'):
            scheduler.admit_engine_experiment(request)
        request['recipe']['flash_attention'] = True
        source['head_tree'] = source['parent_head_tree']
        with self.assertRaisesRegex(ValueError, 'changed tree'):
            scheduler.admit_engine_experiment(request)

    def test_admits_both_changed_axes_and_scopes_negative_rules(self):
        from jiuwenswarm.factory import scheduler, post_cartesian_predictor

        request = experiment_request()
        ack = scheduler.admit_engine_experiment(request)
        decision = request['cross_run_decision']
        assert ack['wave'] == decision['wave']
        assert ack['parent_report_sha256'] == decision['parent_report_sha256']
        assert ack['execution_constraints'] == decision['execution_constraints']
        assert ack['selected']['parent'] == decision['execution_constraints']['parent_winner']
        assert ack['selected']['candidate'] == scheduler.engine_recipe_choices(request['recipe'])

        forbidden = {'matrix_options': ack['selected']['candidate']}
        with patch.object(post_cartesian_predictor, 'matrix_negative_rules', return_value=[forbidden]):
            with self.assertRaisesRegex(ValueError, 'matrix did not admit'):
                scheduler.admit_engine_experiment(request)
        with patch.object(post_cartesian_predictor, 'matrix_negative_rules',
                          return_value=[{**forbidden, 'pack_id': 'another-pack'}]):
            assert scheduler.admit_engine_experiment(request) == ack

    def test_rejects_excluded_recipe_or_incorrect_dimension(self):
        from jiuwenswarm.factory import scheduler

        request = experiment_request()
        decision = request['cross_run_decision']
        decision['excluded_recipes'].append(request['recipe'])
        with self.assertRaisesRegex(ValueError, 'excluded by retained case evidence'):
            scheduler.admit_engine_experiment(request)
        decision['excluded_recipes'].pop()
        decision['execution_constraints']['dimension_shape']['R'] = 1
        with self.assertRaisesRegex(ValueError, 'declared C/D/R dimensions'):
            scheduler.admit_engine_experiment(request)


@unittest.skipUnless(sys.platform.startswith('linux'), 'The isolated worker requires Linux')
class EngineExperimentWorkerTest(unittest.TestCase):
    def test_runtime_job_rechecks_the_enrolled_application_and_build_receipt(self):
        from jiuwenswarm.factory import engine_experiment as worker

        with TemporaryDirectory() as name:
            root = Path(name)
            cache, job = root / 'cache', root / 'job'
            for path in (cache, job):
                worker.private_directory(path)
            app = cache / 'imported'
            app.mkdir()
            binary = app / 'llama-server'
            binary.write_bytes(b'parent')
            binary.chmod(0o700)
            receipt = cache / 'pinned-build.json'
            build = dict(app=str(app), status='succeeded', head_tree='c' * 40,
                         executable_sha256=worker.file_digest(binary), image_built=False,
                         build_key='a' * 64, runtime_libraries={})
            worker.atomic_json(receipt, build)
            config = dict(head_tree=build['head_tree'], prebuilt_sha256=worker.file_digest(receipt))
            with patch.object(worker, 'lab_python', side_effect=AssertionError('unexpected compile')):
                assert worker.build_once(config, job, cache) == (build, config['prebuilt_sha256'])
                assert worker.build_once(config, job, cache) == (build, config['prebuilt_sha256'])
                binary.write_bytes(b'changed')
                with self.assertRaisesRegex(ValueError, 'executable differs'):
                    worker.build_once(config, job, cache)
                receipt.write_bytes(b'{}')
                with self.assertRaisesRegex(ValueError, 'Changed pinned'):
                    worker.build_once(config, job, cache)

    def test_retry_resumes_build_and_replays_completed_job(self):
        with TemporaryDirectory() as directory:
            self.exercise_retry(Path(directory))

    def exercise_retry(self, tmp_path):
        from jiuwenswarm.factory import engine_experiment as worker
        from jiuwenswarm.factory.engine_experiment_lab import GpuBusyError

        def checksum(raw):
            return hashlib.sha256(raw).hexdigest()

        config = {
            'head_tree': 'c' * 40,
            'gpu_index': 1,
            'reference_index': 0,
            'repeats': 2,
            'gpu_uuid': 'GPU-00000000-0000-0000-0000-000000000001',
            'switches': {'LLAMA_PINNED': '1'},
            'factory_id': 'fixture',
        }
        paths = {name: tmp_path / name for name in (*worker.INPUTS, *worker.DIRECTORIES)}
        config.update({name: str(path) for name, path in paths.items()})
        for name in worker.INPUTS:
            raw = name.encode('utf-8')
            paths[name].write_bytes(raw)
            config[f'{name}_sha256'] = checksum(raw)
        for name in ('cuda', 'lock_dir'):
            paths[name].mkdir()
        config_path = tmp_path / 'operator.json'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        request = experiment_request(config_sha256=checksum(config_path.read_bytes()))
        legacy = {key: value for key, value in request.items() if key != 'cross_run_decision'}
        legacy['schema'] = worker.REQUEST_SCHEMA
        assert worker.validate_request(pin_request(legacy)) is None

        with self.assertRaisesRegex(ValueError, 'Invalid speculative decoding recipe'):
            worker.validate_request(dict(request, recipe={
                'flash_attention': False,
                'speculation': {'mode': 'ngram-cache', 'batch': 4, 'lookup': 8, 'exact': True},
            }))

        builds = []
        measurements = []

        def build(module, arguments, **mounts):
            builds.append(module)
            assert arguments[-1] == 'fresh'
            assert mounts['readonly'] == (paths['bundle'], paths['cuda'])
            assert mounts['writable'] == (paths['cache'],)
            app = paths['cache'] / 'app'
            app.mkdir()
            binary = app / 'llama-server'
            binary.write_bytes(b'native')
            binary.chmod(0o700)
            return {
                'status': 'succeeded',
                'image_built': False,
                'app': str(app),
                'build_key': 'd' * 64,
                'head_tree': config['head_tree'],
                'executable_sha256': checksum(binary.read_bytes()),
                'runtime_libraries': {},
            }

        def measure(build, _, recipe, directory):
            measurements.append(recipe)
            assert build['app'] == str(paths['cache'] / 'app')
            assert directory.is_relative_to(paths['root'])
            if len(measurements) == 1:
                raise GpuBusyError('lease already reserved')
            return {
                'gpu_uuid': config['gpu_uuid'], 'parity': False, 'mismatch': {'sample': '\u00e9'}, 'tok_s': 53.125,
            }

        mock_build = patch.object(worker, 'lab_python', build)
        self.addCleanup(mock_build.stop)
        mock_build.start()

        with patch.object(worker.scheduler, 'admit_engine_experiment',
                          wraps=worker.scheduler.admit_engine_experiment) as admit:
            with self.assertRaises(GpuBusyError):
                worker.execute(request, config_path, measure)
            result = worker.execute(request, config_path, measure)
            admit.assert_called_once_with(request)

        assert builds == ['jiuwenswarm.factory.gui_wave_lab']
        assert measurements == [request['recipe']] * 2
        assert result['request'] == request
        ack = result['scheduler']
        assert ack['job_id'] == request['job_id']
        assert ack['wave'] == 1
        assert ack['recipe'] == request['recipe']
        assert json.loads(result['report_json'])['gpu_uuid'] == config['gpu_uuid']
        assert result['report_sha256'] == checksum(result['report_json'].encode('utf-8'))
        assert json.loads(result['report_json'])['mismatch'] == {'sample': '\u00e9'}
        assert 'app' not in result['build']
        build_receipt = paths['root'] / 'jobs' / request['job_id'] / 'build.json'
        assert result['build_receipt_sha256'] == checksum(build_receipt.read_bytes())

        with self.assertRaisesRegex(ValueError, 'bind the exact request'):
            worker.execute(dict(request, proposal_sha256='3' * 64), config_path, measure)
        with self.assertRaisesRegex(ValueError, 'already bound'):
            worker.execute(pin_request(dict(request, proposal_sha256='3' * 64)), config_path, measure)
        paths['reference'].write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'reference.*SHA-256'):
            worker.execute(experiment_request(wave=2, config_sha256=request['config_sha256']),
                           config_path, measure)
        assert worker.execute(request, config_path, measure) == result
        assert len(builds) == 1
        assert len(measurements) == 2

@unittest.skipUnless(sys.platform.startswith('linux'), 'The isolated worker requires Linux')
def test_matrix_receipt_binds_scheduler_row_and_measured_subject(tmp_path):
    import pytest
    from jiuwenswarm.factory import engine_experiment as worker

    request = experiment_request()
    del request['cross_run_decision']
    request.update(
        schema=worker.MATRIX_REQUEST_SCHEMA,
        subject={'head_tree': 'a' * 40, 'build_key': 'b' * 64,
                 'executable_sha256': 'c' * 64, 'model_sha256': 'd' * 64},
        matrix={'wave': 1, 'decision_sha256': 'e' * 64, 'candidate_sha256': 'f' * 64,
                'candidate_id': 'reserved', 'choices': {'C': 'new', 'D': 'q2', 'R': 'fast'}},
    )
    request = pin_request(request)
    binding = worker.validate_request(request)
    with pytest.raises(ValueError, match='native Lab delivery'):
        worker.execute(request, tmp_path / 'worker.json', None)
    config = {'root': str(tmp_path)}
    reservations = tmp_path / 'matrix-reservations'
    reservations.mkdir()
    pin = reservations / f"{request['job_id']}.json"
    worker.atomic_json(pin, dict(request, proposal_sha256='0' * 64))
    with pytest.raises(ValueError, match='Scheduler reservation'):
        worker.verify_matrix_reservation(config, request)
    worker.atomic_json(pin, request)
    worker.verify_matrix_reservation(config, request)
    with patch.object(worker.scheduler, 'admit_engine_experiment', side_effect=AssertionError('second ranking')):
        assert worker.scheduler_admission(tmp_path, request, binding) == binding
    subject = request['subject']
    worker.verify_matrix_result(request, subject, subject)
    with pytest.raises(ValueError, match='different pack'):
        worker.verify_matrix_result(request, subject, {'model_sha256': '0' * 64})
    with pytest.raises(ValueError, match='reserved matrix subject'):
        worker.verify_matrix_result(request, dict(subject, executable_sha256='0' * 64))
