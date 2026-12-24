#!/usr/bin/env python3
"""MinerU Desk — Warm Worker Subprocess.

Keeps MinerU ONNX/ML models hot in memory across consecutive jobs to eliminate
per-file cold-start overhead, while remaining isolated in a dedicated child
process that exits automatically when idle so the OS reclaims all model RAM.

Protocol:
- fd 1 (stdout): dedicated JSON-lines control channel exclusively owned by this
  process (duplicated and marked non-inheritable before redirecting fd 1 -> fd 2).
- fd 2 (stderr): live MinerU logs (stdout + stderr from MinerU and child procs).
- fd 0 (stdin):  JSON-lines commands from the parent server.

Keep top-level imports strictly stdlib-only because MinerU uses
multiprocessing.spawn internally, which re-imports __main__ in child processes.
"""

from __future__ import annotations

import gc
import json
import os
import sys
import time
import traceback
import zipfile
from pathlib import Path


def run_worker() -> int:
    # Reserve real stdout fd exclusively for JSON control messages; route all
    # library stdout/stderr (and spawned child stdout) into stderr so nothing
    # can ever corrupt the protocol stream.
    proto_fd = os.dup(1)
    try:
        os.set_inheritable(proto_fd, False)
    except OSError:
        pass
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except OSError:
        pass
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    proto_fp = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)

    def send(payload: dict) -> None:
        proto_fp.write(json.dumps(payload, ensure_ascii=False) + "\n")
        proto_fp.flush()

    try:
        from mineru.kit.common import save_parse_result
        from mineru.parser import parse as local_parse
    except Exception as exc:
        sys.stderr.write(f"Warm worker unavailable: {type(exc).__name__}: {exc}\n")
        sys.stderr.flush()
        send({"type": "unavailable", "error": f"{type(exc).__name__}: {exc}"})
        return 2

    try:
        from docvortex.document.contracts import HtmlSourceContext
    except Exception:
        HtmlSourceContext = None

    send({"type": "ready", "pid": os.getpid()})

    while True:
        raw_line = sys.stdin.readline()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            send({"type": "error", "error": f"invalid_json: {exc}"})
            continue

        cmd = req.get("cmd")
        if cmd == "ping":
            send({"type": "pong", "pid": os.getpid()})
            continue
        if cmd == "shutdown":
            send({"type": "bye", "pid": os.getpid()})
            break
        if cmd != "parse":
            send({"type": "error", "error": f"unknown_cmd: {cmd}"})
            continue

        job_id = req.get("job_id")
        source_path = Path(str(req.get("source_path") or ""))
        output_zip = Path(str(req.get("output_zip") or ""))
        tier = str(req.get("tier") or "basic")
        ocr_mode = str(req.get("ocr_mode") or "auto")
        disable_image_analysis = bool(req.get("disable_image_analysis", False))

        ext = source_path.suffix.lower()
        is_pdf = ext == ".pdf"
        is_tiered = ext in {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".jp2"}
        eff_tier = tier if is_tiered else "flash"
        eff_ocr = ocr_mode if is_tiered else "auto"
        eff_page_range = "all" if is_pdf else ""

        t0 = time.monotonic()
        sys.stderr.write(
            f"[warm-worker pid={os.getpid()}] parse {source_path} "
            f"--tier {eff_tier} --ocr-mode {eff_ocr}"
            f"{' --disable-image-analysis' if disable_image_analysis else ''}\n"
        )
        sys.stderr.flush()

        result = None
        try:
            parse_kwargs: dict = {
                "tier": eff_tier,
                "ocr_mode": eff_ocr,
                "image_analysis": not disable_image_analysis,
                "page_range": eff_page_range,
            }
            # Isolate HTML parsing so relative local paths cannot read sibling uploads
            if ext in {".html", ".htm", ".shtml"} and HtmlSourceContext is not None:
                parse_kwargs["source_context"] = HtmlSourceContext(source_uri=None, local_resource_root=None)
            result = local_parse(source_path, **parse_kwargs)
            save_parse_result(result, output_zip, "zip")
            derived_pdf = getattr(result, "derived_pdf_bytes", None)
            if derived_pdf and output_zip.is_file():
                with zipfile.ZipFile(output_zip, "a", zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("_derived.pdf", derived_pdf)
            elapsed = round(time.monotonic() - t0, 3)
            sys.stderr.write(f"[warm-worker pid={os.getpid()}] done job #{job_id} in {elapsed}s\n")
            sys.stderr.flush()
            send({"type": "result", "job_id": job_id, "ok": True, "error": "", "elapsed": elapsed})
        except Exception as exc:
            elapsed = round(time.monotonic() - t0, 3)
            err_text = (str(exc).strip() or f"{type(exc).__name__}")[:2000]
            sys.stderr.write(f"Error: {err_text}\n")
            sys.stderr.write(traceback.format_exc())
            sys.stderr.flush()
            send({"type": "result", "job_id": job_id, "ok": False, "error": err_text, "elapsed": elapsed})
        finally:
            result = None
            gc.collect()

    try:
        proto_fp.close()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(run_worker())
