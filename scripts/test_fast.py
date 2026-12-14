r"""Run the unit tests in parallel, one test module per process, slowest first (rescue slice 0, 2026-12-14).

The serial run (`python -m unittest discover -s tests`) took ~9.5 min for ~1870 tests. This runs every
`tests/test_*.py` module as its own `python -m unittest` process on a thread pool, remembers each module's time in
data/test-durations.json so the slowest start first next time, prints the slowest modules and every failure's output,
and exits with the real result.

    .venv\Scripts\python.exe scripts\test_fast.py              # everything
    .venv\Scripts\python.exe scripts\test_fast.py --changed    # only modules touched by the working-tree changes
    .venv\Scripts\python.exe scripts\test_fast.py test_runtime test_scheduled   # named modules
    --ci  report "not elevated" like scripts/ci_tests.py (GitHub's runners are Administrator)
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
DURATIONS = ROOT / "data" / "test-durations.json"
# Modules that use the real desktop (clipboard, windows, focus, keyboard): one at a time, in their own lane.
SERIAL = {"test_clipboard", "test_windows_flow", "test_app_window", "test_desktop_controls",
          "test_free_input", "test_uia_actions", "test_background_desk", "test_desktop_d1", "test_uia",
          "test_screen", "test_command_window", "test_windows_settings_power"}
ALWAYS = ("test_runtime", "test_quick_intents")   # the core path: part of every --changed run
# Each process would start numpy/onnxruntime with one thread per core: 8 processes x 16 threads ran this laptop out of
# memory ("OpenBLAS error: Memory allocation still failed"). One math thread per test process.
ONE_THREAD = {"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
SLOW_LIMIT = 20.0   # seconds; a module over this is reported so it gets fixed, not tolerated
_CI_BOOT = ("import sys, unittest; from unittest.mock import patch; sys.path.insert(0, r'{root}'); "
            "from chutku.core import elevation; "
            "p = patch.object(elevation, '_query_token', return_value=False); p.start(); "
            "unittest.main(module=None, argv=['unittest', 'discover', '-s', 'tests', '-p', '{mod}.py'])")


def modules():
    return sorted(p.stem for p in TESTS.glob("test_*.py"))


def changed_modules(every):
    """Test modules that import a changed chutku module (by dotted name or `from chutku... import name`)."""
    out = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
    paths = [line[3:].strip().strip('"') for line in out.splitlines() if line[3:].strip().endswith(".py")]
    picked = set(ALWAYS)
    names = set()
    for path in paths:
        path = path.replace("\\", "/")
        if path.startswith("tests/test_"):
            picked.add(Path(path).stem)
        elif path.startswith("chutku/"):
            dotted = path[:-3].replace("/", ".").removesuffix(".__init__")
            names.add(dotted)
    if names:
        patterns = []
        for dotted in names:
            parent, _, leaf = dotted.rpartition(".")
            patterns.append(re.escape(dotted) + r"\b")
            if parent:
                patterns.append(rf"from {re.escape(parent)} import [^\n]*\b{re.escape(leaf)}\b")
        rule = re.compile("|".join(patterns))
        for name in every:
            try:
                if rule.search((TESTS / f"{name}.py").read_text(encoding="utf-8", errors="replace")):
                    picked.add(name)
            except OSError:
                pass
    return sorted(n for n in picked if n in every)


def run_one(name, ci):
    command = [sys.executable, "-X", "utf8"]
    if ci:
        command += ["-c", _CI_BOOT.format(root=ROOT, mod=name)]
    else:   # discover -s tests puts tests/ on sys.path, as the serial run does ("from agent_fakes import ...")
        command += ["-m", "unittest", "discover", "-s", "tests", "-p", f"{name}.py"]
    started = time.monotonic()
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env={**os.environ, **ONE_THREAD, "PYTHONIOENCODING": "utf-8"})
    seconds = time.monotonic() - started
    tail = done.stderr.strip().splitlines()[-1:] or [""]
    match = re.search(r"Ran (\d+) tests?", done.stderr)
    return {"name": name, "ok": done.returncode == 0, "seconds": seconds, "tests": int(match.group(1)) if match else 0,
            "summary": tail[0], "output": (done.stdout + done.stderr)[-6000:]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("names", nargs="*", help="test modules (test_x); default: all")
    parser.add_argument("--changed", action="store_true", help="only modules touched by uncommitted changes")
    parser.add_argument("-j", "--jobs", type=int, default=max(2, (os.cpu_count() or 4) // 2))
    parser.add_argument("--ci", action="store_true")
    args = parser.parse_args(argv)
    every = modules()
    chosen = [n.removesuffix(".py") for n in args.names] or (changed_modules(every) if args.changed else every)
    unknown = [n for n in chosen if n not in every]
    if unknown:
        print("unknown test modules: " + ", ".join(unknown))
        return 2
    try:
        known = json.loads(DURATIONS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    serial = [n for n in chosen if n in SERIAL]
    parallel = sorted((n for n in chosen if n not in SERIAL), key=lambda n: -known.get(n, 30.0))
    results, lock, started = [], threading.Lock(), time.monotonic()

    def record(result):
        with lock:
            results.append(result)
            mark = "ok  " if result["ok"] else "FAIL"
            print(f"{mark} {result['seconds']:6.1f}s {result['name']} ({result['tests']})", flush=True)

    def serial_lane():
        for name in serial:
            record(run_one(name, args.ci))

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        lane = threading.Thread(target=serial_lane, name="serial-lane")
        lane.start()
        for future in [pool.submit(run_one, name, args.ci) for name in parallel]:
            record(future.result())
        lane.join()
    wall = time.monotonic() - started
    known.update({r["name"]: round(r["seconds"], 2) for r in results})
    try:
        DURATIONS.parent.mkdir(parents=True, exist_ok=True)
        DURATIONS.write_text(json.dumps(dict(sorted(known.items())), indent=1), encoding="utf-8")
    except OSError:
        pass
    failed = [r for r in results if not r["ok"]]
    for r in failed:
        print(f"\n===== {r['name']} =====\n{r['output']}")
    print("\nSlowest modules:")
    for r in sorted(results, key=lambda r: -r["seconds"])[:15]:
        print(f"  {r['seconds']:6.1f}s {r['name']}" + ("   <- over the limit" if r["seconds"] > SLOW_LIMIT else ""))
    total = sum(r["tests"] for r in results)
    print(f"\n{len(results)} modules, {total} tests, {wall:.0f} s wall, {len(failed)} failed module(s)"
          + (": " + ", ".join(r["name"] for r in failed) if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
