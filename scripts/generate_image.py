"""Generate a PNG with the MediaCenter H3 Image or Qwen Image workflow."""

import argparse
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import secrets
import sys
from tempfile import NamedTemporaryFile
import time
import uuid

import requests


WORKFLOWS = Path(__file__).resolve().parents[1] / "workflows"
MODELS = {"h3-image": "minimax-h3-image.json", "qwen": "qwen-image-2.1.json"}
BASES = {"0.5K": 512, "1K": 1024, "2K": 2048, "4K": 4096}
RATIOS = ("1:1", "2:3", "3:2", "3:4", "4:3", "9:16", "16:9", "21:9")
SIZE_FAILURE = re.compile(
    r"out.?of.?memory|allocation on device|unsupported (resolution|image size)|"
    r"(?:resolution|image size|dimensions).*(?:too large|not supported|exceeds)", re.I
)


class ExecutionError(RuntimeError):
    """A confirmed execution_error from the submitted remote job."""


def log(message):
    print(message, file=sys.stderr, flush=True)


def image_size(base, ratio):
    a, b = map(int, ratio.split(":"))
    return {
        "width": 32 * math.floor(base / 32 * math.sqrt(a / b) + 0.5),
        "height": 32 * math.floor(base / 32 * math.sqrt(b / a) + 0.5),
    }


def build_graph(args, references, native):
    graph = json.loads((WORKFLOWS / MODELS[args.model]).read_text(encoding="utf-8"))
    size = image_size(native, args.ratio)
    if args.model == "h3-image":
        encoder = graph["conditioning"]["inputs"]
        encoder.update(size)
        sampler, output = "sampler", "output"
    else:
        encoder = graph["452"]["inputs"]
        encoder["resolution"] = native
        if references:
            encoder["vae"] = ["454", 0]
        graph["456"]["inputs"].update(size)
        graph["turbo_sampling"]["inputs"].update(size)
        sampler, output = "458", "485"
    encoder["prompt"] = args.prompt
    graph[sampler]["inputs"]["seed"] = args.seed
    for i, name in enumerate(references, 1):
        key = f"image_{i}"
        graph[key] = {"class_type": "LoadImage", "inputs": {"image": name}}
        encoder[f"images.{key}"] = [key, 0]
    if native < BASES[args.resolution]:
        target = image_size(BASES[args.resolution], args.ratio)
        preview = graph[output]["inputs"]
        graph["rtxUpscale"] = {
            "class_type": "RTXVideoSuperResolution",
            "inputs": {
                "images": preview["images"], "resize_type": "target dimensions",
                "resize_type.width": target["width"], "resize_type.height": target["height"],
                "quality": "ULTRA", "strength": 1, "image_encoding": "10-bit RGB (RGB10A2)",
            },
        }
        preview["images"] = ["rtxUpscale", 0]
    return graph, output


def upload(session, url, path):
    with path.open("rb") as stream:
        name = f"{uuid.uuid4().hex}-{path.name}"
        files = {"image": (name, stream, mimetypes.guess_type(path.name)[0] or "application/octet-stream")}
        response = session.post(url + "/upload/image", files=files, data={"type": "temp"}, timeout=120)
    response.raise_for_status()
    item = response.json()
    if item.get("type") != "temp" or not item.get("name"):
        raise RuntimeError("ComfyUI did not confirm a temporary image upload.")
    return "/".join(filter(None, (item.get("subfolder"), item["name"]))) + " [temp]"


def submit(session, url, graph):
    client_id = str(uuid.uuid4())
    log(f"Submitting client_id={client_id}")
    try:
        response = session.post(url + "/prompt", json={"prompt": graph, "client_id": client_id},
                                timeout=60, allow_redirects=False)
        if response.status_code == 400:
            raise RuntimeError(f"ComfyUI rejected the workflow: {response.text[:3000]}")
        response.raise_for_status()
        pid = response.json()["prompt_id"]
        if not isinstance(pid, str) or not pid:
            raise ValueError("Missing prompt ID")
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"Submission unconfirmed for client_id={client_id}. "
                           f"Check the queue and history before resubmitting. {exc}") from exc
    log(f"Waiting for prompt_id={pid}")
    return pid


