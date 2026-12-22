"""Optional pip packages, installed only when the user turns on a feature that
needs them (phone pairing -> cryptography).

They go to ~/.godgpt/pydeps/<python tag>/<package>/ through 'pip install
--target': the system Python stays untouched, and an externally managed one
(PEP 668: uv, Debian, Homebrew) does not refuse. The folders are appended to
sys.path, so a copy the user installed always wins.
"""
from __future__ import annotations

import importlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PIP_TIMEOUT = 300   # seconds


def deps_dir():
    """Folder for this interpreter's packages (binary wheels are per version
    and platform); None without a home config dir."""
    from .config import user_file
    f = user_file()
    if f is None:
        return None
    tag = f"{sys.implementation.cache_tag or 'py'}-{sys.platform}-{platform.machine() or 'any'}"
    return f.with_name("pydeps") / tag.lower()


def activate() -> None:
    """Make the packages installed earlier importable."""
    d = deps_dir()
    try:
        subs = sorted(p for p in d.iterdir() if p.is_dir() and not p.name.startswith(".")) if d else []
    except OSError:
        subs = []
    for p in subs:
        if str(p) not in sys.path:
            sys.path.append(str(p))
    importlib.invalidate_caches()


def importable(module: str) -> bool:
    activate()
    try:
        importlib.import_module(module)
        return True
    except Exception:   # missing, or a broken binary: both mean 'not usable'
        return False


def install(package: str, module: str, run=subprocess.run) -> str:
    """Make `module` importable, installing `package` (a pip requirement) when
    it is not. '' = usable now, else the reason. Blocks: call it off the main
    thread. Installs into a temp folder and renames it, so two servers
    starting together never see half a package."""
    if importable(module):
        return ""
    d = deps_dir()
    if d is None:
        return "no home folder to install into"
    dest = d / re.split(r"[^A-Za-z0-9_.-]", package, maxsplit=1)[0]
    tmp = None
    try:
        d.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=str(d)))
        env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONPATH"}
        env["PIP_USER"] = "0"   # a 'user = true' pip config clashes with --target
        r = run([sys.executable, "-m", "pip", "install", "--target", str(tmp),
                 "--only-binary", ":all:", "--no-input", "--disable-pip-version-check",
                 "--no-cache-dir", "--quiet", package],
                cwd=str(d), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=PIP_TIMEOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0:
            lines = [x.strip() for x in (r.stderr or r.stdout or "").splitlines() if x.strip()]
            errs = [x for x in lines if x.lower().startswith("error")] or lines
            return (errs[-1] if errs else f"pip exited with {r.returncode}")[:300]
        if importable(module):   # another server finished first
            return ""
        if dest.exists():        # a broken earlier copy
            shutil.rmtree(dest)
        os.replace(tmp, dest)
    except subprocess.TimeoutExpired:
        return f"pip did not finish within {PIP_TIMEOUT} s"
    except OSError as e:
        if not importable(module):
            return f"{type(e).__name__}: {e}"
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
    return "" if importable(module) else f"{package} was installed but cannot be imported"
