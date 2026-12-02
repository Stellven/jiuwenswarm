"""Produce deterministic, explicitly synthetic interchange examples for the receiver engineer."""

import json
import tempfile
from pathlib import Path

from deploy.lab_agent.offline_demo import FixtureBackend
from jiuwenswarm.lab_agent.evidence import Evidence
from jiuwenswarm.lab_agent.receiver import FixtureReceiver
from jiuwenswarm.lab_agent.service import build_report, verify_received_report


def examples(request):
    with tempfile.TemporaryDirectory() as tmp:
        spool = Evidence(Path(tmp) / "spool")
        attempt = request["attempt_id"]
        directory = spool.directory(attempt)
        fixture = FixtureBackend()
        result = fixture.execute(request, {}, directory, phase=lambda _: None, observation=lambda _: None)
        cleanup = fixture.cleanup(request, [], directory)
        report = build_report(request, 1, result, cleanup, directory)
        report["finalizing_utc"] = "2026-01-01T00:00:01+00:00"
        manifest = spool.seal(attempt, report, max_bytes=request["budgets"]["evidence_bytes"])
        receiver = FixtureReceiver(Path(tmp) / "receiver")
        ack = receiver.receive(
            attempt,
            manifest,
            spool.open_artifact,
            verify_report=lambda r: verify_received_report(request, r, manifest, receiver.objects),
        )
        return {"report": report, "manifest": manifest, "ack": ack}


if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    for key, doc in examples(json.loads((root / "request.json").read_bytes())).items():
        (root / f"{key}.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
