"""Generate valid LIBERO BDDL files and official uestc-libero-scenes packs."""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

import numpy as np

from catalog import ARENA_BY_ID, ASSET_REGIONS, FIXTURE_TYPES


def normalize_task_name(instruction: str) -> str:
    cleaned = " ".join(instruction.split())
    return re.sub(r"[^a-z0-9]+", "_", cleaned.lower()).strip("_")


def build_bddl(spec: dict) -> str:
    """Build a valid LIBERO BDDL string from a scene studio specification.

    spec keys:
      arena_id: str (one of ARENA_BY_ID)
      instruction: str (English language instruction)
      items: list of {
          name: str (e.g. 'akita_black_bowl_1'),
          type: str (e.g. 'akita_black_bowl'),
          kind: 'fixture' | 'object',
          x: float, y: float, yaw: float,
          range_half: float (optional, default 0.01)
      }
      goals: list of {
          predicate: 'On' | 'In',
          obj: str (item name),
          target: str (item name or '<item_name>_<region_name>')
      }
    """
    arena = ARENA_BY_ID[spec["arena_id"]]
    ws_name = arena["workspace_name"]
    ws_type = arena["workspace_type"]
    instruction = " ".join(str(spec.get("instruction", "place object on target")).split())
    if not instruction:
        instruction = "place object on target"

    items = spec.get("items", [])
    goals = spec.get("goals", [])

    # Partition fixtures vs objects
    fixtures_by_type: dict[str, list[str]] = {}
    objects_by_type: dict[str, list[str]] = {}
    for item in items:
        kind = item.get("kind") or ("fixture" if item["type"] in FIXTURE_TYPES else "object")
        bucket = fixtures_by_type if kind == "fixture" else objects_by_type
        bucket.setdefault(item["type"], []).append(item["name"])

    region_blocks = []
    init_lines = []

    # Collect fixture XY footprints so objects hidden inside cabinets/microwaves/shelves
    # don't cause LIBERO's 2D tabletop PlacementSampler to fail during env.reset()
    # (the exact 3D pose inside the closed drawer/container is restored via .npy / set_init_state).
    fixture_xy = [
        (float(it.get("x", 0.0)), float(it.get("y", 0.0)))
        for it in items
        if (it.get("kind") or ("fixture" if it["type"] in FIXTURE_TYPES else "object")) == "fixture"
    ]
    used_spawn_xy: list[tuple[float, float]] = list(fixture_xy)

    def _safe_bddl_xy(raw_x: float, raw_y: float, is_fixture: bool) -> tuple[float, float]:
        if is_fixture:
            return raw_x, raw_y
        # If object is too close to any fixture (e.g. inside drawer/microwave or on cabinet top),
        # pick a non-overlapping fallback slot on the table for env.reset().
        near_fixture = any(abs(raw_x - fx) < 0.20 and abs(raw_y - fy) < 0.20 for fx, fy in fixture_xy)
        near_used = any(abs(raw_x - ux) < 0.06 and abs(raw_y - uy) < 0.06 for ux, uy in used_spawn_xy)
        if not near_fixture and not near_used:
            used_spawn_xy.append((raw_x, raw_y))
            return raw_x, raw_y
        bounds = arena.get("table_bounds", [-0.35, 0.30, -0.35, 0.35])
        for gx in np.linspace(bounds[0] + 0.08, bounds[1] - 0.08, 7):
            for gy in np.linspace(bounds[2] + 0.08, bounds[3] - 0.08, 7):
                if all(abs(gx - fx) > 0.22 or abs(gy - fy) > 0.22 for fx, fy in fixture_xy) and \
                   all(abs(gx - ux) > 0.09 or abs(gy - uy) > 0.09 for ux, uy in used_spawn_xy):
                    used_spawn_xy.append((float(gx), float(gy)))
                    return float(gx), float(gy)
        return raw_x, raw_y

    for item in items:
        name = item["name"]
        kind = item.get("kind") or ("fixture" if item["type"] in FIXTURE_TYPES else "object")
        raw_x = float(item.get("x", 0.0))
        raw_y = float(item.get("y", 0.0))
        x, y = _safe_bddl_xy(raw_x, raw_y, kind == "fixture")
        yaw = float(item.get("yaw", 0.0))
        half = float(item.get("range_half", 0.008))
        reg_name = f"{name}_init_region"
        region_blocks.append(
            f"      ({reg_name}\n"
            f"          (:target {ws_name})\n"
            f"          (:ranges (\n"
            f"              ({x - half:.5f} {y - half:.5f} {x + half:.5f} {y + half:.5f})\n"
            f"            )\n"
            f"          )\n"
            f"          (:yaw_rotation (\n"
            f"              ({yaw:.5f} {yaw:.5f})\n"
            f"            )\n"
            f"          )\n"
            f"      )"
        )
        init_lines.append(f"    (On {name} {ws_name}_{reg_name})")

        # Declare known sub-regions on containers/furniture
        for sub_reg in ASSET_REGIONS.get(item["type"], []):
            region_blocks.append(
                f"      ({sub_reg}\n"
                f"          (:target {name})\n"
                f"      )"
            )

    fixture_lines = [f"    {ws_name} - {ws_type}"]
    for ftype, names in fixtures_by_type.items():
        fixture_lines.append(f"    {' '.join(names)} - {ftype}")

    object_lines = []
    for otype, names in objects_by_type.items():
        object_lines.append(f"    {' '.join(names)} - {otype}")

    # Collect objects of interest from goals (fallback to first object)
    interest = []
    for g in goals:
        for token in (g.get("obj"), g.get("target")):
            if not token:
                continue
            # Map '<item>_<region>' back to '<item>' if needed
            base_item = token
            for item in items:
                if token == item["name"] or token.startswith(item["name"] + "_"):
                    base_item = item["name"]
                    break
            if base_item not in interest and base_item != ws_name:
                interest.append(base_item)
    if not interest and items:
        interest.append(items[0]["name"])

    goal_clauses = []
    for g in goals:
        pred = g.get("predicate", "On")
        if pred not in ("On", "In"):
            raise ValueError(f"Unsupported goal predicate for scoring v2: {pred}")
        goal_clauses.append(f"({pred} {g['obj']} {g['target']})")

    goal_expr = f"(And {' '.join(goal_clauses)})" if goal_clauses else "(And)"

    lines = [
        f"(define (problem {arena['problem']})",
        "  (:domain robosuite)",
        f"  (:language {instruction})",
        "    (:regions",
        "\n".join(region_blocks),
        "    )",
        "",
        "  (:fixtures",
        "\n".join(fixture_lines),
        "  )",
        "",
        "  (:objects",
        "\n".join(object_lines) if object_lines else "",
        "  )",
        "",
        "  (:obj_of_interest",
        "\n".join(f"    {x}" for x in interest),
        "  )",
        "",
        "  (:init",
        "\n".join(init_lines),
        "  )",
        "",
        "  (:goal",
        f"    {goal_expr}",
        "  )",
        "",
        ")",
    ]
    return "\n".join(lines) + "\n"


