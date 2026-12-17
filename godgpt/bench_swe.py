"""SWE-bench Verified adapter: `python -m godgpt --bench-swe`.

External validity for the paper's no-LLM-judge rule: SWE-bench scores by
running each repo's REAL tests (FAIL_TO_PASS / PASS_TO_PASS) inside the
official per-instance Docker image — the community's own harness, not ours.
We only produce predictions; `swebench.harness.run_evaluation` does the
scoring, so the number is directly comparable to every published SWE-bench
row.

Pipeline:
  1. load_instances()   — fetch instances from the public HF datasets-server
                          rows API (plain JSON over urllib, stdlib only).
  2. generate_patch()   — docker run the official image
                          (swebench/sweb.eval.x86_64.<id>, /testbed already
                          at base_commit), mount this repo read-only at
                          /opt/godgpt and run ONE headless agent call inside
                          the container. GodGPT2 is stdlib-only, so it needs
                          no install step in the image — that is the whole
                          trick. The model endpoint is the host's
                          OpenAI-compatible server via host.docker.internal.
  3. write_predictions()— SWE-bench predictions JSONL.
  4. score_cmd()        — the community scorer command (printed; run it when
                          `swebench` is installed).

--swe-dry loads the dataset and prints the exact docker command lines without
running anything: the offline-of-Docker gate.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__

# Public JSON rows API for the community dataset (no datasets/pandas needed).
# {dataset} is URL-quoted per call: Verified is the default, SWE-bench_Lite
# (300 instances) is the wider sweep — both live under the SWE-bench org,
# whose copies carry the `image` column the harness needs.
_ROWS_URL = ("https://datasets-server.huggingface.co/rows?dataset="
             "{dataset}&config=default&split=test"
             "&offset={offset}&length={length}")
DEFAULT_DATASET = "princeton-nlp/SWE-bench_Verified"   # loader rows (unchanged default)
SCORE_DATASETS = {"SWE-bench_Verified": "SWE-bench/SWE-bench_Verified",
                  "SWE-bench_Lite": "SWE-bench/SWE-bench_Lite"}
_FIELDS = ("instance_id", "repo", "base_commit", "problem_statement",
           "test_patch", "FAIL_TO_PASS", "PASS_TO_PASS", "version")
# swebench sanitizes "__" -> "_1776_" in image repo names (harness/utils.py).
_IMAGE_PREFIX = "swebench/sweb.eval.x86_64."
_DIFF_MARK = "@@GODGPT_DIFF@@"

# OpenHands-style testbed briefing: the single biggest empty-patch cause in
# the first Lite run was agents burning their step budget discovering that
# the repo env is a conda env, and wandering into /opt/godgpt or writing
# memories in a throwaway container. Say the quiet part out loud, once.
_TESTBED_PREAMBLE = (
    "[SWE-bench testbed] You are in a Docker container; the repo is at "
    "/testbed, already checked out at the base commit. The repo's Python is "
    "/opt/miniconda3/envs/testbed/bin/python (use its -m pytest too) — the "
    "system python is NOT the repo environment. This container is disposable: "
    "do NOT use the remember/skill_save/todo tools and do not read /opt/godgpt. "
    "Work the issue below: reproduce it, make the minimal fix, verify with the "
    "repo's tests when practical, then stop with a one-line summary. "
    "This container has NO internet access: do not try to fetch upstream "
    "commits, patches or documentation — solve the issue from the code alone.\n\n")





def _dataset_pair(name: str) -> tuple[str, str]:
    """(rows-API dataset, scorer dataset) for a shorthand or a full HF name.
    Verified keeps the historical princeton-nlp rows source (the loader does
    not need the `image` column — image_name() derives it from instance_id);
    Lite only exists under the SWE-bench org."""
    n = (name or "").strip()
    if n in ("", "verified", "Verified", "SWE-bench_Verified"):
        return DEFAULT_DATASET, SCORE_DATASETS["SWE-bench_Verified"]
    if n in ("lite", "Lite", "SWE-bench_Lite"):
        return "SWE-bench/SWE-bench_Lite", SCORE_DATASETS["SWE-bench_Lite"]
    return n, n   # full HF name: same dataset for rows and scoring


def load_instances(limit: int = 3, timeout: int = 120,
                   dataset: str = DEFAULT_DATASET) -> list[dict]:
    """Fetch the first `limit` instances of `dataset` as plain dicts."""
    out: list[dict] = []
    offset = 0
    while len(out) < limit:
        n = min(100, limit - len(out))
        url = _ROWS_URL.format(dataset=urllib.parse.quote(dataset, safe=""),
                               offset=offset, length=n)
        with urllib.request.urlopen(url, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        rows = [x.get("row", x) for x in d.get("rows", [])]
        if not rows:
            break
        for row in rows:
            out.append({k: row.get(k, "") for k in _FIELDS})
        offset += len(rows)
        if offset >= int(d.get("num_rows_total", 0) or 0):
            break
    return out[:limit]


def image_name(instance_id: str) -> str:
    return _IMAGE_PREFIX + instance_id.replace("__", "_1776_")


# Air-gapped prediction network (see run()): an --internal bridge plus one
# socat sidecar that forwards ONLY the model API. Without this the agent
# runs with full internet + web tools + yolo safety and the first Lite run
# proved it cheats: the batch log caught it planning to "locate and apply
# the upstream fix commit" from GitHub, and a 20-instance subset scored a
# impossible 20/20. Community scaffolds (OpenHands, SWE-agent) all deny the
# agent internet except the model endpoint; do the same.
OFF_NETWORK = "sweb-off"
OFF_PROXY_URL = "http://172.31.250.2:8080/v1"


def egress_target(base_url: str = "", port: int = 8080) -> str:
    """host:port the socat sidecar forwards to: the model API as seen
    from the bridge network. GODGPT_SWE_EGRESS env wins, then the
    --base-url the run was given, else the host machine on the bench
    port. Nothing about any particular machine is hardcoded."""
    env = os.environ.get("GODGPT_SWE_EGRESS", "").strip()
    if env:
        return env
    src = base_url or f"http://host.docker.internal:{port}"
    p = urllib.parse.urlparse(src if "//" in src else f"//{src}")
    host = p.hostname or "host.docker.internal"
    if p.port:
        return f"{host}:{p.port}"
    return f"{host}:{443 if p.scheme == 'https' else 80}"


def ensure_off_network(egress: str = "") -> bool:
    """Create the internal network + model-proxy sidecar if missing; True
    when both are up (caller then air-gaps the prediction containers)."""
    import subprocess as sp

    egress = egress or egress_target()

    def sh(*args):
        return sp.run(["docker", *args], capture_output=True, text=True)

    nets = sh("network", "ls", "--format", "{{.Name}}").stdout.split()
    if OFF_NETWORK not in nets:
        if sh("network", "create", "-d", "bridge", "--internal",
              "--subnet", "172.31.250.0/24", OFF_NETWORK).returncode:
            return False
    running = sh("ps", "--filter", "name=sweb-proxy",
                 "--format", "{{.Names}}").stdout.split()
    if "sweb-proxy" not in running:
        exited = sh("ps", "-a", "--filter", "name=sweb-proxy",
                    "--format", "{{.Names}}").stdout.split()
        if "sweb-proxy" in exited:
            sh("rm", "-f", "sweb-proxy")
        if sh("run", "-d", "--name", "sweb-proxy", "--network", OFF_NETWORK,
              "--ip", "172.31.250.2", "--restart", "unless-stopped",
              "alpine/socat", "-s", "TCP-LISTEN:8080,fork,reuseaddr",
              f"TCP:{egress}").returncode:
            return False
        sh("network", "connect", "bridge", "sweb-proxy")  # sidecar egress
        # readiness: the egress leg lands a beat after the container starts;
        # without this wait the FIRST instance of a fresh run can hit
        # "Network unreachable" once (the agent's retry absorbs it, but the
        # proxy log fills with scary E lines). Poll the proxy until it answers.
        import urllib.request
        for _ in range(30):
            try:
                with urllib.request.urlopen(OFF_PROXY_URL + "/models",
                                            timeout=3) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(1)
    return True


def docker_cmd(instance: dict, model: str, port: int = 8080,
               godgpt_root: str = ".", max_steps: int = 60,
               base_url: str = "", airgap: bool = False) -> list[str]:
    """The exact `docker run` argv: agent inside the image, then git diff."""
    url = base_url or f"http://host.docker.internal:{port}/v1"
    if airgap:
        # the internal network reaches nothing but the sidecar; the model
        # endpoint the agent sees must BE the sidecar
        url = OFF_PROXY_URL
    # one-line JSON (no single quotes) so the sh single-quote wrap is safe.
    # num_ctx matters: the default 8192 throttles the compaction budget on a
    # 131k+ window server (window_of only learns the real limit after a
    # server refusal the small budget never triggers).
    swe_cfg = ('{"safety":"yolo","self_improve":false,"auto_rag":false,'
               '"claude_enabled":false,"resume_session":false,'
               '"num_ctx":65536}')
    agent = ("python -m godgpt --print"
             " --provider openai"
             f" --base-url {url}"
             f" --model {model} --root /testbed --safety yolo"
             " --config /tmp/swe_godgpt.json"
             f" --max-steps {max_steps} < /tmp/swe_prompt.txt")
    inner = (f"echo '{swe_cfg}' > /tmp/swe_godgpt.json; "
             f"cat > /tmp/swe_prompt.txt; {agent}; "
             # core.autocrlf off + no mode bits: the images' checkouts can carry
             # 100755 while the dataset expects 100644 — a bare mode-change hunk
             # made `git apply` reject an otherwise-correct patch in scoring
             f"echo; echo {_DIFF_MARK}; git -C /testbed -c core.fileMode=false diff")
    net = ["--network", OFF_NETWORK] if airgap else []
    return ["docker", "run", "-i", "--rm", *net,
            "-v", f"{Path(godgpt_root).resolve()}:/opt/godgpt:ro",
            "-e", "PYTHONPATH=/opt/godgpt",
            image_name(instance["instance_id"]),
            "sh", "-c", inner]


def generate_patch(instance: dict, model: str, port: int = 8080,
                   godgpt_root: str = ".", max_steps: int = 60,
                   timeout: int = 1800, base_url: str = "",
                   airgap: bool = False) -> dict:
    """Run one instance for real; return {instance_id, model_patch, seconds, error}."""
    cmd = docker_cmd(instance, model, port, godgpt_root, max_steps, base_url,
                     airgap=airgap)
    # name the container: subprocess.run(timeout=) kills the docker CLI but
    # the DAEMON keeps the container running - three 1800 s timeouts in the
    # 2026-12-10 rerun orphaned three full-CPU containers that outlived the
    # batch. With a name we can force-remove on timeout.
    cname = f"swe-{instance['instance_id'][:60]}"
    cmd[3:3] = ["--name", cname]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, input=_TESTBED_PREAMBLE + instance.get("problem_statement", ""),
                           capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace")
        out = p.stdout or ""
        patch = out.split(_DIFF_MARK, 1)[1].lstrip("\n") if _DIFF_MARK in out else ""
        # empty patch: the agent's own transcript tail (stdout, before the diff
        # marker) is the diagnosis — docker's stderr is mostly pull progress
        err = "" if patch.strip() else ("agent said: " + out.split(_DIFF_MARK)[0][-400:])
        return {"instance_id": instance["instance_id"], "model_patch": patch,
                "seconds": round(time.time() - t0, 1), "error": err}
    except (OSError, subprocess.TimeoutExpired) as e:
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
        return {"instance_id": instance["instance_id"], "model_patch": "",
                "seconds": round(time.time() - t0, 1),
                "error": f"{type(e).__name__}: {e}"}


def write_predictions(path: Path, rows: list[dict], model: str = "") -> Path:
    """SWE-bench predictions JSONL. The community scorer REQUIRES
    model_name_or_path on every row (KeyError otherwise) — carry it."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps({
                "schema_version": "SWE-bench_Verified_v1.0",
                "instance_id": r["instance_id"],
                "model_patch": r.get("model_patch", ""),
                "model_name_or_path": (r.get("model_name_or_path") or model
                                       or "Qwen/Qwen3.8-Flash-Next"),
            }, ensure_ascii=False) + "\n")
    return path


