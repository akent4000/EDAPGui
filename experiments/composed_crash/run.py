"""Compose existing public experiments in a disposable directory and run synthetic tests."""
import ast
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]

def main(recovery=False):
    env = dict(os.environ, EDAP_SOURCE_ROOT=str(ROOT), EDAP_PUBLIC_SOURCE=str(ROOT),
               PYTHONDONTWRITEBYTECODE="1")
    os.environ["EDAP_SOURCE_ROOT"] = str(ROOT)
    dock = ROOT / "experiments" / "dock_origin"
    final = ROOT / "experiments" / "final_observation"
    sys.path[:0] = [str(dock), str(final)]
    import build_dock_origin_patch as d
    import build_final_observation_patch as f
    with tempfile.TemporaryDirectory(prefix="edap-composed-offline-") as name:
        target = Path(name)
        for file, transforms in (
            ("elite_task_plan.py", (d.task_source,)),
            ("route_task_orchestrator.py", (d.route_source,)),
            ("route_single_claim_candidate.py", (d.bridge_source, f.bridge)),
            ("dedicated_route_fence.py", (d.fence_source, f.fence)),
        ):
            source = (ROOT / file).read_text(encoding="utf-8-sig")
            for transform in transforms:
                source = transform(source)
            ast.parse(source)
            (target / file).write_text(source, encoding="utf-8")
        for source in (dock / "dock_origin_admission.py",
                       final / "final_observation.py",
                       Path(__file__).with_name("test_composed_crash.py")):
            shutil.copyfile(source, target / source.name)
        experiment_test = target / "test_composed_crash.py"
        if recovery:
            recovery_dir = ROOT / "experiments" / "recovery_diagnostic"
            env["EDAP_CRASH_WORKER"] = str(experiment_test)
            experiment_test = recovery_dir / "test_recovery_diagnostic.py"
        return subprocess.run([sys.executable, "-B", str(experiment_test), "-v"],
                              cwd=target, env=env, timeout=360).returncode

if __name__ == "__main__":
    sys.dont_write_bytecode = True
    if sys.argv[1:] not in ([], ["--recovery"]): raise SystemExit("usage: run.py [--recovery]")
    raise SystemExit(main(recovery=bool(sys.argv[1:])))