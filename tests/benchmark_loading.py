"""Measure and validate Studio loading operations against a running server.

Run with ``python tests/benchmark_loading.py --runs 3`` while the Studio API is
available. The script uses only the Python standard library and does not launch
or control a browser.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path


DEFAULT_BASE_URL = "http://127.0.0.1:8765"
SCENE_ID = "libero-1"
SETTLE_STEPS = 35


def request_json(
    base_url: str,
    path: str,
    body: dict | None = None,
) -> tuple[dict, int, float]:
    payload = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept-Encoding": "identity"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        data=payload,
        headers=headers,
        method="POST" if payload is not None else "GET",
    )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            raw = response.read()
    except urllib.error.URLError as error:
        raise RuntimeError(f"Request to {path} failed: {error}") from error
    data = json.loads(raw)
    elapsed_ms = (time.perf_counter() - started) * 1000
    return data, len(raw), elapsed_ms


def validate_load_response(data: dict) -> dict:
    assert data.get("mode") == "public", "public scene response has the wrong mode"
    geometry = data.get("geometry")
    assert isinstance(geometry, dict), "public scene response has no geometry"
    assert geometry.get("geoms"), "public scene response has no geoms"
    assert isinstance(geometry.get("meshes"), dict), "mesh payload is missing"
    cameras = data.get("cameras")
    assert isinstance(cameras, dict), "public scene response has no camera payload"
    assert cameras.get("agentview"), "agentview image is missing"
    assert cameras.get("robot0_eye_in_hand"), "wrist camera image is missing"
    assert "hd" not in cameras, "load response unexpectedly renders an unused high-resolution camera"
    assert isinstance(data.get("items"), list), "runtime item list is missing"
    return {
        "geom_count": len(geometry["geoms"]),
        "mesh_count": len(geometry["meshes"]),
        "texture_count": len(geometry.get("textures", {})),
        "camera_names": sorted(cameras),
        "item_count": len(data["items"]),
    }


def validate_settle_response(data: dict) -> dict:
    assert isinstance(data.get("items"), list), "settle response has no runtime items"
    cameras = data.get("cameras")
    assert isinstance(cameras, dict), "settle response has no camera payload"
    assert cameras.get("agentview"), "settle response has no agentview image"
    assert cameras.get("robot0_eye_in_hand"), "settle response has no wrist camera image"
    assert "hd" not in cameras, "settle response unexpectedly renders an unused high-resolution camera"
    assert "geometry" not in data, "settle response unexpectedly includes full geometry"
    return {"camera_names": sorted(cameras), "item_count": len(data["items"])}


def summarize(samples: list[dict]) -> dict:
    timings = [sample["elapsed_ms"] for sample in samples]
    return {
        "runs": samples,
        "median_ms": round(statistics.median(timings), 1),
        "min_ms": round(min(timings), 1),
        "max_ms": round(max(timings), 1),
    }


def run_benchmark(base_url: str, runs: int) -> dict:
    load_body = {"scene_id": SCENE_ID, "init_state_id": 0, "shadows": False}
    load_samples = []
    load_shape = None
    for index in range(runs + 1):
        data, response_bytes, elapsed_ms = request_json(base_url, "/api/load_public", load_body)
        load_shape = validate_load_response(data)
        sample = {
            "elapsed_ms": round(elapsed_ms, 1),
            "response_bytes": response_bytes,
            **load_shape,
        }
        if index == 0:
            cold_load = sample
        else:
            load_samples.append(sample)

    settle_body = {"steps": SETTLE_STEPS, "shadows": False}
    settle_samples = []
    for _ in range(runs):
        data, response_bytes, elapsed_ms = request_json(base_url, "/api/settle", settle_body)
        settle_shape = validate_settle_response(data)
        settle_samples.append({
            "elapsed_ms": round(elapsed_ms, 1),
            "response_bytes": response_bytes,
            **settle_shape,
        })

    switch_samples = []
    switch_shapes = {}
    for run_index in range(runs):
        for visit_index, scene_id in enumerate(("libero-1", "libero-2", "libero-1")):
            switched, response_bytes, elapsed_ms = request_json(
                base_url,
                "/api/load_public",
                {"scene_id": scene_id, "init_state_id": 0 if scene_id == "libero-1" else 1, "shadows": False},
            )
            shape = validate_load_response(switched)
            meta = switched.get("meta") or {}
            assert meta.get("scene_id") == scene_id, f"requested {scene_id}, received {meta.get('scene_id')}"
            switch_shapes[scene_id] = shape
            if visit_index > 0:
                switch_samples.append({"run": run_index + 1, "scene_id": scene_id,
                                       "elapsed_ms": round(elapsed_ms, 1),
                                       "response_bytes": response_bytes, **shape})

    public_scene, _, _ = request_json(
        base_url,
        "/api/load_public",
        {"scene_id": "libero-1", "init_state_id": 0, "shadows": False},
    )
    custom_data, custom_bytes, custom_ms = request_json(
        base_url,
        "/api/build_custom",
        {"spec": public_scene["spec"], "settle_steps": 0, "shadows": False},
    )
    assert custom_data.get("mode") == "custom", "custom scene response has the wrong mode"
    assert custom_data.get("geometry", {}).get("geoms"), "custom scene response has no geometry"
    restored_scene, restored_bytes, restored_ms = request_json(
        base_url,
        "/api/load_public",
        {"scene_id": "libero-1", "init_state_id": 0, "shadows": False},
    )
    assert (restored_scene.get("meta") or {}).get("scene_id") == "libero-1"
    custom_transition = {
        "custom_build": {"elapsed_ms": round(custom_ms, 1), "response_bytes": custom_bytes,
                         "geom_count": len(custom_data["geometry"]["geoms"])},
        "return_to_cached_public": {"elapsed_ms": round(restored_ms, 1),
                                     "response_bytes": restored_bytes,
                                     **validate_load_response(restored_scene)},
    }

    cache_seed, full_geometry_bytes, _ = request_json(
        base_url,
        "/api/load_public",
        {"scene_id": "libero-2", "init_state_id": 1, "shadows": False},
    )
    assert cache_seed.get("geometry_included") is True
    assert cache_seed.get("geometry")
    request_json(base_url, "/api/load_public", {
        "scene_id": "libero-1", "init_state_id": 0, "shadows": False,
    })
    cache_hit, cached_geometry_bytes, cache_hit_ms = request_json(
        base_url,
        "/api/load_public",
        {
            "scene_id": "libero-2",
            "init_state_id": 1,
            "shadows": False,
            "cached_geometry_key": cache_seed["geometry_key"],
        },
    )
    assert cache_hit.get("geometry_included") is False
    assert "geometry" not in cache_hit
    assert cache_hit.get("geometry_key") == cache_seed.get("geometry_key")
    assert (cache_hit.get("meta") or {}).get("scene_id") == "libero-2"
    assert cache_hit.get("items") == cache_seed.get("items")
    geometry_cache_result = {
        "full_response_bytes": full_geometry_bytes,
        "cache_hit_response_bytes": cached_geometry_bytes,
        "response_bytes_reduction_percent": round(
            (1 - cached_geometry_bytes / full_geometry_bytes) * 100, 1
        ),
        "cache_hit_elapsed_ms": round(cache_hit_ms, 1),
        "geometry_key": cache_hit["geometry_key"],
        "item_count": len(cache_hit["items"]),
    }

    return {
        "captured_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "base_url": base_url,
        "scene_id": SCENE_ID,
        "init_state_id": 0,
        "settle_steps": SETTLE_STEPS,
        "cold_load": cold_load,
        "warm_load": summarize(load_samples),
        "manual_settle": summarize(settle_samples),
        "public_switch_sequence": {
            "sequence": ["libero-1", "libero-2", "libero-1"],
            "measured_visits": switch_samples,
            "scene_shapes": switch_shapes,
        },
        "public_custom_public_transition": custom_transition,
        "browser_geometry_cache_api": geometry_cache_result,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--runs", type=int, default=3, help="measured warm runs per operation")
    parser.add_argument("--output", type=Path, help="write the JSON report to this path")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")

    report = run_benchmark(args.base_url, args.runs)
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")


if __name__ == "__main__":
    main()
