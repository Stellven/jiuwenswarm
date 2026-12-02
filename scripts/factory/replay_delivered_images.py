"""Replay a tiny model through the four sealed Spark delivery manifests."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import time
import urllib.request


FIXTURE_URL = (
    'https://huggingface.co/ggml-org/models-moved/resolve/'
    '499bc8821c6b12b4e53c5bffcb21ec206f212d81/tinyllamas/stories260K.gguf'
)
FIXTURE_SHA256 = '270cba1bd5109f42d03350f60406024560464db173c0e387d91f0426d3bd256d'
FIXTURE_BYTES = 1185376
CASE_TAGS = {
    '6-compose-ttft-features': 'bounded-6-compose-ttft-features-a1ca89dbaba2',
    'muse-nvfp4-preload': 'm2-preloader-4ae2a297f52a',
    'muse-q2-ttft-v2': 'bounded-muse-q2-ttft-v2-b3747a6909f0',
    'star-deepseek-v2': 'bounded-star-deepseek-v2-556e8bac7669',
}
PROBE = {
    'prompt': 'Once upon a time', 'n_predict': 12, 'temperature': 0.0, 'seed': 42, 'cache_prompt': False,
}


def prepare_fixture(path):
    if path.is_file():
        content = path.read_bytes()
    else:
        with urllib.request.urlopen(FIXTURE_URL, timeout=25) as response:
            content = response.read(FIXTURE_BYTES + 1)
    if len(content) != FIXTURE_BYTES or hashlib.sha256(content).hexdigest() != FIXTURE_SHA256:
        raise RuntimeError('Stories260K does not match the pinned fixture')
    if not path.exists():
        path.write_bytes(content)
    # The parent directory can remain private while the container reads its single bound file.
    path.chmod(0o644)


def docker(*args, timeout=20):
    return subprocess.check_output(['docker', *args], text=True, timeout=timeout)


def wait_for_engine(container):
    for _ in range(30):
        check = subprocess.run(
            ['docker', 'exec', container, 'curl', '-fsS', '--max-time', '1', 'http://127.0.0.1:8080/health'],
            capture_output=True, timeout=4,
        )
        if check.returncode == 0:
            return
        if docker('inspect', '--format', '{{.State.Running}}', container).strip() != 'true':
            raise RuntimeError('Engine exited before readiness')
        time.sleep(0.2)
    raise RuntimeError('Engine did not reach readiness')


def replay(case, row, fixture, output_dir):
    tag = 'factory/lab-build:' + CASE_TAGS[case]
    manifest_image, = json.loads(docker('image', 'inspect', '--platform', 'linux/arm64', tag))
    index_image, = json.loads(docker('image', 'inspect', tag))
    manifest = row['manifest']
    if manifest_image.get('Descriptor', {}).get('digest') != manifest or manifest_image['Architecture'] != 'arm64':
        raise RuntimeError(f'{case}: the local image does not match the delivered ARM64 manifest')

    started = time.monotonic()
    container = docker(
        'run', '-d', '--gpus', 'all', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges', '--cpus', '2', '--memory', '1g', '--memory-swap', '1g',
        '--mount', f'type=bind,source={fixture},target=/fixture.gguf,readonly',
        '--pull', 'never', index_image['Id'], '-m', '/fixture.gguf', '-ngl', '0', '-c', '128',
        '-t', '2', '--host', '127.0.0.1', '--port', '8080',
    ).strip()
    try:
        wait_for_engine(container)
        startup_s = round(time.monotonic() - started, 4)
        runs = []
        for _ in range(2):
            request_started = time.monotonic()
            response = json.loads(docker(
                'exec', container, 'curl', '-fsS', '--max-time', '8', '-H', 'Content-Type: application/json',
                '-d', json.dumps(PROBE), 'http://127.0.0.1:8080/completion',
            ))
            if not response.get('content', '').strip() or response.get('tokens_predicted') != PROBE['n_predict']:
                raise RuntimeError(f'{case}: the engine did not return the expected nonempty 12-token completion')
            runs.append(dict(response=response, elapsed_s=round(time.monotonic() - request_started, 4)))
        if runs[0]['response']['content'] != runs[1]['response']['content']:
            raise RuntimeError(f'{case}: repeated greedy completions differ')
        return dict(
            release=row['release'], manifest=manifest, index=index_image['Id'], request=row['request'],
            startup_s=startup_s, runs=runs,
        )
    finally:
        with (output_dir / f'{case}.engine.log').open('w', encoding='utf-8') as log:
            subprocess.run(
                ['docker', 'logs', container], stdout=log, stderr=subprocess.STDOUT, check=False, timeout=20,
            )
        docker('rm', '-f', container)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('evidence_root', type=Path, help='Directory containing bounded-four/verified-delivery-matrix.json')
    args = parser.parse_args()
    output_dir = args.evidence_root.resolve() / 'integration-replay'
    output_dir.mkdir(parents=True, exist_ok=True)
    fixture = output_dir / 'stories260K.gguf'
    prepare_fixture(fixture)
    matrix = json.loads((args.evidence_root / 'bounded-four/verified-delivery-matrix.json').read_text(encoding='utf-8'))
    if set(matrix) != set(CASE_TAGS):
        raise RuntimeError('Replay needs the exact four-case delivery matrix')
    evidence = dict(fixture=dict(url=FIXTURE_URL, sha256=FIXTURE_SHA256), probe=PROBE, results={})
    result_path = output_dir / 'actual-inference.json'
    for case, row in matrix.items():
        evidence['results'][case] = replay(case, row, fixture, output_dir)
        result_path.write_text(json.dumps(evidence, indent=2) + '\n', encoding='utf-8')
        print(case, 'passed', flush=True)
    print('Replay evidence:', result_path)


if __name__ == '__main__':
    main()
