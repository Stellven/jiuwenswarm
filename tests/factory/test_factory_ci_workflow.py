"""Evaluate Factory CI's trigger and job rules against local GitHub event fixtures."""

from pathlib import Path
import re

import pytest
import yaml


WORKFLOW = Path(__file__).resolve().parents[2] / '.github/workflows/factory-ci.yml'
FACTORY = {'factory'}
M2_QA = FACTORY | {'bluezone-release-offline'}
DEFAULT_PR_ACTIONS = {'opened', 'synchronize', 'reopened'}
REPOSITORY = 'Stellven/Inferece-Engine-SW-Factory'


@pytest.fixture(scope='module')
def workflow():
    # Preserve GitHub's `on` key instead of interpreting it as a YAML 1.1 boolean.
    return yaml.load(WORKFLOW.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)


def pull_request(number, base, head, *, action='synchronize', fork=False):
    return {'event_name': 'pull_request', 'ref': f'refs/pull/{number}/merge', 'event': {
        'action': action,
        'pull_request': {
            'base': {'ref': base, 'repo': {'full_name': REPOSITORY}},
            'head': {'ref': head, 'repo': {'full_name': 'contributor/factory' if fork else REPOSITORY}},
        },
    }}


def selected_jobs(workflow, github):
    """Evaluate the event filters and equality clauses used by this workflow."""
    event_name = github['event_name']
    if event_name not in workflow['on']:
        return set()
    filters = workflow['on'][event_name] or {}
    assert filters.keys() <= {'branches', 'types'}
    base_ref = ''
    if event_name == 'pull_request':
        event = github['event']
        if event['action'] not in filters.get('types', DEFAULT_PR_ACTIONS):
            return set()
        base_ref = event['pull_request']['base']['ref']
        branch = base_ref
    else:
        if not github['ref'].startswith('refs/heads/'):
            return set()
        branch = github['ref'].removeprefix('refs/heads/')
    if 'branches' in filters and branch not in filters['branches']:
        return set()

    context = {'event_name': event_name, 'base_ref': base_ref, 'ref': github['ref']}
    selected = set()
    for name, job in workflow['jobs'].items():
        if 'if' not in job:
            selected.add(name)
            continue
        comparisons = []
        for clause in job['if'].split('||'):
            match = re.fullmatch(r"github\.(\w+) == '([^']+)'", clause.strip())
            assert match, f'Unsupported workflow condition: {clause}'
            field, value = match.groups()
            comparisons.append(context[field].casefold() == value.casefold())
        if any(comparisons):
            selected.add(name)
    return selected


@pytest.mark.parametrize(('github', 'expected'), [
    # Base/head refs from Stellven/Inferece-Engine-SW-Factory PRs 356, 339, 301 and 309.
    pytest.param(pull_request(356, 'fix/337-scheduler-deadline-replay', 'fix/342-scheduler-gateway-retry'),
                 FACTORY, id='stacked-356'),
    pytest.param(pull_request(339, 'fix/326-codex-capacity-pause', 'fix/337-scheduler-deadline-replay'),
                 FACTORY, id='stacked-339'),
    pytest.param(pull_request(301, 'feat/226-lab-screening', 'follow-up/pr273-screening-review-20261214'),
                 FACTORY, id='stacked-301'),
    pytest.param(pull_request(309, 'M2', 'feat/299-bluezone-m2-browser-gate'), M2_QA, id='m2-pr-309'),
    pytest.param(pull_request(901, 'feat/299-bluezone-m2-browser-gate', 'ci/361-stacked-factory'),
                 FACTORY, id='proposed-child-of-309'),
    pytest.param(pull_request(900, 'fix/parent', 'M2', fork=True), FACTORY, id='fork-head-named-m2'),
    pytest.param(pull_request(900, 'M2', 'fix/fork-head', action='opened', fork=True), M2_QA, id='fork-pr-to-m2'),
    pytest.param(pull_request(309, 'M2', 'feat/299-bluezone-m2-browser-gate', action='closed'),
                 set(), id='closed-pr'),
    # Canonical M2 ref from the integration of PR 293.
    pytest.param({'event_name': 'push', 'ref': 'refs/heads/M2',
                  'sha': '3f4c70d38748e468ed0edfd356a4acf59c4f8593'}, M2_QA, id='m2-push'),
    pytest.param({'event_name': 'push', 'ref': 'refs/heads/fix/337-scheduler-deadline-replay'},
                 set(), id='parent-push'),
    pytest.param({'event_name': 'push', 'ref': 'refs/tags/M2'}, set(), id='m2-tag-push'),
])
def test_factory_ci_event_matrix(workflow, github, expected):
    assert selected_jobs(workflow, github) == expected


@pytest.mark.parametrize('event_name', [
    'pull_request_target', 'workflow_run', 'workflow_call', 'workflow_dispatch', 'repository_dispatch', 'merge_group',
])
def test_m2_ref_cannot_enable_an_indirect_trigger(workflow, event_name):
    assert selected_jobs(workflow, {'event_name': event_name, 'ref': 'refs/heads/M2'}) == set()


def test_factory_ci_jobs_keep_the_offline_boundary(workflow):
    assert workflow['permissions'] == {'contents': 'read'}
    assert workflow['env']['BLUEZONE_LIVE'] == '0'
    assert workflow['env']['CUDA_VISIBLE_DEVICES'] == ''
    assert workflow['env']['HF_HUB_OFFLINE'] == '1'
    assert workflow['env']['TRANSFORMERS_OFFLINE'] == '1'
    assert set(workflow['on']) == {'pull_request', 'push'}
    assert set(workflow['jobs']) == M2_QA
    assert not re.search(r'\b(?:secrets|github\.token)\b', WORKFLOW.read_text(encoding='utf-8'))
    for job in workflow['jobs'].values():
        assert job['runs-on'] == 'ubuntu-latest'
        assert not {'environment', 'permissions', 'uses'} & job.keys()
        checkout = [step for step in job['steps'] if step.get('uses') == 'actions/checkout@v4']
        assert len(checkout) == 1
        assert checkout[0]['with'] == {'persist-credentials': 'false'}
        for step in job['steps']:
            if 'uses' in step:
                assert step['uses'] in {'actions/checkout@v4', 'actions/setup-python@v5', 'actions/setup-node@v4'}
            assert not re.search(
                r'\bbrowser-release-check\b|\bm2_release_poller\b|--release-gate', step.get('run', ''),
            )