def export_scene_pack(
    pack_dir: Path,
    asset_id: str,
    suite: str,
    task_id: int,
    label: str,
    instruction: str,
    bddl_text: str,
    states_list: list[np.ndarray],
    max_steps: int,
    reference_steps: list[int],
    seed: int = 101,
) -> dict:
    """Write/update an official uestc-libero-scenes pack and custom-scenes.json."""
    pack_dir = pack_dir.resolve()
    bddl_dir = pack_dir / "bddl"
    states_dir = pack_dir / "states"
    bddl_dir.mkdir(parents=True, exist_ok=True)
    states_dir.mkdir(parents=True, exist_ok=True)

    instruction_clean = " ".join(instruction.split())
    task_name = normalize_task_name(instruction_clean)
    if not task_name:
        raise ValueError("Instruction must contain English letters or digits")

    bddl_rel = f"bddl/{asset_id}.bddl"
    states_rel = f"states/{asset_id}.npy"
    bddl_path = pack_dir / bddl_rel
    states_path = pack_dir / states_rel

    bddl_path.write_text(bddl_text, encoding="utf-8")
    states_arr = np.asarray(states_list, dtype=np.float64)
    if states_arr.ndim == 1:
        states_arr = states_arr[None, :]
    np.save(states_path, states_arr, allow_pickle=False)

    bddl_sha = hashlib.sha256(bddl_path.read_bytes()).hexdigest()
    states_sha = hashlib.sha256(states_path.read_bytes()).hexdigest()

    manifest_path = pack_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        manifest = {"version": 1, "scenes": {}}

    manifest["version"] = 1
    manifest.setdefault("scenes", {})[asset_id] = {
        "suite": suite,
        "task_id": int(task_id),
        "task_name": task_name,
        "instruction": instruction_clean,
        "bddl": bddl_rel,
        "bddl_sha256": bddl_sha,
        "states": states_rel,
        "states_sha256": states_sha,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    # Update custom-scenes.json alongside the pack
    scenes_path = pack_dir / "custom-scenes.json"
    scenes = json.loads(scenes_path.read_text(encoding="utf-8")) if scenes_path.is_file() else []
    entry = {
        "id": asset_id,
        "label": label or asset_id,
        "suite": suite,
        "task_id": int(task_id),
        "task_name": task_name,
        "scene_asset": asset_id,
        "init_state_id": 0,
        "seed": int(seed),
        "max_steps": int(max_steps),
        "scoring": {
            "version": 2,
            "reference_steps": [int(s) for s in reference_steps],
        },
    }
    scenes = [s for s in scenes if s.get("scene_asset") != asset_id]
    scenes.append(entry)
    scenes_path.write_text(json.dumps(scenes, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "pack_dir": str(pack_dir),
        "asset_id": asset_id,
        "task_name": task_name,
        "bddl_path": str(bddl_path),
        "states_path": str(states_path),
        "manifest_path": str(manifest_path),
        "scenes_path": str(scenes_path),
        "num_states": int(len(states_arr)),
        "scene_entry": entry,
    }


def verify_scene_pack_entry(pack_dir: Path, scene_entry: dict) -> dict:
    """Run the EXACT official competition validators (libero_runner + libero_scene_pack + scoring v2)."""
    from evaluation_adapters.libero.scoring import GoalScore, native_goals, validate_scoring
    from evaluation_adapters.libero_runner import create_environment, validate_scenarios
    from evaluation_adapters.libero_scene_pack import load_scene_asset

    old_env = os.environ.get("LIBERO_SCENE_PACK")
    os.environ["LIBERO_SCENE_PACK"] = str(pack_dir.resolve())
    env = None
    try:
        validate_scenarios([scene_entry], 1)
        bddl, state, instruction = load_scene_asset(scene_entry, root=pack_dir)
        scorer = GoalScore(validate_scoring(scene_entry["scoring"]))
        env, _obs, loaded_instr = create_environment(scene_entry)
        initial_targets = native_goals(env, len(scorer.since))
        if any(initial_targets):
            raise ValueError(f"Initial state already satisfies a target predicate: {initial_targets}")
        return {
            "ok": True,
            "instruction": loaded_instr,
            "bddl": str(bddl),
            "state_dim": int(len(state)),
            "initial_targets": initial_targets,
            "check_success": bool(env.check_success()),
        }
    finally:
        if env is not None:
            env.close()
        if old_env is None:
            os.environ.pop("LIBERO_SCENE_PACK", None)
        else:
            os.environ["LIBERO_SCENE_PACK"] = old_env
