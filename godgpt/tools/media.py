"""Media tools for the agent: open an image for a vision model, generate one.

read_image appends an image attachment to ctx.pending_attachments (the agent
moves them into the next message); generate_image calls the configured
OpenAI-compatible image endpoint (cfg.image_gen) and saves into the project.
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request

from ..media import image_part, kind_of
from . import Tool
from .files import resolve

_DEFAULT_EDGE = 1568
_MAX_IMG = 64 * 1024 * 1024     # never buffer more than 64 MB from an endpoint


def _read_image(args, ctx):
    path = str(args.get("path", "")).strip()
    if not path:
        return "ERROR: missing 'path'"
    try:
        p = resolve(ctx, path)
    except ValueError as e:
        return f"ERROR: {e}"
    if not p.is_file():
        return f"ERROR: file not found: {path}"
    kind = kind_of(p)
    if kind != "image":
        return f"ERROR: {path} is {kind or 'not media'}, read_image takes png/jpg/gif/webp/bmp"
    if not getattr(ctx, "vision", False):
        return (f"NOTE: {path} is an image but this endpoint has vision=false, so the model cannot see it. "
                f"Enable it: set \"vision\": true in godgpt.json for this model "
                f"(endpoint block, or the role override it uses), then call read_image again.")
    try:
        max_edge = min(max(64, int(args.get("max_edge") or _DEFAULT_EDGE)), 4096)
    except (TypeError, ValueError):
        max_edge = _DEFAULT_EDGE
    try:
        part = image_part(p, max_edge)
    except Exception as e:
        return f"ERROR: cannot read image {path}: {e}"
    atts = getattr(ctx, "pending_attachments", None)
    if atts is None:
        atts = ctx.pending_attachments = []
    atts.append({"type": "image", "data_url": part["data_url"],
                 "note": f"Image opened by read_image: {path}"})
    # show the user what the model is about to see: the bytes ride the SSE
    # 'media' event (chat.js/phone thumbnail it under the tool row). Best
    # effort — a UI that cannot take it must never fail the tool.
    try:
        ui = getattr(ctx, "ui", None)
        emit = getattr(ui, "media", None)
        if callable(emit):
            emit(path, part["data_url"])
    except Exception:
        pass
    return (f"[attached image {path} ({part['bytes'] // 1024} KB) — "
            f"a vision model can see it in the next messages]")


def _gen_comfy(ig: dict, prompt: str, size: str, seed: int, timeout: float,
               interrupt=None):
    """Generate via a ComfyUI server: POST the workflow (API format) to /prompt,
    poll /history/<id>, download the image from /view. Returns (bytes, err)."""
    import random
    import time as _t
    from pathlib import Path as _P
    base = str(ig.get("base_url") or "").rstrip("/")
    wf_path = str(ig.get("workflow") or "").strip()
    if not base or not wf_path:
        return None, 'ERROR: comfyui needs image_gen.base_url and image_gen.workflow (path to a workflow JSON in API format)'
    try:
        wf = json.loads(_P(wf_path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return None, f"ERROR: cannot read workflow {wf_path}: {e}"
    if not isinstance(wf, dict):
        return None, "ERROR: workflow JSON is not a ComfyUI API-format graph"
    # inject prompt / size / seed into the standard node classes
    w, _, h = size.partition("x")
    try:
        w, h = int(w), int(h or w)
    except ValueError:
        w = h = 1024
    hit_prompt = False
    for node in wf.values():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        inp = node.get("inputs")
        if not isinstance(inp, dict):
            continue
        if ct == "CLIPTextEncode" and (not hit_prompt or str(node.get("_meta", {}).get("title", "")).lower().find("prompt") >= 0):
            if isinstance(inp.get("text"), str) or not hit_prompt:
                inp["text"] = prompt
                hit_prompt = True
        elif ct == "EmptyLatentImage":
            inp["width"], inp["height"] = w, h
        elif ct == "KSampler":
            inp["seed"] = int(seed or random.randint(1, 2**31))
    if not hit_prompt:
        return None, "ERROR: workflow has no CLIPTextEncode node to carry the prompt"
    def _get(p, timeout_s=10):
        with urllib.request.urlopen(base + p, timeout=timeout_s) as r:
            data = r.read(_MAX_IMG + 1)
        if len(data) > _MAX_IMG:
            raise ValueError(f"image larger than {_MAX_IMG // (1024 * 1024)} MB")
        return data
    try:
        req = urllib.request.Request(base + "/prompt",
                                     data=json.dumps({"prompt": wf, "client_id": "godgpt"}).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            pid = json.loads(r.read().decode("utf-8", "replace")).get("prompt_id")
        if not pid:
            return None, "ERROR: ComfyUI rejected the workflow (no prompt_id)"
        deadline = _t.time() + timeout
        while _t.time() < deadline:
            if interrupt is not None and interrupt.is_set():
                # the user pressed Stop: bail out of the poll loop instead of
                # hammering /history for up to request_timeout seconds
                return None, "[stopped by user] (ComfyUI generation abandoned)"
            try:
                hist = json.loads(_get(f"/history/{pid}").decode("utf-8", "replace"))
            except Exception:
                _t.sleep(2)
                continue
            entry = hist.get(pid) or {}
            for out in (entry.get("outputs") or {}).values():
                imgs = out.get("images") or []
                if imgs:
                    img = imgs[0]
                    q = (f"/view?filename={img.get('filename')}"
                         f"&subfolder={img.get('subfolder', '')}&type={img.get('type', 'output')}")
                    return _get(q, timeout), ""
            if entry.get("status", {}).get("status_str") == "error":
                return None, "ERROR: ComfyUI workflow failed (check the server console)"
            _t.sleep(2)
        return None, f"ERROR: ComfyUI did not finish within {timeout:.0f}s"
    except Exception as e:
        return None, f"ERROR: ComfyUI {base} failed ({type(e).__name__}: {e})"


def _gen_image(args, ctx):
    prompt = str(args.get("prompt", "")).strip()
    if not prompt:
        return "ERROR: missing 'prompt'"
    ig = getattr(ctx.cfg, "image_gen", None) or {}
    base = str(ig.get("base_url") or "").strip().rstrip("/")
    if not base:
        return ("ERROR: generate_image needs image_gen.base_url in godgpt.json "
                "(OpenAI-compatible /v1/images/generations endpoint, e.g. a vLLM or SD.Next server; "
                "or provider \"comfyui\" with a workflow JSON)")
    size = str(args.get("size") or "1024x1024")
    try:
        seed = int(args.get("seed") or 0)     # not in the schema: the model can
    except (TypeError, ValueError):           # pass anything here
        seed = 0
    if str(ig.get("provider") or "").lower() == "comfyui":
        data, err = _gen_comfy(ig, prompt, size, seed,
                               getattr(ctx.cfg, "request_timeout", 300.0),
                               interrupt=getattr(ctx, "interrupt", None))
        if err:
            return err
        path = str(args.get("path") or "generated.png").strip()
        try:
            p = resolve(ctx, path)
        except ValueError as e:
            return f"ERROR: {e}"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        except OSError as e:
            return f"ERROR: cannot save {path}: {e}"
        return f"saved {path} ({len(data) // 1024} KB) — ComfyUI workflow {ig.get('workflow')}"
    if base.endswith("/images/generations"):
        url = base
    elif base.endswith("/v1"):
        url = base + "/images/generations"
    else:
        url = base + "/v1/images/generations"
    model = str(ig.get("model") or "").strip()
    payload = {"prompt": prompt, "size": size, "n": 1, "response_format": "b64_json"}
    if model:
        payload = {"model": model, **payload}
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if str(ig.get("api_key") or "").strip():
        headers["Authorization"] = f"Bearer {str(ig['api_key']).strip()}"
    timeout = getattr(ctx.cfg, "request_timeout", 300.0)
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            obj = json.loads(resp.read(_MAX_IMG * 2).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            body = e.read(2000).decode("utf-8", "replace")
        except Exception:
            body = ""
        return f"ERROR: HTTP {e.code} from image endpoint: {body[:200]}"
    except Exception as e:
        return f"ERROR: image endpoint {url} failed ({type(e).__name__}: {e})"

    item = None
    try:
        item = (obj.get("data") or [])[0]
    except (AttributeError, IndexError, KeyError):
        pass
    data = b""
    if isinstance(item, dict):
        if item.get("b64_json"):
            try:
                data = base64.b64decode(item["b64_json"])
            except Exception:
                data = b""
        elif item.get("url"):
            # the URL comes from the endpoint, not the user: http(s) only
            # (file:// would read local disk into the project), size-capped
            u = str(item["url"])
            if not u.lower().startswith(("http://", "https://")):
                return "ERROR: image endpoint returned a non-http url"
            try:
                with urllib.request.urlopen(u, timeout=timeout) as r:
                    data = r.read(_MAX_IMG + 1)
                if len(data) > _MAX_IMG:
                    return f"ERROR: generated image larger than {_MAX_IMG // (1024 * 1024)} MB"
            except Exception as e:
                return f"ERROR: could not download the generated image: {e}"
    if not data:
        return f"ERROR: unexpected response from image endpoint: {json.dumps(obj)[:200]}"

    path = str(args.get("path") or "generated.png").strip()
    try:
        p = resolve(ctx, path)
    except ValueError as e:
        return f"ERROR: {e}"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    except OSError as e:
        return f"ERROR: cannot save {path}: {e}"
    return f"saved {path} ({len(data) // 1024} KB) — model {model or '(server default)'}, size {size}"


TOOLS = [
    Tool("read_image", "Open an image file (png/jpg/gif/webp/bmp) so a vision model can see it in the "
                       "next messages. For text files use read_file.",
         {"type": "object", "properties": {
             "path": {"type": "string", "description": "image path relative to the project root"},
             "max_edge": {"type": "integer", "description": "downscale longest edge to this (default 1568)"}},
          "required": ["path"]}, _read_image, "read"),
    Tool("generate_image", "Generate an image from a text prompt with the configured image endpoint "
                           "(image_gen in godgpt.json) and save it inside the project.",
         {"type": "object", "properties": {
             "prompt": {"type": "string", "description": "what to draw"},
             "path": {"type": "string", "description": "where to save, default generated.png"},
             "size": {"type": "string", "description": "e.g. '1024x1024' (default)"}},
          "required": ["prompt"]}, _gen_image, "media"),
]