def wait_for_image(session, url, pid, output, timeout=1800, interval=10):
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            response = session.get(f"{url}/history/{pid}", timeout=min(30, remaining))
            response.raise_for_status()
            entry = response.json().get(pid)
        except requests.HTTPError as exc:
            if exc.response.status_code < 500 and exc.response.status_code not in (408, 429):
                raise
            log(f"History temporarily unavailable for {pid}")
            entry = None
        except (requests.Timeout, requests.ConnectionError):
            log(f"Retrying history for {pid}")
            entry = None
        if entry:
            status = entry.get("status", {})
            messages = status.get("messages", [])
            if any(event == "execution_interrupted" for event, _ in messages):
                raise RuntimeError(f"Execution interrupted for {pid}")
            if status.get("status_str") == "error":
                for event, details in messages:
                    if event == "execution_error":
                        raise ExecutionError(f"{details.get('exception_type', '')} {details.get('exception_message', '')}")
                raise RuntimeError(f"Execution failed for {pid}")
            images = entry.get("outputs", {}).get(output, {}).get("images", [])
            if images:
                return images[0]
            if status.get("completed"):
                raise RuntimeError(f"Completed {pid} has no image at node {output}")
        time.sleep(max(0, min(interval, deadline - time.monotonic())))
    raise RuntimeError(f"Wait timed out. Check /history/{pid} to retrieve this job.")


def save_image(session, url, image, filename):
    query = {key: image[key] for key in ("filename", "type", "subfolder") if key in image}
    response = session.get(url + "/view", params=query, timeout=120)
    response.raise_for_status()
    data = response.content
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or not data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        raise RuntimeError("ComfyUI returned an incomplete or invalid PNG.")
    temp_path = None
    try:
        with NamedTemporaryFile(dir=filename.parent, delete=False) as tmp:
            temp_path = Path(tmp.name)
            tmp.write(data)
        temp_path.replace(filename)
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)


def generate(args, session, url):
    args.filename.parent.mkdir(parents=True, exist_ok=True)
    references = [upload(session, url, path) for path in args.reference_image]
    base = BASES[args.resolution]
    native = base
    while True:
        graph, output = build_graph(args, references, native)
        pid = submit(session, url, graph)
        try:
            image = wait_for_image(session, url, pid, output)
            break
        except ExecutionError as exc:
            if native <= 1024 or not SIZE_FAILURE.search(str(exc)):
                raise
            log(f"{pid} failed: {exc}. Retrying with 1K sampling and RTX upscale.")
            native = 1024
    save_image(session, url, image, args.filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODELS, default="h3-image")
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--filename", type=Path, required=True)
    parser.add_argument("--reference_image", type=Path, nargs="+", action="extend", default=[])
    parser.add_argument("--ratio", choices=RATIOS, default="16:9")
    parser.add_argument("--resolution", choices=BASES, default="2K")
    parser.add_argument("--seed", type=int)
    args = parser.parse_args()
    url = os.environ.get("COMFYUI_API_URL", "").strip().rstrip("/")
    if not url:
        parser.error("Set COMFYUI_API_URL to your ComfyUI API base URL.")
    if not args.prompt.strip():
        parser.error("--prompt requires nonempty text.")
    if len(args.reference_image) > 16 or any(not p.is_file() for p in args.reference_image):
        parser.error("Supply up to 16 existing reference image files.")
    if args.seed is None:
        args.seed = secrets.randbelow(10**15)
    if not 0 <= args.seed < 2**64:
        parser.error("--seed must be an unsigned 64-bit integer.")
    args.filename = args.filename.resolve()
    if args.filename.suffix.lower() != ".png" or args.filename.is_dir():
        parser.error("--filename must be a PNG file path.")
    log(f"model={args.model} seed={args.seed}")
    try:
        with requests.Session() as session:
            generate(args, session, url)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    print(args.filename)


if __name__ == "__main__":
    main()
