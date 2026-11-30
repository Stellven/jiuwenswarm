#!/usr/bin/env python3
"""A guided run of the checks and figures, one command at a time, for showing the work in a terminal.

    python tools/so_tour.py            the short tour, six commands; press Enter to go to the next one
    python tools/so_tour.py --full     all fourteen commands
    python tools/so_tour.py --auto 6   go on by itself, 6 seconds after each command
    python tools/so_tour.py --from 9   start at step 9
    python tools/so_tour.py --list     the steps

Every command is run for real, from this directory, and its output is printed as it comes. Where the output is long
only the named part is shown, and the lines left out are counted on the screen. Nothing in the repository is changed:
the fault steps work on temporary copies, and the last step regenerates files with the same content.
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
TARGET = "spec/muse-spark-open-on-dgx-spark/target"
OUT = (pathlib.Path(tempfile.gettempdir()) / "so-tour" / "muse-80").as_posix()
MEASURED = "runs/muse-measured-2026-11-20/control"

# title, command, parts of the output to show, texts whose lines are lit up.
# A part: ("head", n), ("tail", n), ("from", text, n), ("grep", text), ("all",), or ("live",): every line as it comes.
STEPS = [
    ("The target: what the project has not decided yet",
     f"python tools/so_check.py check {TARGET}",
     [("head", 18), ("from", "mechanism mech/hot-expert-residency", 14), ("tail", 1)], ["Blocking issues", "candidate", "Conclusion"]),
    ("The Muse engine as 36 components, each derived from Strata or ds4",
     "python tools/so_check.py system sys/muse-on-spark",
     [("head", 31), ("tail", 1)], ["Component nodes", "Conclusion"]),
    ("Where every sentence of that description comes from",
     "python tools/so_derive.py examples/systems/muse --dry-run",
     [("grep", "sys/muse-on-spark:"), ("grep", " texts:"), ("grep", "read by:")], ["texts:", "read by"]),
    ("The node level: one of the 44 generic node types",
     "python tools/so_tour.py --show ontology/node-types.draft.yaml 425 447",
     [("all",)], ["id: expert-cache", "needed_when", "rules:"]),
    ("The same in the Muse design: two nodes, each of a type",
     "python tools/so_tour.py --show examples/systems/muse/nodes.yaml 129 154",
     [("all",)], ["type: expert-cache", "type: residency-policy", "settles:"]),
    ("Types, Strata's nodes and the Muse nodes are kept in step",
     "python tools/so_nodetypes.py check",
     [("all",)], ["0 problems"]),
    ("A planted fault: two components own the same state",
     "python tools/so_demo.py two-owners",
     [("all",)], ["Fault:", "After:", "more than one owner"]),
    ("A planted fault: a budget in a memory pool this machine does not have",
     "python tools/so_demo.py gpu-memory-pool",
     [("all",)], ["Fault:", "After:", "gpu_memory"]),
    ("Three more planted faults, at the other levels",
     "python tools/so_selftest.py C01 A06 B05",
     [("all",)], ["reported", "faults planted"]),
    ("Figures from the descriptions alone, before anything is built",
     f"python tools/so_assess.py sys/muse-on-spark --spec {TARGET} --environment env/dgx-spark-measured-20261119 "
     f"--budget-gb 80 --backtest runs/strata-backtest-02 --out {OUT} --root .",
     [("tail", 3)], ["upper bound", "estimates:"]),
    ("Measured on the DGX Spark this morning: the server's own timings",
     f"python tools/so_tour.py --grep \"eval time\" {MEASURED}/server.log",
     [("all",)], ["|        eval time"]),
    ("What I computed beforehand, beside what was measured",
     "python tools/so_measured.py control",
     [("all",)], ["upper bound on decode", "holds", "inside the range", "below the range", "times longer", "equal",
                  "inside what was measured"]),
    ("The factory's own Intent and Requirements stages on these files (stored results)",
     "python validation/intake/real-2026-11-19/analyse.py",
     [("grep", "===== query"), ("grep", "Intent:"), ("grep", "readiness"), ("grep", "node-types.yaml"),
      ("grep", "system.yaml"), ("grep", "nodes.yaml  "), ("grep", "Requirements:")],
     ["needs_clarification", "node-types.yaml", "system.yaml", "nodes.yaml", "halted"]),
    ("One command runs every step (the self-test is left out here; it adds three minutes)",
     "python tools/so_run_all.py --no-selftest",
     [("live",)], ["open ", "RESULT"]),
]

# The short tour: the system level, the node level (a type, then nodes of an engine), one planted fault, the figures
# beside the measurement, and the one command that runs everything.
SHORT = [2, 4, 5, 7, 12, 14]

OPEN = ["The target leaves 7 items undecided, among them the memory budget and the context length.",
        "21 of 33 figures do not meet the pass marks for the node types; every reader in those checks is a Claude subagent.",
        "The first-token estimate leaves out computing: measured 10 to 15 times longer on the bench's baseline.",
        "Next on the DGX Spark: the same model with an expert cache on the GPU, and Strata on the same machine."]

C = {"head": "\033[1;97m", "cmd": "\033[96m", "dim": "\033[90m", "mark": "\033[93m", "off": "\033[0m"}


def show(path, first, last):
    """Lines FIRST to LAST of a file, as they are."""
    lines = (ROOT / path).read_text(encoding="utf-8").splitlines()
    print("\n".join(lines[int(first) - 1:int(last)]))


def grep(text, path):
    """The lines of a file that contain TEXT, from the first ' | task' on where there is one (a server log)."""
    for ln in (ROOT / path).read_text(encoding="utf-8", errors="replace").splitlines():
        if text in ln:
            print(ln[ln.index("| task") + 2:] if "| task" in ln else ln)


def chosen(lines, parts):
    """The lines to print: (text, or None with a count of lines left out)."""
    if parts == [("all",)]:
        return [(ln, None) for ln in lines]
    if all(p[0] == "grep" for p in parts):
        keep = [ln for ln in lines if any(p[1] in ln for p in parts)]
        return [(ln, None) for ln in keep] + [(None, len(lines) - len(keep))]
    spans = []
    for p in parts:
        if p[0] == "head":
            spans.append((0, min(p[1], len(lines))))
        elif p[0] == "tail":
            spans.append((max(0, len(lines) - p[1]), len(lines)))
        elif p[0] == "from":
            i = next((k for k, ln in enumerate(lines) if p[1] in ln), None)
            if i is not None:
                spans.append((i, min(i + p[2], len(lines))))
    out, at = [], 0
    for a, b in sorted(spans):
        a = max(a, at)
        if a > at:
            out.append((None, a - at))
        out += [(ln, None) for ln in lines[a:b]]
        at = max(at, b)
    if at < len(lines):
        out.append((None, len(lines) - at))
    return out


def run(n, of, title, cmd, parts, marks):
    print(f"\n{C['head']}[{n}/{of}] {title}{C['off']}")
    print(f"{C['cmd']}$ {cmd}{C['off']}", flush=True)
    t0 = time.time()
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    live = parts == [("live",)]
    r = subprocess.Popen(cmd.replace("python ", f'"{sys.executable}" -u ', 1), cwd=ROOT, env=env, shell=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    lines = []
    for raw in r.stdout:
        text = raw.decode("utf-8", "replace").rstrip("\r\n")
        lines.append(text)
        if live:                                   # a long step: every line as it comes
            print(f"{C['mark']}{text}{C['off']}" if any(m in text for m in marks) else text, flush=True)
    r.wait()
    while lines and not lines[-1]:
        lines.pop()
    for text, skipped in ([] if live else chosen(lines, parts)):
        if text is None:
            print(f"{C['dim']}    ... {skipped} more line{'s' if skipped != 1 else ''} not shown ...{C['off']}")
        elif any(m in text for m in marks):
            print(f"{C['mark']}{text}{C['off']}")
        else:
            print(text)
    print(f"{C['dim']}(ran in {time.time() - t0:.1f} s" + (f", exit code {r.returncode}" if r.returncode else "") + f"){C['off']}", flush=True)


def main():
    args = sys.argv[1:]
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8", errors="replace")
    if args[:1] == ["--show"]:
        return show(*args[1:4])
    if args[:1] == ["--grep"]:
        return grep(*args[1:3])
    if "--list" in args:
        for i, (title, cmd, _, _) in enumerate(STEPS, 1):
            print(f"{i:2}{'  short' if i in SHORT else '       '}  {title}\n             {cmd}")
        return
    if os.name == "nt":
        os.system("chcp 65001 >NUL")              # UTF-8 for the arrow in the checker's lines; this also switches colours on
    auto = float(args[args.index("--auto") + 1]) if "--auto" in args else None
    start = int(args[args.index("--from") + 1]) if "--from" in args else 1
    width = shutil.get_terminal_size((120, 30)).columns
    print(f"{C['head']}System Ontology: from a description of a model, a machine and a target to an engine's parts "
          f"and its numbers{C['off']}")
    print("First use case: an inference engine for Meta Muse Spark Open on NVIDIA DGX Spark.")
    print(f"{C['dim']}Every command below runs now, in {ROOT.name}/. Long output is cut where marked.{C['off']}")
    steps = STEPS if "--full" in args else [STEPS[i - 1] for i in SHORT]
    for i, (title, cmd, parts, marks) in enumerate(steps, 1):
        if i < start:
            continue
        if auto is None:
            input(f"{C['dim']}{'-' * min(width - 1, 100)}\nEnter for the next step {C['off']}")
        else:
            time.sleep(auto)
        run(i, len(steps), title, cmd, parts, marks)
    if auto is None:
        input(f"{C['dim']}{'-' * min(width - 1, 100)}\nEnter for what is open {C['off']}")
    print(f"\n{C['head']}What is open{C['off']}")
    for line in OPEN:
        print("  - " + line)


if __name__ == "__main__":
    main()