def score_cmd(predictions_path: Path, max_workers: int = 2,
              dataset: str = DEFAULT_DATASET) -> str:
    """The community scorer. Printed, never silently run by us.
    NOTE: swebench>=5 moved the canonical dataset (with the `image` column
    the harness needs) to the SWE-bench org; princeton-nlp's copy lacks it."""
    _, score_ds = _dataset_pair(dataset)
    # swebench>=5: the run id is required (-id) and the dataset flag is -d.
    # godgpt.swe_score, not the module directly: on Windows swebench
    # writes eval.sh CRLF and every in-container test run dies on \r
    return ("python -m godgpt.swe_score"
            f" --predictions_path {predictions_path}"
            f" --max_workers {max_workers}"
            f" --dataset {score_ds} -id godgpt-latest")


def _swebench_installed() -> bool:
    import importlib.util
    return importlib.util.find_spec("swebench") is not None


def run(cfg, ui, limit: int = 3, dry: bool = False, model: str = "",
        port: int = 8080, out=None, base_url: str = "", workers: int = 1,
        dataset: str = "") -> int:
    """Entry for --bench-swe. dry=True: dataset + command lines only, no Docker."""
    model = model or getattr(getattr(cfg, "endpoint", None), "model", "") or "local"
    rows_ds, score_ds = _dataset_pair(dataset)
    bench_dir = Path(out).parent if out else Path(cfg.root) / ".godgpt" / "bench"
    bench_dir.mkdir(parents=True, exist_ok=True)
    print(f"swe-bench: loading up to {limit} {score_ds.split('/')[-1]} instances...")
    try:
        insts = load_instances(limit=limit, dataset=rows_ds)
    except Exception as e:
        ui.error(f"bench-swe: could not load the dataset ({type(e).__name__}: {e})")
        return 1
    if not insts:
        ui.error("bench-swe: dataset returned no rows")
        return 1
    print(f"swe-bench: {len(insts)} instances loaded "
          f"(source: HF datasets-server, {rows_ds})")
    for it in insts[:3]:
        head = " ".join(str(it.get("problem_statement", "")).split())[:90]
        print(f"  {it['instance_id']}  [{it['repo']}]  {head}...")

    if dry:
        cmds = [docker_cmd(it, model, port, godgpt_root=cfg.root,
                           base_url=base_url)
                for it in insts]
        p = bench_dir / "swe-dry.json"
        p.write_text(json.dumps({
            "version": __version__, "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "model": model, "port": port,
            "instances": [{"instance_id": it["instance_id"], "repo": it["repo"],
                           "image": image_name(it["instance_id"])}
                          for it in insts],
            "docker_cmds_preview": [c[-1] for c in cmds[:1]],
        }, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nswe-bench dry-run: would run, for each instance:")
        print("  " + " ".join(cmds[0][:9]) + " ...")
        print(f"swe-bench dry-run: wrote {p}")
        return 0

    airgap = ensure_off_network(egress_target(base_url, port))
    if airgap:
        print(f"swe-bench: agent containers air-gapped on --{OFF_NETWORK} "
              f"(model only via {OFF_PROXY_URL}); no internet for the agent")
    else:
        print("swe-bench: WARNING no air-gap network (docker unavailable?) — "
              "the agent could fetch upstream fixes; results are NOT publishable")
    rows = []
    ckpt = bench_dir / "swe-predictions-partial.jsonl"
    ckpt.write_text("", encoding="utf-8")   # fresh run, fresh checkpoint
    lock = threading.Lock()

    def _gen(it):
        print(f"swe-bench: generating patch for {it['instance_id']} "
              f"(image {image_name(it['instance_id'])})...", flush=True)
        r = generate_patch(it, model, port, godgpt_root=cfg.root,
                           base_url=base_url, airgap=airgap)
        print(f"  {it['instance_id']}: {r['seconds']:.0f}s, patch "
              f"{len(r['model_patch'])} chars"
              + (f", error: {r['error'][:120]}" if r["error"] else ""), flush=True)
        # checkpoint every instance: a 12 h run that dies at 250 must not
        # lose everything (write_predictions only runs at the very end)
        with lock:
            with open(ckpt, "a", encoding="utf-8") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return r
    if workers and workers > 1:
        # parallel benching: instances are independent containers; the box's
        # RAM/CPU is the real cap (each container peaks ~1-2 GB), so default
        # stays serial and the user opts in with --swe-workers
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=workers) as ex:
            rows = list(ex.map(_gen, insts))
    else:
        rows = [_gen(it) for it in insts]
    preds = write_predictions(bench_dir / "swe-predictions.jsonl", rows)
    summary = {"version": __version__, "model": model, "dataset": score_ds,
               "date": time.strftime("%Y-%m-%d %H:%M:%S"),
               "instances": [{"instance_id": r["instance_id"],
                              "resolved": None, "seconds": r["seconds"]}
                             for r in rows],
               "note": "resolved is filled by the community scorer "
                       "(run_evaluation); adapter shipped, first scored "
                       "subset pending"}
    sp = bench_dir / "swe-latest.json"
    sp.write_text(json.dumps(summary, indent=2, ensure_ascii=False),
                  encoding="utf-8")
    print(f"\nswe-bench: predictions -> {preds}")
    print(f"swe-bench: summary      -> {sp}")
    if _swebench_installed():
        print("\nscore with the community harness:\n  " + score_cmd(preds, dataset=dataset))
    else:
        print("\nswebench not installed — pip install swebench, then:\n  "
              + score_cmd(preds))
    return 0
