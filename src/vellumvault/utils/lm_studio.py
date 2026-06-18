"""LM Studio lifecycle management.

Ensures LM Studio is running and the configured model is loaded
before summarization. Uses the `lms` CLI tool.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import httpx

from ..utils.logger import get_logger

LMS_CLI = str(Path.home() / ".lmstudio" / "bin" / "lms")
LM_STUDIO_APP = "/Applications/LM Studio.app"

# How many seconds to wait for model to load
LOAD_TIMEOUT = 120
# Model TTL: auto-unload after this many seconds of idle
MODEL_TTL = 300


def is_server_ready(api_base: str) -> bool:
    """Check if LM Studio server is up and responding."""
    try:
        resp = httpx.get(f"{api_base}/models", timeout=3)
        return resp.status_code == 200
    except Exception:
        return False


def is_model_loaded(api_base: str, model: str) -> bool:
    """Check if the specific model is currently loaded."""
    try:
        resp = httpx.get(f"{api_base}/models", timeout=3)
        if resp.status_code != 200:
            return False
        models = [m.get("id", "") for m in resp.json().get("data", [])]
        return any(model.lower() in m.lower() for m in models)
    except Exception:
        return False


def ensure_lm_studio(api_base: str, model: str) -> bool:
    """Ensure LM Studio is running and the model is loaded.

    Returns True if ready, False if timed out.
    Called both when submitting tasks (background warm-up)
    and right before summarization (blocking check).
    """
    log = get_logger()

    # Already ready — nothing to do
    if is_model_loaded(api_base, model):
        return True

    # Start LM Studio app if not running
    result = subprocess.run(["pgrep", "-f", "LM Studio.app"], capture_output=True)
    if result.returncode != 0:
        log.info("Starting LM Studio...")
        subprocess.Popen(["open", LM_STUDIO_APP])
        # Wait for the app to launch
        for _ in range(30):
            time.sleep(2)
            if is_server_ready(api_base):
                break
        else:
            log.warning("LM Studio did not start in time")
            return False

    # Server is up — load the model
    if not is_model_loaded(api_base, model):
        log.info(f"Loading model {model} (TTL={MODEL_TTL}s)...")
        subprocess.Popen([
            LMS_CLI, "load", model,
            "--ttl", str(MODEL_TTL),
            "--yes",
        ])

    # Wait for model to be ready
    deadline = time.time() + LOAD_TIMEOUT
    while time.time() < deadline:
        if is_model_loaded(api_base, model):
            log.info(f"Model {model} is ready")
            return True
        time.sleep(3)

    log.warning(f"Model {model} did not load within {LOAD_TIMEOUT}s")
    return False


def warm_up_async(api_base: str, model: str):
    """Trigger model warm-up in a background thread (non-blocking)."""
    import threading
    t = threading.Thread(target=ensure_lm_studio, args=(api_base, model), daemon=True)
    t.start()
