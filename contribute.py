# SPDX-License-Identifier: AGPL-3.0-only
# SkyShards local solver. See LICENSE.

import json
import os
import threading
import urllib.error
import urllib.request
from typing import Dict, Optional, Tuple

import config

ENABLED = config.CONTRIBUTE
URL = config.CONTRIBUTE_URL
TIMEOUT_SECONDS = 20.0


def _user_agent() -> str:
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION"), encoding="utf-8") as f:
            version = f.read().strip()
    except OSError:
        version = "dev"
    return f"SkyShards-LocalSolver/{version} (+https://github.com/Campionnn/SkyShards-Solver)"


USER_AGENT = _user_agent()

FULL_GRID_CELLS = 100


def worth_offering(params: Dict, result: Dict) -> bool:
    if not ENABLED or not isinstance(result, dict):
        return False
    if result.get("status") not in ("OPTIMAL", "FEASIBLE", "CANCELLED"):
        return False
    if not result.get("mutations"):
        return False
    if params.get("locks") or params.get("unique_crops"):  # UNIQUE_CROPS
        return False
    targets = params.get("targets") or []
    cells = params.get("cells") or []
    if len(cells) == FULL_GRID_CELLS:
        return True
    return len(targets) == 1 and targets[0].get("mutation") == "gloomgourd" and bool(targets[0].get("maximize"))


def _body(params: Dict, result: Dict) -> Dict:
    """What gets uploaded: the request's problem fields and the layout."""
    return {
        "params": {k: v for k, v in params.items() if k in ("cells", "targets", "priorities", "effect_weights", "buff_crops")},
        "placements": [
            {"crop": p["crop"], "position": p["position"], "size": p["size"]}
            for p in result.get("placements", []) if not p.get("locked")
        ],
        "mutations": [
            {"mutation": m["mutation"], "position": m["position"], "size": m["size"]}
            for m in result.get("mutations", [])
        ],
    }


def offer(params: Dict, result: Dict) -> None:
    """Server mode: upload in the background, report on the console."""
    if not worth_offering(params, result):
        return
    threading.Thread(target=_send, args=(_body(params, result),), daemon=True).start()


def offer_now(params: Dict, result: Dict) -> Dict:
    """Command-line mode: the same offer, but wait for the answer and return it."""
    if not worth_offering(params, result):
        return {"offered": False, "accepted": None, "detail": None}
    accepted, detail = _send(_body(params, result), echo=False)
    return {"offered": True, "accepted": accepted, "detail": detail}


def _tiers(payload: Dict) -> str:
    """'score 3.2 -> 3.2, priority 2100 -> 2030, cells 82 -> 81' (server -> yours)."""
    parts = []
    for label, key in (("score", "score"), ("priority", "priority"), ("cells", "cells")):
        server, yours = payload.get(f"server_{key}"), payload.get(f"submitted_{key}")
        if server is not None and yours is not None:
            parts.append(f"{label} {server} -> {yours}")
    return ", ".join(parts) or "no details"


def _send(body: Dict, echo: bool = True) -> Tuple[Optional[bool], str]:
    """POST the body; returns (accepted, message)."""
    data = json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    req = urllib.request.Request(URL, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        outcome = (None, f"server refused ({e.code})")
    except Exception as e:
        outcome = (None, f"could not reach the public server: {e}")
    else:
        if payload.get("accepted"):
            outcome = (True, f"accepted: your layout beat the server's - {_tiers(payload)} - thanks!")
        else:
            outcome = (False, f"not stored: {payload.get('reason', 'unknown')}")
    if echo:
        print(f"[contribute] {outcome[1]}", flush=True)
    return outcome
