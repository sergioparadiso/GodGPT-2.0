"""Score SWE-bench predictions on Windows: swebench 5.0.2 writes eval.sh with
write_text(), which on Windows emits CRLF; the container then runs
`/bin/bash /eval.sh` and every line dies on the trailing \\r
(`cd $'/testbed\\r': No such file or directory`) — every instance scores as
unresolved/missing_module no matter what the patch did.

Fix without touching site-packages: patch copy_to_container where it lives
(swebench.harness.utils — run_evaluation imports it from there at module
top), LF-normalizing any *.sh on its way into the container, then re-run the
harness module as __main__ so its own argparse drives everything.

Usage (same flags as swebench.harness.run_evaluation):
  python -m godgpt.swe_score --predictions_path preds.jsonl --max_workers 4 \
      --dataset SWE-bench/SWE-bench_Lite -id my-run
"""
import runpy
import sys
from pathlib import Path


def _patch() -> None:
    # copy_to_container lives in docker_utils; run_evaluation from-imports it
    # at module top, so patch docker_utils BEFORE run_evaluation is imported.
    import swebench.harness.docker_utils as u

    orig = u.copy_to_container

    def copy_to_container(container, local_path, container_path, *a, **kw):
        p = Path(str(local_path))
        try:
            if p.suffix == ".sh" and p.exists():
                b = p.read_bytes()
                if b"\r\n" in b:
                    p.write_bytes(b.replace(b"\r\n", b"\n"))
        except OSError:
            pass
        return orig(container, p, container_path, *a, **kw)

    u.copy_to_container = copy_to_container


if __name__ == "__main__":
    _patch()
    runpy.run_module("swebench.harness.run_evaluation", run_name="__main__")
