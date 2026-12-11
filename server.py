"""Docker-side HTTP server for LIBERO Scene Studio (Interactive Inspector + Unity-style Authoring)."""
from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import io
import json
import math
import os
import queue
import re
import sys
import tempfile
import threading
import time
import traceback
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import mujoco
import numpy as np
from PIL import Image, ImageDraw, ImageFont

STUDIO_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = Path(os.environ.get("STUDIO_WORKSPACE", "/workspace")).resolve()
STATIC_DIR = STUDIO_DIR / "static"
PROJECTS_DIR = STUDIO_DIR / "projects"
REPLAYS_DIR = STUDIO_DIR / "replays"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

# Continuous 20Hz teleoperation parameters (upper-bound aligned to LIBERO OSC_POSE)
TELEOP_CONTROL_HZ = 20
TELEOP_DT = 1.0 / TELEOP_CONTROL_HZ  # 0.05s per native env.step
TELEOP_V_MAX = 0.26          # m/s per axis (LIBERO box-bounded, near OSC full output)
TELEOP_W_MAX = 1.40          # rad/s per axis
TELEOP_SHIFT_SCALE = 0.25    # Shift breath-hold speed multiplier
TELEOP_KP_POS = 0.032        # m for full 1.0 OSC command
TELEOP_KP_ROT = 0.30         # rad for full 1.0 OSC command
TELEOP_MAX_LEAD_POS = 0.045  # anti-windup clamp (m)
TELEOP_MAX_LEAD_ROT = 0.40   # anti-windup clamp (rad)
TELEOP_GRIPPER_STEPS = 18    # Panda gripper full open/close duration at 20Hz
TELEOP_SETTLE_MAX_STEPS = 25 # Auto-settle tail cap after releasing keys/gripper
TELEOP_DEADMAN_SEC = 0.45    # Stop motion if client heartbeat lapses
TELEOP_CAM_STRIDE_3D = 4     # Refresh side preview cams every N steps in 3D viewport mode
TELEOP_MAX_UNDO = 200        # Max pause checkpoints retained for Play Mode undo/redo

if str(STUDIO_DIR) not in sys.path:
    sys.path.insert(0, str(STUDIO_DIR))
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bddl_builder import build_bddl, export_scene_pack, normalize_task_name, verify_scene_pack_entry
from catalog import ARENA_BY_ID, ARENA_BY_PROBLEM, ASSET_REGIONS, FIXTURE_TYPES, get_catalog
from evaluation_adapters.libero.replay import ReplayWriter
from evaluation_adapters.libero.scoring import GoalScore


def _disable_camera_observables(env):
    """Disable robosuite per-step *_image observables so pure physics env.step runs at ~9ms instead of ~110ms."""
    try:
        core = env.env
        for key in list(getattr(core, "_observables", {}).keys()):
            if key.endswith("_image"):
                core.modify_observable(key, "enabled", False)
    except Exception:
        pass


def _get_watermark_font(size: int = 13):
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    ):
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _draw_step_watermark(agent_img: Image.Image, wrist_img: Image.Image, step: int, total_steps: int, success: bool = False):
    """Overlay crisp corner step watermark on the dual-view replay frames."""
    font = _get_watermark_font(13)
    small_font = _get_watermark_font(11)

    a = agent_img.convert("RGBA")
    w = wrist_img.convert("RGBA")

    # Top-left step badge on agentview
    step_text = f"STEP {step:04d} / {total_steps:04d}" + ("  OK" if success else "")
    draw_a = ImageDraw.Draw(a)
    bbox = draw_a.textbbox((0, 0), step_text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = 7, 4
    bg_color = (22, 118, 52, 215) if success else (12, 16, 26, 205)
    border_color = (96, 232, 134, 240) if success else (92, 148, 255, 220)
    draw_a.rounded_rectangle(
        [6, 6, 6 + tw + pad_x * 2, 6 + th + pad_y * 2],
        radius=5,
        fill=bg_color,
        outline=border_color,
        width=1,
    )
    draw_a.text((6 + pad_x, 6 + pad_y - bbox[1]), step_text, fill=(245, 248, 255, 255), font=font)

    # Subtle bottom-left view tags
    for img_rgba, tag in ((a, "AGENTVIEW"), (w, "HANDVIEW")):
        d = ImageDraw.Draw(img_rgba)
        tb = d.textbbox((0, 0), tag, font=small_font)
        lw, lh = tb[2] - tb[0], tb[3] - tb[1]
        y0 = img_rgba.height - lh - 10
        d.rounded_rectangle([6, y0, 6 + lw + 10, img_rgba.height - 4], radius=3, fill=(10, 14, 22, 170))
        d.text((11, y0 + 2 - tb[1]), tag, fill=(205, 218, 240, 240), font=small_font)

    return a.convert("RGB"), w.convert("RGB")


def quat_wxyz_to_yaw(q) -> float:
    w, x, y, z = float(q[0]), float(q[1]), float(q[2]), float(q[3])
    siny_cosp = 2.0 * (w * z + x * y)
    cosy_cosp = 1.0 - 2.0 * (y * y + z * z)
    return float(math.atan2(siny_cosp, cosy_cosp))


def yaw_to_quat_wxyz(yaw: float) -> list[float]:
    half = 0.5 * float(yaw)
    return [math.cos(half), 0.0, 0.0, math.sin(half)]


def _quat_mul_wxyz(q1, q2) -> list[float]:
    w1, x1, y1, z1 = float(q1[0]), float(q1[1]), float(q1[2]), float(q1[3])
    w2, x2, y2, z2 = float(q2[0]), float(q2[1]), float(q2[2]), float(q2[3])
    out = np.array(
        [
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
        ],
        dtype=np.float64,
    )
    n = float(np.linalg.norm(out))
    if n > 1e-8:
        out /= n
    return out.tolist()


def _body_world_z_bounds(model, data, bid: int) -> tuple[float, float] | None:
    """Compute tight world-Z (z_min, z_max) of all geoms attached to body `bid`."""
    if bid < 0:
        return None
    z_min = float("inf")
    z_max = float("-inf")
    found = False
    for gid in range(model.ngeom):
        if int(model.geom_bodyid[gid]) != bid:
            continue
        gtype = int(model.geom_type[gid])
        gpos = data.geom_xpos[gid]
        gsize = model.geom_size[gid]
        rmat = data.geom_xmat[gid].reshape(3, 3)
        z_row = rmat[2, :]
        if gtype == 7:  # mesh
            mid = int(model.geom_dataid[gid])
            if mid < 0:
                continue
            vadr = int(model.mesh_vertadr[mid])
            vnum = int(model.mesh_vertnum[mid])
            if vnum <= 0:
                continue
            wz = model.mesh_vert[vadr : vadr + vnum] @ z_row + float(gpos[2])
            z_min = min(z_min, float(wz.min()))
            z_max = max(z_max, float(wz.max()))
            found = True
        elif gtype == 6:  # box
            hz = float(np.sum(np.abs(z_row) * gsize[:3]))
            z_min = min(z_min, float(gpos[2]) - hz)
            z_max = max(z_max, float(gpos[2]) + hz)
            found = True
        elif gtype == 5:  # cylinder
            r, hh = float(gsize[0]), float(gsize[1])
            cos_a = abs(float(z_row[2]))
            sin_a = math.sqrt(max(0.0, 1.0 - cos_a * cos_a))
            hz = hh * cos_a + r * sin_a
            z_min = min(z_min, float(gpos[2]) - hz)
            z_max = max(z_max, float(gpos[2]) + hz)
            found = True
        elif gtype == 3:  # capsule
            r, hh = float(gsize[0]), float(gsize[1])
            hz = r + hh * abs(float(z_row[2]))
            z_min = min(z_min, float(gpos[2]) - hz)
            z_max = max(z_max, float(gpos[2]) + hz)
            found = True
        elif gtype == 2:  # sphere
            r = float(gsize[0])
            z_min = min(z_min, float(gpos[2]) - r)
            z_max = max(z_max, float(gpos[2]) + r)
            found = True
        elif gtype == 4:  # ellipsoid
            hz = float(np.linalg.norm(z_row * gsize[:3]))
            z_min = min(z_min, float(gpos[2]) - hz)
            z_max = max(z_max, float(gpos[2]) + hz)
            found = True
    return (z_min, z_max) if found else None


def _match_site_region(
    spos: np.ndarray,
    smat: np.ndarray,
    ssize: np.ndarray,
    rname: str,
    obj_pos: np.ndarray,
    obj_z_min: float | None,
) -> tuple[bool, float]:
    """Check whether an object sits on a surface site or inside a volume site without bleeding across boundaries."""
    local = smat.T @ (obj_pos - spos)
    site_world_half_z = float(np.sum(np.abs(smat[2, :]) * ssize[:3]))
    is_surface = rname.endswith("top_side") or rname.endswith("cook_region") or site_world_half_z <= 0.01

    if is_surface:
        horiz_sq = 0.0
        for k in range(3):
            if abs(float(smat[2, k])) <= 0.7:
                if abs(float(local[k])) > float(ssize[k]) + 0.015:
                    return False, float("inf")
                horiz_sq += float(local[k]) ** 2
        surface_z = float(spos[2]) + site_world_half_z
        if obj_z_min is not None:
            dz = float(obj_z_min) - surface_z
            if dz < -0.020 or dz > 0.045 or float(obj_pos[2]) < surface_z - 0.005:
                return False, float("inf")
            score = abs(dz) + 0.25 * math.sqrt(horiz_sq)
        else:
            dz = float(obj_pos[2]) - surface_z
            if dz < -0.005 or dz > 0.12:
                return False, float("inf")
            score = abs(dz) + 0.25 * math.sqrt(horiz_sq)
        return True, score

    # Volume site (drawer/container/microwave/shelf interior): check true OBB with tight vertical tolerance
    # so e.g. top_region (3cm half-height) never bleeds upward through top_side!
    horiz_sq = 0.0
    for k in range(3):
        if abs(float(smat[2, k])) <= 0.7:
            if abs(float(local[k])) > float(ssize[k]) + 0.015:
                return False, float("inf")
            horiz_sq += float(local[k]) ** 2
    world_dz = float(obj_pos[2] - spos[2])
    if world_dz < -(site_world_half_z + 0.010) or world_dz > (site_world_half_z + 0.005):
        return False, float("inf")
    return True, abs(world_dz) + 0.25 * math.sqrt(horiz_sq)


def _rot_err_xyzw(target, current) -> np.ndarray:
    a, b, c, d = float(target[0]), float(target[1]), float(target[2]), float(target[3])
    x, y, z, w = -float(current[0]), -float(current[1]), -float(current[2]), float(current[3])
    q = np.array(
        [d * x + a * w + b * z - c * y, d * y - a * z + b * w + c * x, d * z + a * y - b * x + c * w, d * w - a * x - b * y - c * z],
        dtype=np.float64,
    )
    q /= max(float(np.linalg.norm(q)), 1e-8)
    if q[3] < 0.0:
        q = -q
    s = float(np.linalg.norm(q[:3]))
    if s < 1e-8:
        return np.zeros(3, dtype=np.float64)
    return q[:3] * (2.0 * math.atan2(s, float(q[3])) / s)


def _axis_angle_to_quat_xyzw(aa: np.ndarray) -> np.ndarray:
    ang = float(np.linalg.norm(aa))
    if ang < 1e-8:
        return np.array([0.0, 0.0, 0.0, 1.0], dtype=np.float64)
    ax = aa / ang
    s = math.sin(ang * 0.5)
    return np.array([ax[0] * s, ax[1] * s, ax[2] * s, math.cos(ang * 0.5)], dtype=np.float64)


def _quat_mul_xyzw(q1: np.ndarray, q2: np.ndarray) -> np.ndarray:
    x1, y1, z1, w1 = q1
    x2, y2, z2, w2 = q2
    return np.array(
        [
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        ],
        dtype=np.float64,
    )


def _quat_xyzw_to_rotmat(q: np.ndarray) -> np.ndarray:
    x, y, z, w = float(q[0]), float(q[1]), float(q[2]), float(q[3])
    n = math.sqrt(x * x + y * y + z * z + w * w)
    if n < 1e-8:
        return np.eye(3, dtype=np.float64)
    x, y, z, w = x / n, y / n, z / n, w / n
    return np.array(
        [
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w), 2.0 * (x * z + y * w)],
            [2.0 * (x * y + z * w), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
            [2.0 * (x * z - y * w), 2.0 * (y * z + x * w), 1.0 - 2.0 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def _transform_teleop_motion(
    pos_cmd: np.ndarray,
    rot_cmd: np.ndarray,
    cur_quat_xyzw: np.ndarray,
    control_frame: str,
) -> tuple[np.ndarray, np.ndarray]:
    """Map canonical teleop inputs into world-frame velocity vectors using ONLY public eef_quat."""
    if control_frame not in ("wrist_horiz", "wrist_3d", "wrist_cockpit"):
        return pos_cmd, rot_cmd

    rmat = _quat_xyzw_to_rotmat(cur_quat_xyzw)
    # In LIBERO Panda, EEF local axes align with robot0_eye_in_hand screen:
    # local +X = screen up, local +Y = screen right, local +Z = look forward (into screen / down at default pose).
    e_up = rmat[:, 0]
    e_right = rmat[:, 1]
    e_fwd = rmat[:, 2]

    px, py, pz = float(pos_cmd[0]), float(pos_cmd[1]), float(pos_cmd[2])
    rx, ry, rz = float(rot_cmd[0]), float(rot_cmd[1]), float(rot_cmd[2])

    if control_frame == "wrist_cockpit":
        # Outer Wilds 6-DOF spaceship cockpit (eye_in_hand = windshield):
        # LS Up (-px) -> +e_fwd (fly into crosshair), LS Right (+py) -> +e_right (strafe), RT/LT (+pz) -> +e_up (up/down thrust)
        # RS Up (-ry) -> +e_right (pitch up), RS Left (+rz) -> +e_up (yaw left), LB+RS Right (+rx) -> +e_fwd (roll CW)
        pos_world = (-px) * e_fwd + py * e_right + pz * e_up
        rot_world = rx * e_fwd + (-ry) * e_right + rz * e_up
        return pos_world, rot_world

    if control_frame == "wrist_3d":
        pos_world = (-px) * e_up + py * e_right + (-pz) * e_fwd
        rot_world = (-rx) * e_up + (-ry) * e_right + (-rz) * e_fwd
        return pos_world, rot_world

    # wrist_horiz: continuous Swing-Twist de-tilt (remove shortest-arc tilt to -Z world so Pitch+Roll never jumps)
    world_z = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    des_fwd = np.array([0.0, 0.0, -1.0], dtype=np.float64)
    dot = float(np.clip(np.dot(e_fwd, des_fwd), -1.0, 1.0))
    if dot > 1.0 - 1e-8:
        q_level = cur_quat_xyzw
    elif dot < -1.0 + 1e-8:
        # 180 deg upside-down fallback: flip around a horizontal axis derived from e_up
        flip_axis = np.array([e_up[0], e_up[1], 0.0], dtype=np.float64)
        fn = float(np.linalg.norm(flip_axis))
        flip_axis = flip_axis / fn if fn > 1e-6 else np.array([1.0, 0.0, 0.0], dtype=np.float64)
        q_level = _quat_mul_xyzw(_axis_angle_to_quat_xyzw(flip_axis * math.pi), cur_quat_xyzw)
    else:
        axis = np.cross(e_fwd, des_fwd)
        axis_norm = float(np.linalg.norm(axis))
        if axis_norm > 1e-8:
            ang = math.acos(dot)
            q_unswing = _axis_angle_to_quat_xyzw((axis / axis_norm) * ang)
            q_level = _quat_mul_xyzw(q_unswing, cur_quat_xyzw)
        else:
            q_level = cur_quat_xyzw

    rmat_level = _quat_xyzw_to_rotmat(q_level)
    h_up = np.array([rmat_level[0, 0], rmat_level[1, 0], 0.0], dtype=np.float64)
    hu_norm = float(np.linalg.norm(h_up))
    if hu_norm > 1e-6:
        h_up = h_up / hu_norm
        h_right = np.cross(h_up, world_z)
    else:
        h_up = np.array([1.0, 0.0, 0.0], dtype=np.float64)
        h_right = np.array([0.0, -1.0, 0.0], dtype=np.float64)

    pos_world = (-px) * h_up + py * h_right + pz * world_z
    rot_world = (-rx) * h_up + (-ry) * h_right + rz * world_z
    return pos_world, rot_world


def _compute_level_axis_angle(cur_quat_xyzw: np.ndarray, max_step_rad: float) -> tuple[np.ndarray, bool]:
    """Compute shortest-arc rotation aligning gripper pointing axis (+Z local) straight down (-Z world), preserving Yaw."""
    rmat = _quat_xyzw_to_rotmat(cur_quat_xyzw)
    cur_fwd = rmat[:, 2]
    des_fwd = np.array([0.0, 0.0, -1.0], dtype=np.float64)
    dot = float(np.clip(np.dot(cur_fwd, des_fwd), -1.0, 1.0))
    ang = math.acos(dot)
    if ang < 0.015:
        return np.zeros(3, dtype=np.float64), True
    axis = np.cross(cur_fwd, des_fwd)
    axis_norm = float(np.linalg.norm(axis))
    if axis_norm < 1e-6:
        axis = rmat[:, 1]
        axis_norm = float(np.linalg.norm(axis))
        if axis_norm < 1e-6:
            axis = np.array([1.0, 0.0, 0.0], dtype=np.float64)
        else:
            axis = axis / axis_norm
    else:
        axis = axis / axis_norm
    step_ang = min(ang, max_step_rad)
    return axis * step_ang, False


def _texture_mean_rgb(model, mat_id: int):
    try:
        tex_id = int(model.mat_texid[mat_id])
        if tex_id < 0:
            return None
        adr = int(model.tex_adr[tex_id])
        h = int(model.tex_height[tex_id])
        w = int(model.tex_width[tex_id])
        n = h * w * 3
        if n <= 0:
            return None
        pixels = np.asarray(model.tex_rgb[adr : adr + n], dtype=np.float32).reshape(-1, 3)
        mean = pixels.mean(axis=0) / 255.0
        return [float(mean[0]), float(mean[1]), float(mean[2])]
    except Exception:
        return None


def _encode_jpeg(arr: np.ndarray, size: int | None = None, quality: int = 88) -> str:
    img = Image.fromarray(np.asarray(arr, dtype=np.uint8)[::-1]).convert("RGB")
    if size and (img.width != size or img.height != size):
        img = img.resize((size, size), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _parse_bddl_to_spec(bddl_text: str, env) -> dict:
    """Convert a loaded LIBERO BDDL + live env into an editable Studio spec."""
    pm = re.search(r"\(define\s+\(problem\s+(\w+)\)", bddl_text)
    problem_name = pm.group(1) if pm else "LIBERO_Tabletop_Manipulation"
    arena = ARENA_BY_PROBLEM.get(problem_name.lower(), ARENA_BY_ID["tabletop"])

    lm = re.search(r"\(:language\s+([^)]*)\)", bddl_text)
    instruction = " ".join(lm.group(1).split()) if lm else ""

    inst_types: dict[str, tuple[str, str]] = {}
    fm = re.search(r"\(:fixtures(.*?)\)\s*\(:objects", bddl_text, re.S)
    if fm:
        for line in fm.group(1).splitlines():
            if "-" in line:
                left, right = line.split("-", 1)
                t = right.strip()
                for inst in left.split():
                    if inst.strip() != arena["workspace_name"]:
                        inst_types[inst.strip()] = (t, "fixture")
    om = re.search(r"\(:objects(.*?)\)\s*\(:obj_of_interest", bddl_text, re.S)
    if om:
        for line in om.group(1).splitlines():
            if "-" in line:
                left, right = line.split("-", 1)
                t = right.strip()
                for inst in left.split():
                    inst_types[inst.strip()] = (t, "object")

    m = env.sim.model
    d = env.sim.data
    items = []
    for name, (otype, kind) in inst_types.items():
        body_id = _find_item_body_id(m, name)
        x, y, z, yaw = 0.0, 0.0, arena["table_offset"][2], 0.0
        if body_id >= 0:
            pos = d.body_xpos[body_id]
            quat = d.body_xquat[body_id]
            x, y, z = float(pos[0]), float(pos[1]), float(pos[2])
            yaw = quat_wxyz_to_yaw(quat)
        items.append({
            "name": name,
            "type": otype,
            "kind": kind,
            "x": round(x, 4),
            "y": round(y, 4),
            "z": round(z, 4),
            "yaw": round(yaw, 4),
        })

    goals = []
    for g in env.env.parsed_problem.get("goal_state", []):
        if isinstance(g, (list, tuple)) and len(g) == 3:
            pred = g[0].capitalize()
            if pred in ("On", "In"):
                goals.append({"predicate": pred, "obj": g[1], "target": g[2]})

    return {
        "arena_id": arena["id"],
        "instruction": instruction,
        "items": items,
        "goals": goals,
    }


def _find_item_body_id(model, item_name: str) -> int:
    for candidate in (f"{item_name}_main", item_name, f"{item_name}_root"):
        try:
            bid = model.body_name2id(candidate)
            if bid >= 0:
                return int(bid)
        except Exception:
            pass
    prefix = item_name + "_"
    for bid in range(model.nbody):
        bname = model.body_id2name(bid) or ""
        if bname == item_name or bname.startswith(prefix):
            return int(bid)
    return -1


class StudioEngine:
    """Single-threaded MuJoCo/LIBERO engine wrapper (keeps OSMesa context thread-safe)."""

    def __init__(self):
        self.env = None
        self._public_env_cache: OrderedDict[str, object] = OrderedDict()
        self.mode = "idle"
        self.play_mode = False
        self.play_snapshot = None
        self.current_spec = None
        self.current_bddl_text = ""
        self.current_meta = {}
        self.saved_states: list[np.ndarray] = []
        self.step_count = 0
        self.last_obs = None
        self._tmp_bddl = Path(tempfile.gettempdir()) / "libero_scene_studio_custom.bddl"
        self._task_queue: queue.Queue = queue.Queue()

        # Real-time 20Hz teleop & SSE stream state
        self._teleop_lock = threading.Lock()
        self._sse_clients: list[queue.Queue] = []
        self.teleop_target_pos: np.ndarray | None = None
        self.teleop_target_quat: np.ndarray | None = None
        self.teleop_input: dict = {
            "pos": [0.0, 0.0, 0.0],
            "rot": [0.0, 0.0, 0.0],
            "shift": False,
            "speed_scale": 1.0,
            "control_frame": "world",
            "level_eef": False,
            "gripper": -1.0,
            "wait": False,
            "cam_size": 256,
            "driver_mode": False,
            "updated_at": 0.0,
        }
        self.teleop_gripper_remaining = 0
        self.teleop_settle_remaining = 0
        self.teleop_was_moving = False
        self.teleop_is_running = False
        self.teleop_cam_tick = 0
        self._next_tick_at = 0.0

        # Episode trace, pause-checkpoint undo/redo stacks & per-target attainment tracking
        self.play_epoch = 0
        self.play_trace: list[dict] = []
        self.play_undo_stack: list[dict] = []
        self.play_redo_stack: list[dict] = []
        self.play_goal_since: list[int | None] = []
        self.play_all_success_step: int | None = None
        self.play_cached_goal_status: dict | None = None
        self.play_started_wall = 0.0

        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()

    def _wake_worker(self):
        self._task_queue.put(None)

    def register_sse_client(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=4)
        with self._teleop_lock:
            self._sse_clients.append(q)
        return q

    def unregister_sse_client(self, q: queue.Queue):
        with self._teleop_lock:
            if q in self._sse_clients:
                self._sse_clients.remove(q)

    def _flush_sse_queues(self):
        with self._teleop_lock:
            clients = list(self._sse_clients)
        for q in clients:
            while True:
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    def _broadcast_sse(self, payload: dict):
        data_str = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self._teleop_lock:
            clients = list(self._sse_clients)
        for q in clients:
            try:
                q.put_nowait(data_str)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(data_str)
                except queue.Full:
                    pass

    def update_teleop_input(self, data: dict) -> dict:
        pos_raw = data.get("pos") or [0.0, 0.0, 0.0]
        rot_raw = data.get("rot") or [0.0, 0.0, 0.0]
        pos = [float(max(-1.0, min(1.0, v))) for v in pos_raw[:3]]
        rot = [float(max(-1.0, min(1.0, v))) for v in rot_raw[:3]]
        while len(pos) < 3:
            pos.append(0.0)
        while len(rot) < 3:
            rot.append(0.0)
        new_gripper = 1.0 if float(data.get("gripper", -1.0)) > 0.0 else -1.0
        shift_flag = bool(data.get("shift", False))
        if "speed_scale" in data and data["speed_scale"] is not None:
            speed_scale = float(max(0.05, min(1.0, float(data["speed_scale"]))))
        else:
            speed_scale = TELEOP_SHIFT_SCALE if shift_flag else 1.0
        raw_frame = str(data.get("control_frame", "world"))
        control_frame = raw_frame if raw_frame in ("world", "wrist_horiz", "wrist_3d", "wrist_cockpit") else "world"
        level_eef = bool(data.get("level_eef", False))
        req_epoch = data.get("epoch")
        now = time.monotonic()
        with self._teleop_lock:
            if req_epoch is not None and int(req_epoch) < self.play_epoch:
                return {"ok": True, "stale": True, "play_epoch": self.play_epoch}
            prev_gripper = self.teleop_input["gripper"]
            self.teleop_input["pos"] = pos
            self.teleop_input["rot"] = rot
            self.teleop_input["shift"] = shift_flag
            self.teleop_input["speed_scale"] = speed_scale
            self.teleop_input["control_frame"] = control_frame
            self.teleop_input["level_eef"] = level_eef
            self.teleop_input["gripper"] = new_gripper
            self.teleop_input["wait"] = bool(data.get("wait", False))
            if "cam_size" in data:
                self.teleop_input["cam_size"] = max(128, min(int(data["cam_size"]), 512))
            if "driver_mode" in data:
                self.teleop_input["driver_mode"] = bool(data["driver_mode"])
            self.teleop_input["updated_at"] = now
            if new_gripper != prev_gripper and self.play_mode:
                self.teleop_gripper_remaining = TELEOP_GRIPPER_STEPS
        self._wake_worker()
        return {"ok": True, "play_epoch": self.play_epoch}

    def _clear_teleop_input(self):
        with self._teleop_lock:
            self.teleop_input["pos"] = [0.0, 0.0, 0.0]
            self.teleop_input["rot"] = [0.0, 0.0, 0.0]
            self.teleop_input["shift"] = False
            self.teleop_input["speed_scale"] = 1.0
            self.teleop_input["control_frame"] = "world"
            self.teleop_input["level_eef"] = False
            self.teleop_input["gripper"] = -1.0
            self.teleop_input["wait"] = False
            self.teleop_input["updated_at"] = 0.0
            self.teleop_gripper_remaining = 0
        self.teleop_settle_remaining = 0
        self.teleop_was_moving = False
        self.teleop_is_running = False
        self.teleop_cam_tick = 0

    def _snapshot_teleop_input(self) -> tuple[dict, int]:
        now = time.monotonic()
        with self._teleop_lock:
            inp = dict(self.teleop_input)
            inp["pos"] = list(inp["pos"])
            inp["rot"] = list(inp["rot"])
            grip_rem = self.teleop_gripper_remaining
        if inp["updated_at"] <= 0.0 or (now - inp["updated_at"]) > TELEOP_DEADMAN_SEC:
            inp["pos"] = [0.0, 0.0, 0.0]
            inp["rot"] = [0.0, 0.0, 0.0]
            inp["wait"] = False
            inp["level_eef"] = False
        return inp, grip_rem

    def _consume_gripper_step(self) -> int:
        with self._teleop_lock:
            if self.teleop_gripper_remaining > 0:
                self.teleop_gripper_remaining -= 1
            return self.teleop_gripper_remaining

    def _execute_task(self, item):
        if item is None:
            return
        fn, args, kwargs, reply_q = item
        try:
            res = fn(*args, **kwargs)
            reply_q.put((True, res))
        except BaseException as exc:
            traceback.print_exc()
            reply_q.put((False, str(exc)))

    def _loop(self):
        while True:
            # Always prioritize pending RPC commands before advancing teleop ticks
            while True:
                try:
                    item = self._task_queue.get_nowait()
                except queue.Empty:
                    break
                self._execute_task(item)

            if self.play_mode and self.env is not None:
                inp, grip_rem = self._snapshot_teleop_input()
                has_motion = (
                    any(abs(v) > 1e-6 for v in inp["pos"])
                    or any(abs(v) > 1e-6 for v in inp["rot"])
                    or bool(inp.get("level_eef", False))
                )
                has_wait = bool(inp["wait"])
                active = has_motion or has_wait or grip_rem > 0 or self.teleop_settle_remaining > 0

                if active:
                    now = time.monotonic()
                    if not self.teleop_is_running:
                        self.teleop_is_running = True
                        self._next_tick_at = now
                    wait_s = self._next_tick_at - now
                    if wait_s > 0.001:
                        try:
                            item = self._task_queue.get(timeout=wait_s)
                            self._execute_task(item)
                            continue
                        except queue.Empty:
                            pass
                    try:
                        self._teleop_tick_once()
                    except BaseException:
                        traceback.print_exc()
                        self.teleop_settle_remaining = 0
                        with self._teleop_lock:
                            self.teleop_gripper_remaining = 0
                        self.teleop_is_running = False
                    self._next_tick_at = max(time.monotonic(), self._next_tick_at + TELEOP_DT)
                    continue
                elif self.teleop_is_running:
                    self.teleop_is_running = False
                    self.teleop_was_moving = False
                    try:
                        self._teleop_broadcast_paused(inp)
                    except BaseException:
                        traceback.print_exc()

            # Idle / paused (input-gated): sleep until next RPC or keyboard input
            item = self._task_queue.get()
            self._execute_task(item)

    def call(self, fn, *args, **kwargs):
        reply_q: queue.Queue = queue.Queue(maxsize=1)
        self._task_queue.put((fn, args, kwargs, reply_q))
        ok, payload = reply_q.get()
        if not ok:
            raise RuntimeError(payload)
        return payload

    def _reset_play_context(self):
        self.play_mode = False
        self.play_snapshot = None
        self._clear_teleop_input()
        self.play_trace = []
        self.play_undo_stack = []
        self.play_redo_stack = []
        self.play_goal_since = []
        self.play_all_success_step = None
        self.play_cached_goal_status = None

    def _close_env(self, cache_public: bool = False):
        self._reset_play_context()
        if self.env is not None:
            scene_id = self.current_meta.get("scene_id") if self.mode == "public" else None
            if cache_public and scene_id:
                previous = self._public_env_cache.pop(scene_id, None)
                if previous is not None and previous is not self.env:
                    try:
                        previous.close()
                    except Exception:
                        pass
                self._public_env_cache[scene_id] = self.env
                self._public_env_cache.move_to_end(scene_id)
                while len(self._public_env_cache) > 1:
                    _, evicted = self._public_env_cache.popitem(last=False)
                    try:
                        evicted.close()
                    except Exception:
                        pass
            else:
                try:
                    self.env.close()
                except Exception:
                    pass
            self.env = None
        self.last_obs = None

    def _is_scene_settled(self) -> bool:
        """Check whether free-joint objects and EEF are physically calm enough to pause stepping."""
        if self.env is None or self.last_obs is None:
            return True
        m = self.env.sim.model
        d = self.env.sim.data
        max_obj_vel = 0.0
        for j in range(m.njnt):
            if int(m.jnt_type[j]) == 0:  # free joint (movable scene object)
                vadr = int(m.jnt_dofadr[j])
                lin_v = float(np.linalg.norm(d.qvel[vadr : vadr + 3]))
                ang_v = float(np.linalg.norm(d.qvel[vadr + 3 : vadr + 6]))
                max_obj_vel = max(max_obj_vel, lin_v, ang_v * 0.1)
        if max_obj_vel > 0.018:
            return False
        if self.teleop_target_pos is not None:
            cur_pos = np.asarray(self.last_obs["robot0_eef_pos"], dtype=np.float64)
            if float(np.linalg.norm(self.teleop_target_pos - cur_pos)) > 0.005:
                return False
        if self.teleop_target_quat is not None:
            cur_quat = np.asarray(self.last_obs["robot0_eef_quat"], dtype=np.float64)
            if float(np.linalg.norm(_rot_err_xyzw(self.teleop_target_quat, cur_quat))) > 0.035:
                return False
        return True

    def _capture_full_sim_snapshot(self) -> dict:
        """Capture bitwise-exact full MuJoCo MjData copy (~195 KB) + OSC controller + gripper + Observable clock."""
        mj_data = copy.copy(self.env.sim.data._data)

        r = self.env.env.robots[0]
        c = r.controller
        obs_state = {}
        for k, ob in getattr(self.env.env, "_observables", {}).items():
            if not ob.is_enabled():
                continue
            val = ob._current_observed_value
            obs_state[k] = (
                float(ob._time_since_last_sample),
                bool(ob._sampled),
                float(ob._current_delay),
                val.copy() if isinstance(val, np.ndarray) else copy.deepcopy(val),
            )
        ctrl_state = {}
        for k, v in vars(c).items():
            if k == "sim":
                continue
            ctrl_state[k] = v.copy() if isinstance(v, np.ndarray) else copy.deepcopy(v)
        g_act = getattr(r.gripper, "current_action", None)
        proprio = {}
        if self.last_obs is not None:
            for k in ("robot0_eef_pos", "robot0_eef_quat", "robot0_gripper_qpos", "robot0_joint_pos"):
                if k in self.last_obs:
                    v = self.last_obs[k]
                    proprio[k] = v.copy() if isinstance(v, np.ndarray) else copy.deepcopy(v)
        return {
            "mj_data": mj_data,
            "gripper_action": g_act.copy() if isinstance(g_act, np.ndarray) else copy.deepcopy(g_act),
            "ctrl_state": ctrl_state,
            "env_timestep": int(self.env.env.timestep),
            "env_cur_time": float(self.env.env.cur_time),
            "obs_state": obs_state,
            "proprio": proprio,
        }

    def _restore_full_sim_snapshot(self, snap: dict) -> dict:
        """Bitwise-exact restore via native MuJoCo MjData copy (preserves all kinematics, cameras, qM, qfrc_bias, contacts & warmstart)."""
        self.env.sim.data._data = copy.copy(snap["mj_data"])

        r = self.env.env.robots[0]
        c = r.controller
        if snap["gripper_action"] is not None:
            ga = snap["gripper_action"]
            r.gripper.current_action = ga.copy() if isinstance(ga, np.ndarray) else copy.deepcopy(ga)
        for k, v in snap["ctrl_state"].items():
            setattr(c, k, v.copy() if isinstance(v, np.ndarray) else copy.deepcopy(v))
        self.env.env.timestep = snap["env_timestep"]
        self.env.env.cur_time = snap["env_cur_time"]
        for k, (ts, samp, dly, val) in snap["obs_state"].items():
            ob = self.env.env._observables.get(k)
            if ob is not None:
                ob._time_since_last_sample = ts
                ob._sampled = samp
                ob._current_delay = dly
                ob._current_observed_value = val.copy() if isinstance(val, np.ndarray) else copy.deepcopy(val)
        if snap["proprio"]:
            return {k: (v.copy() if isinstance(v, np.ndarray) else copy.deepcopy(v)) for k, v in snap["proprio"].items()}
        return self.env.env._get_observations()

    def _current_play_goal_status(self) -> dict:
        if self.play_cached_goal_status is not None:
            goal_status = copy.deepcopy(self.play_cached_goal_status)
        else:
            goal_status = self._eval_goals()
        for idx, g in enumerate(goal_status.get("goals") or []):
            if idx < len(self.play_goal_since):
                g["attainment_step"] = self.play_goal_since[idx]
        goal_status["all_attainment_step"] = self.play_all_success_step
        return goal_status

    def _capture_play_checkpoint(self) -> dict:
        with self._teleop_lock:
            g = float(self.teleop_input["gripper"])
        return {
            "full_snap": self._capture_full_sim_snapshot(),
            "step_count": int(self.step_count),
            "gripper": g,
            "play_goal_since": list(self.play_goal_since),
            "play_all_success_step": self.play_all_success_step,
            "goal_status": self._current_play_goal_status(),
        }

    def _push_play_checkpoint_if_changed(self):
        if self.env is None or not self.play_mode:
            return
        if not self.play_undo_stack or self.step_count > self.play_undo_stack[-1]["step_count"]:
            self.play_undo_stack.append(self._capture_play_checkpoint())
            if len(self.play_undo_stack) > TELEOP_MAX_UNDO + 1:
                # Keep checkpoint 0 (initial state) and drop oldest intermediate checkpoint
                self.play_undo_stack.pop(1)

    def _play_history_summary(self) -> dict:
        undo_count = max(0, len(self.play_undo_stack) - 1)
        if self.play_undo_stack and self.step_count > self.play_undo_stack[-1]["step_count"]:
            undo_count += 1
        return {
            "undo_count": undo_count,
            "redo_count": len(self.play_redo_stack),
        }

    def _reset_play_tracking(self):
        n_goals = len(self.env.env.parsed_problem.get("goal_state", [])) if self.env is not None else 0
        self.play_trace = []
        self.play_undo_stack = []
        self.play_redo_stack = []
        self.play_goal_since = [None] * n_goals
        self.play_all_success_step = None
        self.play_cached_goal_status = None
        self.play_started_wall = time.monotonic()
        self.step_count = 0
        if self.last_obs is not None:
            self.teleop_target_pos = np.asarray(self.last_obs["robot0_eef_pos"], dtype=np.float64).copy()
            self.teleop_target_quat = np.asarray(self.last_obs["robot0_eef_quat"], dtype=np.float64).copy()
        if self.env is not None:
            self.play_undo_stack.append(self._capture_play_checkpoint())

    def _update_goal_tracking(self, goal_status: dict) -> dict:
        goals = goal_status.get("goals") or []
        if len(self.play_goal_since) != len(goals):
            self.play_goal_since = [None] * len(goals)
        for idx, g in enumerate(goals):
            if not g["satisfied"]:
                self.play_goal_since[idx] = None
            elif self.play_goal_since[idx] is None:
                self.play_goal_since[idx] = self.step_count
            g["attainment_step"] = self.play_goal_since[idx]
        if goal_status.get("has_goals") and goal_status.get("success"):
            if self.play_all_success_step is None:
                self.play_all_success_step = self.step_count
        else:
            self.play_all_success_step = None
        goal_status["all_attainment_step"] = self.play_all_success_step
        return goal_status

    def _play_stats_summary(self) -> dict:
        shared_ref = (
            int(self.play_all_success_step)
            if self.play_all_success_step is not None and self.play_all_success_step > 0
            else int(self.step_count)
        )
        if shared_ref > 0:
            count = len(self.play_goal_since) if self.play_goal_since else 1
            ref_rec = [shared_ref] * count
        else:
            ref_rec = []
        return {
            "total_steps": int(self.step_count),
            "active_sim_seconds": round(self.step_count * TELEOP_DT, 2),
            "all_goals_satisfied": bool(self.play_all_success_step is not None),
            "all_goals_attainment_step": self.play_all_success_step,
            "per_target_attainment_steps": list(self.play_goal_since),
            "recommended_reference_steps": ref_rec,
        }

    def _teleop_broadcast_paused(self, inp: dict):
        if self.env is None or not self.play_mode:
            return
        self._push_play_checkpoint_if_changed()
        cam_size = 128 if inp.get("driver_mode") else int(inp.get("cam_size", 256))
        goal_status = self._current_play_goal_status()
        frame = {
            "type": "tick",
            "play_mode": True,
            "play_epoch": self.play_epoch,
            "teleop_state": "paused",
            "step_count": self.step_count,
            "bodies": self._build_body_poses(),
            "goal_status": goal_status,
            "play_stats": self._play_stats_summary(),
            "play_history": self._play_history_summary(),
            "cameras": self._render_cameras(size=cam_size, shadows=False),
        }
        if self.last_obs is not None:
            frame["robot"] = {
                "eef_pos": [round(float(v), 4) for v in self.last_obs["robot0_eef_pos"]],
                "gripper_qpos": [round(float(v), 4) for v in self.last_obs["robot0_gripper_qpos"]],
            }
        self._broadcast_sse(frame)

    def _teleop_tick_once(self):
        if self.env is None or not self.play_mode:
            return
        loop_t0 = time.perf_counter()
        inp, grip_rem = self._snapshot_teleop_input()
        has_axis_motion = any(abs(v) > 1e-6 for v in inp["pos"]) or any(abs(v) > 1e-6 for v in inp["rot"])
        want_level = bool(inp.get("level_eef", False))
        has_motion = has_axis_motion or want_level
        has_wait = bool(inp["wait"])

        # Auto-settle tail early exit: if no input and scene is already calm, stop without burning extra steps
        if not has_motion and not has_wait and grip_rem <= 0 and self.teleop_settle_remaining > 0:
            if not self.teleop_was_moving and self._is_scene_settled():
                self.teleop_settle_remaining = 0
                return

        if self.last_obs is None:
            self.last_obs = self.env.env._get_observations()
        cur_pos = np.asarray(self.last_obs["robot0_eef_pos"], dtype=np.float64)
        cur_quat = np.asarray(self.last_obs["robot0_eef_quat"], dtype=np.float64)
        cur_grip = np.asarray(self.last_obs["robot0_gripper_qpos"], dtype=np.float64)

        if self.teleop_target_pos is None or self.teleop_target_quat is None:
            self.teleop_target_pos = cur_pos.copy()
            self.teleop_target_quat = cur_quat.copy()

        level_done = False
        gripper_finished = False

        # Closed-loop persistent virtual setpoint using ONLY public eef_pos & eef_quat
        if has_motion:
            scale = float(inp.get("speed_scale", TELEOP_SHIFT_SCALE if inp["shift"] else 1.0))
            scale = max(0.05, min(1.0, scale))
            pos_raw = np.asarray(inp["pos"], dtype=np.float64)
            rot_raw = np.asarray(inp["rot"], dtype=np.float64)
            control_frame = str(inp.get("control_frame", "world"))
            pos_world, rot_world = _transform_teleop_motion(pos_raw, rot_raw, cur_quat, control_frame)

            if want_level and not any(abs(v) > 1e-6 for v in inp["rot"]):
                level_aa, level_done = _compute_level_axis_angle(
                    self.teleop_target_quat, TELEOP_W_MAX * max(0.35, scale) * TELEOP_DT
                )
                dq = _axis_angle_to_quat_xyzw(level_aa)
            else:
                dq = _axis_angle_to_quat_xyzw(rot_world * (TELEOP_W_MAX * scale * TELEOP_DT))

            self.teleop_target_pos = self.teleop_target_pos + pos_world * (TELEOP_V_MAX * scale * TELEOP_DT)
            self.teleop_target_quat = _quat_mul_xyzw(dq, self.teleop_target_quat)
            self.teleop_target_quat /= max(float(np.linalg.norm(self.teleop_target_quat)), 1e-8)

            # Anti-windup clamp against contact/workspace limits (tightens dynamically with speed_scale)
            lead_scale = max(0.18, scale)
            max_lead_pos = TELEOP_MAX_LEAD_POS * lead_scale
            max_lead_rot = TELEOP_MAX_LEAD_ROT * lead_scale
            diff = self.teleop_target_pos - cur_pos
            d_norm = float(np.linalg.norm(diff))
            if d_norm > max_lead_pos:
                self.teleop_target_pos = cur_pos + diff * (max_lead_pos / d_norm)
            r_lead = _rot_err_xyzw(self.teleop_target_quat, cur_quat)
            r_norm = float(np.linalg.norm(r_lead))
            if r_norm > max_lead_rot:
                dq_clamped = _axis_angle_to_quat_xyzw(r_lead * (max_lead_rot / r_norm))
                self.teleop_target_quat = _quat_mul_xyzw(dq_clamped, cur_quat)
                self.teleop_target_quat /= max(float(np.linalg.norm(self.teleop_target_quat)), 1e-8)

            self.teleop_was_moving = True
            self.teleop_settle_remaining = TELEOP_SETTLE_MAX_STEPS
            teleop_state = "moving"
        else:
            if self.teleop_was_moving:
                # Crisp brake: lock setpoint to current EEF pose when keys are released
                self.teleop_target_pos = cur_pos.copy()
                self.teleop_target_quat = cur_quat.copy()
                self.teleop_was_moving = False
            if grip_rem > 0:
                rem_after = self._consume_gripper_step()
                if rem_after == 0:
                    gripper_finished = True
                    self.teleop_settle_remaining = TELEOP_SETTLE_MAX_STEPS
                teleop_state = "gripper"
            elif has_wait:
                teleop_state = "wait"
            else:
                self.teleop_settle_remaining = max(0, self.teleop_settle_remaining - 1)
                teleop_state = "settling"

        p_err = self.teleop_target_pos - cur_pos
        r_err = _rot_err_xyzw(self.teleop_target_quat, cur_quat)
        cmd = [
            float(np.clip(p_err[0] / TELEOP_KP_POS, -1.0, 1.0)),
            float(np.clip(p_err[1] / TELEOP_KP_POS, -1.0, 1.0)),
            float(np.clip(p_err[2] / TELEOP_KP_POS, -1.0, 1.0)),
            float(np.clip(r_err[0] / TELEOP_KP_ROT, -1.0, 1.0)),
            float(np.clip(r_err[1] / TELEOP_KP_ROT, -1.0, 1.0)),
            float(np.clip(r_err[2] / TELEOP_KP_ROT, -1.0, 1.0)),
            float(inp["gripper"]),
        ]

        sim_t0 = time.perf_counter()
        obs, _, _, _ = self.env.step(cmd)
        sim_ms = (time.perf_counter() - sim_t0) * 1000.0
        self.last_obs = obs
        self.step_count += 1
        self.play_cached_goal_status = None
        if self.play_redo_stack:
            self.play_redo_stack.clear()

        goal_status = self._update_goal_tracking(self._eval_goals())
        step_rec = {
            "step": int(self.step_count),
            "action": cmd,
            "valid": True,
            "success": bool(goal_status.get("success", False)),
            "frame_before": int(self.step_count - 1),
            "frame_after": int(self.step_count),
            "targets": [
                {
                    "target": idx + 1,
                    "predicate": g["predicate"],
                    "args": g["args"],
                    "completed": bool(g["satisfied"]),
                    "attainment_step": g.get("attainment_step"),
                }
                for idx, g in enumerate(goal_status.get("goals") or [])
            ],
            "eef_position_before": [float(v) for v in cur_pos],
            "eef_quaternion_before": [float(v) for v in cur_quat],
            "gripper_position_before": [float(v) for v in cur_grip],
            "eef_position": [float(v) for v in obs["robot0_eef_pos"]],
            "eef_quaternion": [float(v) for v in obs["robot0_eef_quat"]],
            "gripper_position": [float(v) for v in obs["robot0_gripper_qpos"]],
            "policy_ms": 0.0,
            "simulation_ms": round(sim_ms, 3),
            "controller_ms": round(max(0.0, (time.perf_counter() - loop_t0) * 1000.0 - sim_ms), 3),
        }
        self.play_trace.append(step_rec)

        self.teleop_cam_tick += 1
        driver_mode = bool(inp.get("driver_mode", False))
        cam_size = 128 if driver_mode else int(inp.get("cam_size", 256))
        want_cam = driver_mode or (self.teleop_cam_tick % TELEOP_CAM_STRIDE_3D == 0)
        cameras = self._render_cameras(size=cam_size, shadows=False) if want_cam else None

        gq_after = obs["robot0_gripper_qpos"]
        gripper_width_m = float(abs(gq_after[0]) + abs(gq_after[1]))
        frame = {
            "type": "tick",
            "play_mode": True,
            "play_epoch": self.play_epoch,
            "teleop_state": teleop_state,
            "step_count": self.step_count,
            "bodies": self._build_body_poses(),
            "robot": {
                "eef_pos": [round(float(v), 4) for v in obs["robot0_eef_pos"]],
                "gripper_qpos": [round(float(v), 4) for v in gq_after],
            },
            "haptics": {
                "gripper_finished": bool(gripper_finished),
                "gripper_cmd": float(inp["gripper"]),
                "gripper_width_m": round(gripper_width_m, 4),
                "level_done": bool(level_done),
            },
            "goal_status": goal_status,
            "play_stats": self._play_stats_summary(),
            "play_history": self._play_history_summary(),
            "sim_ms": round(sim_ms, 1),
        }
        if cameras is not None:
            frame["cameras"] = cameras
        self._broadcast_sse(frame)

    def _configure_renderer(self, shadows: bool = False, size: int = 512):
        # Match official libero_runner.py: keep XML light_castshadow intact and disable
        # OSMesa shadow-map pass (which causes severe white blowout on multi-light arenas like Kitchen).
        renderer = self.env.sim._render_context_offscreen
        renderer.scn.flags[mujoco.mjtRndFlag.mjRND_SHADOW] = 0
        renderer.scn.flags[mujoco.mjtRndFlag.mjRND_REFLECTION] = 0
        self.env.sim.model.vis.quality.offsamples = 0
        renderer.update_offscreen_size(size, size)

    def _load_public_scenes_list(self) -> list[dict]:
        p = WORKSPACE_DIR / "practice-scenes.json"
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
        return []

    def _build_body_poses(self) -> dict[str, list[float]]:
        m = self.env.sim.model
        d = self.env.sim.data
        poses = {}
        for bid in range(m.nbody):
            pos = d.body_xpos[bid]
            quat = d.body_xquat[bid]
            poses[str(bid)] = [
                round(float(pos[0]), 5),
                round(float(pos[1]), 5),
                round(float(pos[2]), 5),
                round(float(quat[0]), 5),
                round(float(quat[1]), 5),
                round(float(quat[2]), 5),
                round(float(quat[3]), 5),
            ]
        return poses

    def _descendant_body_ids(self, model, root_bid: int) -> list[int]:
        if root_bid < 0:
            return []
        result = [root_bid]
        parents = {root_bid}
        changed = True
        while changed:
            changed = False
            for bid in range(1, model.nbody):
                if bid not in parents and int(model.body_parentid[bid]) in parents:
                    parents.add(bid)
                    result.append(bid)
                    changed = True
        return result

    def _detect_containing_region(self, obj_name: str, obj_pos: np.ndarray, obj_bid: int = -1) -> str | None:
        """Detect if a free-joint object currently sits on a surface site or inside a container/drawer site."""
        m = self.env.sim.model
        d = self.env.sim.data
        core = getattr(self.env, "env", None)
        obj_states = getattr(core, "object_states_dict", None) if core is not None else None
        z_bounds = _body_world_z_bounds(m, d, obj_bid) if obj_bid >= 0 else None
        obj_z_min = z_bounds[0] if z_bounds is not None else None

        best_site: str | None = None
        best_key: tuple[int, float] | None = None

        spec_items = (self.current_spec or {}).get("items", [])
        for it in spec_items:
            if it["name"] == obj_name:
                continue
            for rname in ASSET_REGIONS.get(it["type"], []):
                full_site = f"{it['name']}_{rname}"
                try:
                    sid = m.site_name2id(full_site)
                except Exception:
                    continue
                if sid < 0:
                    continue
                spos = d.site_xpos[sid]
                smat = d.site_xmat[sid].reshape(3, 3)
                ssize = m.site_size[sid]

                # Prefer exact native LIBERO predicate match when available
                pred_hit = False
                if obj_states is not None and obj_name in obj_states and full_site in obj_states:
                    is_surface = rname.endswith("top_side") or rname.endswith("cook_region")
                    pred_name = "on" if is_surface else "in"
                    try:
                        pred_hit = bool(core._eval_predicate([pred_name, obj_name, full_site]))
                    except Exception:
                        pred_hit = False

                geom_hit, score = _match_site_region(spos, smat, ssize, rname, obj_pos, obj_z_min)
                if pred_hit or geom_hit:
                    # Rank native predicate matches ahead of geometry-only (hovering) matches
                    rank_score = score if math.isfinite(score) else float(np.linalg.norm(obj_pos - spos))
                    key = (0 if pred_hit else 1, rank_score)
                    if best_key is None or key < best_key:
                        best_key = key
                        best_site = full_site
        return best_site

    def _find_objects_carried_by_bodies(self, carrier_body_ids: set[int]) -> list[tuple[str, int, int]]:
        """Find free-joint objects resting inside sites of or contacting any body in carrier_body_ids."""
        m = self.env.sim.model
        d = self.env.sim.data
        carried = []
        # Collect sites attached to carrier bodies
        carrier_sites = []
        for s in range(m.nsite):
            if int(m.site_bodyid[s]) in carrier_body_ids:
                sname = m.site_id2name(s) or ""
                if not sname.endswith("default_site"):
                    carrier_sites.append((s, sname))
        # Collect bodies in direct MuJoCo contact with carrier_body_ids
        contact_bodies = set()
        for ci in range(int(d.ncon)):
            con = d.contact[ci]
            b1 = int(m.geom_bodyid[con.geom1])
            b2 = int(m.geom_bodyid[con.geom2])
            if b1 in carrier_body_ids and b2 not in carrier_body_ids:
                contact_bodies.add(b2)
            elif b2 in carrier_body_ids and b1 not in carrier_body_ids:
                contact_bodies.add(b1)

        for it in (self.current_spec or {}).get("items", []):
            if it.get("kind") == "fixture":
                continue
            bid = _find_item_body_id(m, it["name"])
            if bid < 0 or bid in carrier_body_ids:
                continue
            qadr = -1
            dofadr = -1
            for j in range(m.njnt):
                if int(m.jnt_type[j]) == 0 and int(m.jnt_bodyid[j]) == bid:
                    qadr = int(m.jnt_qposadr[j])
                    dofadr = int(m.jnt_dofadr[j])
                    break
            if qadr < 0:
                continue
            pos = d.body_xpos[bid]
            hit = bid in contact_bodies
            if not hit and carrier_sites:
                zb = _body_world_z_bounds(m, d, bid)
                obj_z_min = zb[0] if zb is not None else None
                for sid, sname in carrier_sites:
                    spos = d.site_xpos[sid]
                    smat = d.site_xmat[sid].reshape(3, 3)
                    ssize = m.site_size[sid]
                    matched, _ = _match_site_region(spos, smat, ssize, sname, pos, obj_z_min)
                    if matched:
                        hit = True
                        break
            if hit:
                carried.append((it["name"], qadr, dofadr))
        return carried

    def _sync_spec_from_sim(self):
        if not self.current_spec or self.env is None:
            return
        m = self.env.sim.model
        d = self.env.sim.data
        for it in self.current_spec.get("items", []):
            bid = _find_item_body_id(m, it["name"])
            if bid >= 0:
                pos = d.body_xpos[bid]
                quat = d.body_xquat[bid]
                it["x"] = round(float(pos[0]), 4)
                it["y"] = round(float(pos[1]), 4)
                it["z"] = round(float(pos[2]), 4)
                it["yaw"] = round(quat_wxyz_to_yaw(quat), 4)
                it["quat"] = [round(float(v), 5) for v in quat]
                it["preserve_z"] = True
        self.current_bddl_text = build_bddl(self.current_spec)

    def _extract_items_runtime(self) -> list[dict]:
        m = self.env.sim.model
        d = self.env.sim.data
        spec_items = (self.current_spec or {}).get("items", [])
        result = []
        for item in spec_items:
            name = item["name"]
            bid = _find_item_body_id(m, name)
            qadr = -1
            for j in range(m.njnt):
                if int(m.jnt_type[j]) == 0 and int(m.jnt_bodyid[j]) == bid:
                    qadr = int(m.jnt_qposadr[j])
                    break
            x, y, z, yaw = float(item.get("x", 0)), float(item.get("y", 0)), float(item.get("z", 0.9)), float(item.get("yaw", 0))
            quat_out = yaw_to_quat_wxyz(yaw)
            inside_region = None
            if bid >= 0:
                pos = d.body_xpos[bid]
                quat = d.body_xquat[bid]
                x, y, z = float(pos[0]), float(pos[1]), float(pos[2])
                yaw = quat_wxyz_to_yaw(quat)
                quat_out = [round(float(v), 5) for v in quat]
                if qadr >= 0:
                    inside_region = self._detect_containing_region(name, pos, obj_bid=bid)
            result.append({
                "name": name,
                "type": item["type"],
                "kind": item["kind"],
                "body_id": bid,
                "body_ids": self._descendant_body_ids(m, bid),
                "qadr": qadr,
                "movable": True,
                "inside_region": inside_region,
                "x": round(x, 4),
                "y": round(y, 4),
                "z": round(z, 4),
                "yaw": round(yaw, 4),
                "quat": quat_out,
                "regions": ASSET_REGIONS.get(item["type"], []),
            })
        return result

    def _extract_articulated_joints(self) -> list[dict]:
        m = self.env.sim.model
        d = self.env.sim.data
        joints = []
        for j in range(m.njnt):
            jname = m.joint_id2name(j) or ""
            jtype = int(m.jnt_type[j])
            if jtype not in (2, 3):  # slide or hinge
                continue
            if jname.startswith("robot0_") or jname.startswith("gripper0_"):
                continue
            qadr = int(m.jnt_qposadr[j])
            lo, hi = float(m.jnt_range[j][0]), float(m.jnt_range[j][1])
            if lo == 0.0 and hi == 0.0:
                lo, hi = -1.57, 1.57
            joints.append({
                "name": jname,
                "type": "slide" if jtype == 2 else "hinge",
                "qadr": qadr,
                "value": round(float(d.qpos[qadr]), 4),
                "min": round(lo, 4),
                "max": round(hi, 4),
            })
        return joints

    def _eval_goals(self) -> dict:
        core = self.env.env
        raw_goals = core.parsed_problem.get("goal_state", [])
        details = []
        for g in raw_goals:
            try:
                ok = bool(core._eval_predicate(g))
            except Exception:
                ok = False
            details.append({"predicate": g[0], "args": list(g[1:]), "satisfied": ok})
        if not details:
            return {"has_goals": False, "success": False, "goals": []}
        try:
            native_ok = bool(self.env.check_success())
        except Exception:
            native_ok = False
        all_ok = all(d["satisfied"] for d in details)
        return {"has_goals": True, "success": bool(all_ok and native_ok), "goals": details}

    def _render_cameras(self, size: int = 256, extra_cam: str | None = None, shadows: bool = False) -> dict:
        size = max(128, min(int(size), 512))
        self._configure_renderer(shadows=False, size=size)
        cams = {}
        quality = 88 if size <= 128 else 86
        for cname in ("agentview", "robot0_eye_in_hand"):
            arr = self.env.sim.render(width=size, height=size, camera_name=cname, depth=False)
            cams[cname] = _encode_jpeg(arr, quality=quality)
        if extra_cam:
            hd_size = min(max(size, 512), 768)
            self._configure_renderer(shadows=False, size=hd_size)
            arr = self.env.sim.render(width=hd_size, height=hd_size, camera_name=extra_cam, depth=False)
            cams["hd"] = _encode_jpeg(arr, quality=92)
        return cams

    def _extract_texture_jpeg(self, model, tex_id: int, max_dim: int = 512) -> str | None:
        try:
            adr = int(model.tex_adr[tex_id])
            h = int(model.tex_height[tex_id])
            w = int(model.tex_width[tex_id])
            ttype = int(model.tex_type[tex_id])
            n = h * w * 3
            if n <= 0:
                return None
            arr = np.asarray(model.tex_rgb[adr : adr + n], dtype=np.uint8).reshape(h, w, 3)
            # Cube/skybox textures are stored as vertical 6-face strips (h == 6*w); use first square face
            if ttype in (1, 2) and h >= w * 6:
                arr = arr[:w, :w, :]
            img = Image.fromarray(arr, mode="RGB")
            if max(img.width, img.height) > max_dim:
                img.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=86)
            return base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception:
            return None

    def _extract_full_geometry(self, cached_mesh_hashes: set[str] | None = None,
                               cached_texture_hashes: set[str] | None = None) -> dict:
        m = self.env.sim.model
        cached_mesh_hashes = cached_mesh_hashes or set()
        cached_texture_hashes = cached_texture_hashes or set()
        meshes = {}
        textures = {}
        mesh_hashes = {}
        texture_hashes = {}
        geoms = []
        used_meshes = set()
        used_textures = set()

        for g in range(m.ngeom):
            grp = int(m.geom_group[g])
            gtype = int(m.geom_type[g])
            # Group 1 = visual geoms in robosuite/LIBERO; also keep visible floor planes
            if grp != 1 and gtype != 0:
                continue
            mat_id = int(m.geom_matid[g])
            tex_id = -1
            tex_repeat = [1.0, 1.0]
            tex_uniform = False
            if mat_id >= 0:
                rgba = [round(float(v), 4) for v in m.mat_rgba[mat_id]]
                tid = int(m.mat_texid[mat_id])
                if tid >= 0:
                    tex_id = tid
                    used_textures.add(tid)
                    tex_repeat = [float(m.mat_texrepeat[mat_id][0]), float(m.mat_texrepeat[mat_id][1])]
                    tex_uniform = bool(m.mat_texuniform[mat_id])
            else:
                rgba = [round(float(v), 4) for v in m.geom_rgba[g]]
            if rgba[3] <= 0.02:
                continue

            bid = int(m.geom_bodyid[g])
            bname = m.body_id2name(bid) or ""
            gname = m.geom_id2name(g) or f"geom_{g}"
            mesh_id = int(m.geom_dataid[g]) if gtype == 7 else -1
            if mesh_id >= 0:
                used_meshes.add(mesh_id)

            geoms.append({
                "id": g,
                "name": gname,
                "body_id": bid,
                "body_name": bname,
                "type": gtype,
                "mesh_id": mesh_id,
                "tex_id": tex_id,
                "tex_repeat": tex_repeat,
                "tex_uniform": tex_uniform,
                "pos": [round(float(v), 5) for v in m.geom_pos[g]],
                "quat": [round(float(v), 5) for v in m.geom_quat[g]],
                "size": [round(float(v), 5) for v in m.geom_size[g]],
                "rgba": rgba,
            })

        for mid in sorted(used_meshes):
            v_adr = int(m.mesh_vertadr[mid])
            v_num = int(m.mesh_vertnum[mid])
            f_adr = int(m.mesh_faceadr[mid])
            f_num = int(m.mesh_facenum[mid])
            verts = np.ascontiguousarray(m.mesh_vert[v_adr : v_adr + v_num], dtype=np.float32)
            faces = np.ascontiguousarray(m.mesh_face[f_adr : f_adr + f_num], dtype=np.uint32)

            tc_adr = int(m.mesh_texcoordadr[mid]) if hasattr(m, "mesh_texcoordadr") else -1
            if tc_adr >= 0 and hasattr(m, "mesh_facetexcoord"):
                # Unindex vertices & UVs per face so UV seams render accurately in Three.js
                flat_faces = faces.reshape(-1)
                exp_verts = np.ascontiguousarray(verts[flat_faces], dtype=np.float32)
                ftc = np.asarray(m.mesh_facetexcoord[f_adr : f_adr + f_num], dtype=np.int32).reshape(-1)
                exp_uvs = np.ascontiguousarray(m.mesh_texcoord[tc_adr + ftc], dtype=np.float32)
                mesh = {
                    "indexed": False,
                    "verts_b64": base64.b64encode(exp_verts.tobytes()).decode("ascii"),
                    "uvs_b64": base64.b64encode(exp_uvs.tobytes()).decode("ascii"),
                }
            else:
                mesh = {
                    "indexed": True,
                    "verts_b64": base64.b64encode(verts.tobytes()).decode("ascii"),
                    "faces_b64": base64.b64encode(faces.tobytes()).decode("ascii"),
                }
            digest = hashlib.sha256()
            for field in ("verts_b64", "uvs_b64", "faces_b64"):
                if field in mesh:
                    digest.update(mesh[field].encode("ascii"))
            mesh_hash = digest.hexdigest()
            mesh_hashes[str(mid)] = mesh_hash
            if mesh_hash not in cached_mesh_hashes:
                meshes[str(mid)] = mesh

        for tid in sorted(used_textures):
            b64 = self._extract_texture_jpeg(m, tid, max_dim=512)
            if b64:
                texture_hash = hashlib.sha256(b64.encode("ascii")).hexdigest()
                texture_hashes[str(tid)] = texture_hash
                if texture_hash not in cached_texture_hashes:
                    textures[str(tid)] = b64

        available_cams = [m.camera_id2name(i) for i in range(m.ncam)]
        return {
            "meshes": meshes,
            "textures": textures,
            "mesh_hashes": mesh_hashes,
            "texture_hashes": texture_hashes,
            "geoms": geoms,
            "available_cameras": available_cams,
        }

    def _state_payload(self, include_geometry: bool = False, cam_size: int = 256, extra_cam: str | None = None,
                       shadows: bool = True, cached_mesh_hashes: set[str] | None = None,
                       cached_texture_hashes: set[str] | None = None) -> dict:
        arena = ARENA_BY_ID.get((self.current_spec or {}).get("arena_id", "tabletop"), ARENA_BY_ID["tabletop"])
        goal_status = self._current_play_goal_status() if self.play_mode else self._eval_goals()
        payload = {
            "mode": self.mode,
            "play_mode": self.play_mode,
            "play_epoch": self.play_epoch,
            "meta": self.current_meta,
            "spec": self.current_spec,
            "arena": arena,
            "step_count": self.step_count,
            "saved_states_count": len(self.saved_states),
            "bodies": self._build_body_poses(),
            "items": self._extract_items_runtime(),
            "joints": self._extract_articulated_joints(),
            "goal_status": goal_status,
            "play_stats": self._play_stats_summary(),
            "play_history": self._play_history_summary(),
            "cameras": self._render_cameras(size=cam_size, extra_cam=extra_cam, shadows=False),
            "bddl_preview": self.current_bddl_text,
        }
        if self.last_obs is not None:
            payload["robot"] = {
                "eef_pos": [round(float(v), 4) for v in self.last_obs["robot0_eef_pos"]],
                "gripper_qpos": [round(float(v), 4) for v in self.last_obs["robot0_gripper_qpos"]],
            }
        if include_geometry:
            payload["geometry"] = self._extract_full_geometry(cached_mesh_hashes, cached_texture_hashes)
        return payload

    # --- Public operations (run inside worker thread) ---

    def op_load_public(self, scene_id: str, init_state_id: int | None = None, shadows: bool = True,
                       include_geometry: bool = True, cached_geometry_key: str | None = None) -> dict:
        import torch
        from libero.libero import benchmark, get_libero_path
        from libero.libero.envs import OffScreenRenderEnv

        scenes = self._load_public_scenes_list()
        scene = next((s for s in scenes if s["id"] == scene_id), None)
        if scene is None:
            raise ValueError(f"Unknown public scene: {scene_id}")
        geometry_key = f"{scene['suite']}:{scene['task_id']}"
        include_geometry = include_geometry and cached_geometry_key != geometry_key

        same_active_scene = (
            self.env is not None
            and self.mode == "public"
            and self.current_meta.get("scene_id") == scene_id
        )
        cached_env = self._public_env_cache.pop(scene_id, None) if not same_active_scene else None
        if same_active_scene:
            env = self.env
            self._reset_play_context()
        else:
            self._close_env(cache_public=True)
            env = cached_env
        suite = benchmark.get_benchmark_dict()[scene["suite"]](task_order_index=0)
        task = suite.get_task(scene["task_id"])
        bddl_path = Path(suite.get_task_bddl_file_path(scene["task_id"]))
        bddl_text = bddl_path.read_text(encoding="utf-8")
        if env is None:
            env = OffScreenRenderEnv(
                bddl_file_name=str(bddl_path),
                camera_heights=128,
                camera_widths=128,
                horizon=scene.get("max_steps", 600) + 50,
                ignore_done=True,
                control_freq=20,
            )
        try:
            env.seed(scene.get("seed", 42))
            _disable_camera_observables(env)
            env.reset()

            states_file = Path(get_libero_path("init_states")) / task.problem_folder / task.init_states_file
            states = torch.load(states_file, map_location="cpu", weights_only=False)
            idx = scene["init_state_id"] if init_state_id is None else int(init_state_id)
            idx = max(0, min(idx, len(states) - 1))
            obs = env.set_init_state(states[idx])
            for _ in range(10):
                obs, _, _, _ = env.step([0, 0, 0, 0, 0, 0, -1])
        except BaseException:
            try:
                env.close()
            except Exception:
                pass
            if self.env is env:
                self.env = None
                self.last_obs = None
            raise

        self.env = env
        self.last_obs = obs
        self.mode = "public"
        self.step_count = 0
        self.current_bddl_text = bddl_text
        self.current_spec = _parse_bddl_to_spec(bddl_text, env)
        self.current_meta = {
            "scene_id": scene["id"],
            "label": scene["label"],
            "suite": scene["suite"],
            "task_id": scene["task_id"],
            "task_name": scene["task_name"],
            "instruction": task.language,
            "init_state_id": idx,
            "num_init_states": len(states),
            "max_steps": scene.get("max_steps", 600),
            "reference_steps": scene.get("scoring", {}).get("reference_steps", [300]),
        }
        self.saved_states = [self.env.sim.get_state().flatten().copy()]
        payload = self._state_payload(include_geometry=include_geometry, cam_size=256, shadows=shadows)
        payload["geometry_key"] = geometry_key
        payload["geometry_included"] = include_geometry
        return payload

    def op_build_custom(self, spec: dict, settle_steps: int = 25, shadows: bool = True,
                        cached_mesh_hashes: list[str] | None = None,
                        cached_texture_hashes: list[str] | None = None,
                        include_geometry: bool = True) -> dict:
        from libero.libero.envs import OffScreenRenderEnv

        bddl_text = build_bddl(spec)
        self._tmp_bddl.write_text(bddl_text, encoding="utf-8")
        self._close_env(cache_public=True)

        env = OffScreenRenderEnv(
            bddl_file_name=str(self._tmp_bddl),
            camera_heights=128,
            camera_widths=128,
            horizon=2000,
            ignore_done=True,
            control_freq=20,
        )
        env.seed(int(spec.get("seed", 101)))
        _disable_camera_observables(env)
        obs = env.reset()

        # Apply exact XY/Z/Yaw (and full quaternion when saved) to both free-joint objects and static fixtures
        m = env.sim.model
        d = env.sim.data
        for item in spec.get("items", []):
            bid = _find_item_body_id(m, item["name"])
            if bid < 0:
                continue
            free_found = False
            for j in range(m.njnt):
                if int(m.jnt_type[j]) == 0 and int(m.jnt_bodyid[j]) == bid:
                    qadr = int(m.jnt_qposadr[j])
                    d.qpos[qadr] = float(item.get("x", d.qpos[qadr]))
                    d.qpos[qadr + 1] = float(item.get("y", d.qpos[qadr + 1]))
                    if (item.get("preserve_z") or "quat" in item) and "z" in item:
                        d.qpos[qadr + 2] = float(item["z"])
                    if isinstance(item.get("quat"), list) and len(item["quat"]) == 4:
                        d.qpos[qadr + 3 : qadr + 7] = [float(v) for v in item["quat"]]
                    # Note: when no saved `quat` is present (e.g. newly added object), preserve
                    # env.reset()'s native upright + yaw-rotated quaternion instead of overwriting
                    # with pure-Z yaw (which would tip HOPE cans/bottles sideways).
                    free_found = True
                    break
            if not free_found and int(m.body_parentid[bid]) == 0:
                m.body_pos[bid][0] = float(item.get("x", m.body_pos[bid][0]))
                m.body_pos[bid][1] = float(item.get("y", m.body_pos[bid][1]))
                if item.get("preserve_z") and "z" in item:
                    m.body_pos[bid][2] = float(item["z"])
                if isinstance(item.get("quat"), list) and len(item["quat"]) == 4:
                    q_arr = np.asarray([float(v) for v in item["quat"]], dtype=np.float64)
                    q_norm = float(np.linalg.norm(q_arr))
                    m.body_quat[bid] = (q_arr / q_norm).tolist() if q_norm > 1e-8 else yaw_to_quat_wxyz(float(item.get("yaw", 0.0)))
                else:
                    m.body_quat[bid] = yaw_to_quat_wxyz(float(item.get("yaw", 0.0)))
        env.sim.forward()

        # Apply any requested articulated joint values
        for jname, jval in (spec.get("joint_overrides") or {}).items():
            try:
                jid = m.joint_name2id(jname)
                qadr = int(m.jnt_qposadr[jid])
                d.qpos[qadr] = float(jval)
            except Exception:
                pass
        env.sim.forward()

        for _ in range(max(0, int(settle_steps))):
            obs, _, _, _ = env.step([0, 0, 0, 0, 0, 0, -1])

        self.env = env
        self.last_obs = obs
        self.mode = "custom"
        self.step_count = 0
        self.current_bddl_text = bddl_text
        # Refresh spec coordinates from settled MuJoCo positions
        refreshed = dict(spec)
        refreshed_items = []
        for item in spec.get("items", []):
            it = dict(item)
            bid = _find_item_body_id(m, item["name"])
            if bid >= 0:
                pos = d.body_xpos[bid]
                quat = d.body_xquat[bid]
                it["x"] = round(float(pos[0]), 4)
                it["y"] = round(float(pos[1]), 4)
                it["z"] = round(float(pos[2]), 4)
                it["yaw"] = round(quat_wxyz_to_yaw(quat), 4)
                it["quat"] = [round(float(v), 5) for v in quat]
            refreshed_items.append(it)
        refreshed["items"] = refreshed_items
        self.current_spec = refreshed
        self.current_meta = {
            "label": spec.get("label", "Custom Scene"),
            "instruction": spec.get("instruction", ""),
            "task_name": normalize_task_name(spec.get("instruction", "")),
        }
        self.saved_states = [self.env.sim.get_state().flatten().copy()]
        return self._state_payload(
            include_geometry=include_geometry,
            cam_size=256,
            shadows=shadows,
            cached_mesh_hashes=set(cached_mesh_hashes or []),
            cached_texture_hashes=set(cached_texture_hashes or []),
        )

    def op_set_item_pose(self, name: str, x: float, y: float, z: float | None, yaw: float, shadows: bool = False, quat: list[float] | None = None) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        m = self.env.sim.model
        d = self.env.sim.data
        target_quat = yaw_to_quat_wxyz(yaw)
        if isinstance(quat, list) and len(quat) == 4:
            q_arr = np.asarray([float(v) for v in quat], dtype=np.float64)
            q_norm = float(np.linalg.norm(q_arr))
            if np.isfinite(q_arr).all() and q_norm > 1e-8:
                target_quat = (q_arr / q_norm).tolist()
        bid = _find_item_body_id(m, name)
        moved_live = False
        if bid >= 0:
            for j in range(m.njnt):
                if int(m.jnt_type[j]) == 0 and int(m.jnt_bodyid[j]) == bid:
                    qadr = int(m.jnt_qposadr[j])
                    d.qpos[qadr] = float(x)
                    d.qpos[qadr + 1] = float(y)
                    if z is not None:
                        d.qpos[qadr + 2] = float(z)
                    d.qpos[qadr + 3 : qadr + 7] = target_quat
                    # Zero velocities so object does not fly away
                    vadr = int(m.jnt_dofadr[j])
                    d.qvel[vadr : vadr + 6] = 0.0
                    self.env.sim.forward()
                    moved_live = True
                    break
            if not moved_live and int(m.body_parentid[bid]) == 0:
                # Move static fixture root body directly in MuJoCo AND carry objects sitting inside/on it!
                carrier_ids = set(self._descendant_body_ids(m, bid))
                carried = self._find_objects_carried_by_bodies(carrier_ids)
                old_pos = d.body_xpos[bid].copy()
                old_mat = d.body_xmat[bid].reshape(3, 3).copy()
                m.body_pos[bid][0] = float(x)
                m.body_pos[bid][1] = float(y)
                if z is not None:
                    m.body_pos[bid][2] = float(z)
                m.body_quat[bid] = target_quat
                self.env.sim.forward()
                new_pos = d.body_xpos[bid].copy()
                new_mat = d.body_xmat[bid].reshape(3, 3).copy()
                rot_delta = new_mat @ old_mat.T
                for _cname, c_qadr, c_dof in carried:
                    c_old = d.qpos[c_qadr : c_qadr + 3].copy()
                    c_new = new_pos + rot_delta @ (c_old - old_pos)
                    d.qpos[c_qadr : c_qadr + 3] = c_new
                    # Rotate carried object around world Z while preserving its upright/roll/pitch tilt
                    dyaw = math.atan2(rot_delta[1, 0], rot_delta[0, 0])
                    d.qpos[c_qadr + 3 : c_qadr + 7] = _quat_mul_wxyz(
                        yaw_to_quat_wxyz(dyaw),
                        d.qpos[c_qadr + 3 : c_qadr + 7],
                    )
                    d.qvel[c_dof : c_dof + 6] = 0.0
                if carried:
                    self.env.sim.forward()
                moved_live = True
        self._sync_spec_from_sim()

        payload = self._state_payload(include_geometry=False, cam_size=256, shadows=shadows)
        payload["moved_live"] = moved_live
        payload["needs_rebuild"] = not moved_live
        return payload

    def op_set_joint(self, joint_name: str, value: float, shadows: bool = False) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        m = self.env.sim.model
        d = self.env.sim.data
        jid = m.joint_name2id(joint_name)
        qadr = int(m.jnt_qposadr[jid])
        vadr = int(m.jnt_dofadr[jid])
        j_body = int(m.jnt_bodyid[jid])
        # Detect free-joint objects resting inside/on this moving drawer/door BEFORE moving it
        carrier_ids = set(self._descendant_body_ids(m, j_body))
        carried = self._find_objects_carried_by_bodies(carrier_ids) if int(m.jnt_type[jid]) == 2 else []
        before_pos = d.body_xpos[j_body].copy()

        d.qpos[qadr] = float(value)
        d.qvel[vadr] = 0.0
        self.env.sim.forward()

        if carried:
            delta = d.body_xpos[j_body] - before_pos
            for _cname, c_qadr, c_dof in carried:
                d.qpos[c_qadr : c_qadr + 3] += delta
                d.qvel[c_dof : c_dof + 6] = 0.0
            self.env.sim.forward()
        self._sync_spec_from_sim()
        payload = self._state_payload(include_geometry=False, cam_size=256, shadows=shadows)
        payload["carried_objects"] = [c[0] for c in carried]
        return payload

    def op_update_goals(self, instruction: str | None, goals: list[dict] | None) -> dict:
        """Live-sync instruction & goal_state into both current_spec and the running LIBERO env."""
        if self.env is None or self.current_spec is None:
            raise RuntimeError("No active scene")
        if instruction is not None:
            self.current_spec["instruction"] = str(instruction)
            self.current_meta["instruction"] = str(instruction)
            self.current_meta["task_name"] = normalize_task_name(str(instruction))
        if goals is not None:
            cleaned = []
            live_goal_state = []
            for g in goals:
                pred = str(g.get("predicate", "On")).capitalize()
                if pred not in ("On", "In"):
                    continue
                obj = str(g.get("obj", "")).strip()
                tgt = str(g.get("target", "")).strip()
                if obj and tgt:
                    cleaned.append({"predicate": pred, "obj": obj, "target": tgt})
                    live_goal_state.append([pred.lower(), obj, tgt])
            self.current_spec["goals"] = cleaned
            self.env.env.parsed_problem["goal_state"] = live_goal_state
        self.current_bddl_text = build_bddl(self.current_spec)
        return {
            "spec": self.current_spec,
            "goal_status": self._eval_goals(),
            "bddl_preview": self.current_bddl_text,
        }

    def op_place_in_region(self, item_name: str, target_site: str, settle_steps: int = 20) -> dict:
        """Snap a free-joint object neatly inside a drawer/container/surface site and settle it."""
        if self.env is None:
            raise RuntimeError("No active scene")
        m = self.env.sim.model
        d = self.env.sim.data
        bid = _find_item_body_id(m, item_name)
        if bid < 0:
            raise ValueError(f"Unknown item: {item_name}")
        qadr = -1
        dofadr = -1
        for j in range(m.njnt):
            if int(m.jnt_type[j]) == 0 and int(m.jnt_bodyid[j]) == bid:
                qadr = int(m.jnt_qposadr[j])
                dofadr = int(m.jnt_dofadr[j])
                break
        if qadr < 0:
            raise ValueError("只能将可抓取物体 (Object) 放入抽屉或容器")

        # Measure object vertical extent in its CURRENT orientation so we preserve upright pose
        # and avoid clipping into the target surface/floor.
        obj_bounds = _body_world_z_bounds(m, d, bid)
        cur_z = float(d.body_xpos[bid][2])
        z_bottom_off = max(0.0, cur_z - obj_bounds[0]) if obj_bounds is not None else 0.04
        z_top_off = max(0.0, obj_bounds[1] - cur_z) if obj_bounds is not None else 0.04

        # Resolve target site (or target body if placing directly on an object like plate_1)
        try:
            sid = m.site_name2id(target_site)
        except Exception:
            sid = -1
        if sid >= 0:
            spos = d.site_xpos[sid].copy()
            smat = d.site_xmat[sid].reshape(3, 3)
            ssize = m.site_size[sid]
            site_world_half_z = float(np.sum(np.abs(smat[2, :]) * ssize[:3]))
            is_surface = (
                target_site.endswith("top_side")
                or target_site.endswith("cook_region")
                or site_world_half_z <= 0.01
            )
            if is_surface:
                surface_z = float(spos[2]) + site_world_half_z
                z_place = surface_z + z_bottom_off + 0.006
            else:
                floor_z = float(spos[2]) - site_world_half_z
                ceil_z = float(spos[2]) + site_world_half_z
                z_place = floor_z + z_bottom_off + 0.006
                obj_height = z_bottom_off + z_top_off
                site_height = ceil_z - floor_z
                if obj_height < site_height and (z_place + z_top_off) > ceil_z - 0.002:
                    z_place = ceil_z - z_top_off - 0.002
            d.qpos[qadr : qadr + 3] = [float(spos[0]), float(spos[1]), float(z_place)]
            # Preserve existing object orientation (do NOT overwrite with pure-Z yaw, which tips
            # upright LIBERO/HOPE objects like alphabet_soup, milk, ketchup sideways).
        else:
            tbid = _find_item_body_id(m, target_site)
            if tbid < 0:
                raise ValueError(f"Unknown target region or item: {target_site}")
            tpos = d.body_xpos[tbid].copy()
            t_bounds = _body_world_z_bounds(m, d, tbid)
            if t_bounds is not None:
                z_place = float(t_bounds[1]) + z_bottom_off + 0.008
            else:
                z_place = float(tpos[2]) + max(0.05, z_bottom_off + 0.01)
            d.qpos[qadr : qadr + 3] = [float(tpos[0]), float(tpos[1]), float(z_place)]
        d.qvel[dofadr : dofadr + 6] = 0.0
        self.env.sim.forward()
        for _ in range(max(5, min(int(settle_steps), 60))):
            self.last_obs, _, _, _ = self.env.step([0, 0, 0, 0, 0, 0, -1])
        self._sync_spec_from_sim()
        return self._state_payload(include_geometry=False, cam_size=256, shadows=False)

    def op_settle(self, steps: int = 30, shadows: bool = True) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        for _ in range(max(1, min(int(steps), 200))):
            self.last_obs, _, _, _ = self.env.step([0, 0, 0, 0, 0, 0, -1])
        # Sync settled coordinates back to spec
        if self.current_spec:
            m = self.env.sim.model
            d = self.env.sim.data
            for it in self.current_spec.get("items", []):
                bid = _find_item_body_id(m, it["name"])
                if bid >= 0:
                    pos = d.body_xpos[bid]
                    quat = d.body_xquat[bid]
                    it["x"] = round(float(pos[0]), 4)
                    it["y"] = round(float(pos[1]), 4)
                    it["z"] = round(float(pos[2]), 4)
                    it["yaw"] = round(quat_wxyz_to_yaw(quat), 4)
                    it["quat"] = [round(float(v), 5) for v in quat]
            self.current_bddl_text = build_bddl(self.current_spec)
        return self._state_payload(include_geometry=False, cam_size=256, shadows=shadows)

    def op_step(self, action: list[float], repeat: int = 4, shadows: bool = False, cam_size: int = 256) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        act = [float(max(-1.0, min(1.0, v))) for v in action]
        if len(act) != 7:
            raise ValueError("Action must be 7 floats")

        # Closed-loop decoupled teleop using ONLY native 7D OSC_POSE actions (same as robot_skills.py):
        # Prevents robosuite OSC.set_goal() stale goal_ori carryover and locks untouched position/orientation axes.
        is_gripper_only = all(abs(v) < 1e-6 for v in act[:6])
        n_steps = max(1, min(int(repeat), 25)) if is_gripper_only else max(6, min(int(repeat) * 2, 16))
        if self.last_obs is None:
            self.last_obs, _, _, _ = self.env.step([0, 0, 0, 0, 0, 0, act[6]])
            self.step_count += 1

        t_pos = np.asarray(self.last_obs["robot0_eef_pos"], dtype=np.float64) + np.array(act[:3], dtype=np.float64) * 0.055
        dq = _axis_angle_to_quat_xyzw(np.array(act[3:6], dtype=np.float64) * 0.42)
        t_quat = _quat_mul_xyzw(dq, np.asarray(self.last_obs["robot0_eef_quat"], dtype=np.float64))
        t_quat /= max(float(np.linalg.norm(t_quat)), 1e-8)

        for _ in range(n_steps):
            p_err = t_pos - np.asarray(self.last_obs["robot0_eef_pos"], dtype=np.float64)
            r_err = _rot_err_xyzw(t_quat, np.asarray(self.last_obs["robot0_eef_quat"], dtype=np.float64))
            cmd = [
                float(np.clip(p_err[0] / 0.04, -1.0, 1.0)),
                float(np.clip(p_err[1] / 0.04, -1.0, 1.0)),
                float(np.clip(p_err[2] / 0.04, -1.0, 1.0)),
                float(np.clip(r_err[0] / 0.35, -1.0, 1.0)),
                float(np.clip(r_err[1] / 0.35, -1.0, 1.0)),
                float(np.clip(r_err[2] / 0.35, -1.0, 1.0)),
                act[6],
            ]
            self.last_obs, _, _, _ = self.env.step(cmd)
            self.step_count += 1
        return self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=shadows)

    def op_render_camera(self, camera_name: str, size: int = 640, shadows: bool = True) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        size = max(128, min(int(size), 768))
        self._configure_renderer(shadows=shadows, size=size)
        arr = self.env.sim.render(width=size, height=size, camera_name=camera_name, depth=False)
        return {
            "camera_name": camera_name,
            "size": size,
            "image_jpeg_base64": _encode_jpeg(arr, quality=92),
        }

    def op_refresh_cameras(self, size: int = 256, shadows: bool = True) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        return {"cameras": self._render_cameras(size=size, shadows=shadows)}

    def op_preview_asset(self, asset_type: str, kind: str = "object", default_yaw: float = 0.0) -> dict:
        """Render and cache a clean studio preview of a single LIBERO asset with real MuJoCo textures."""
        from libero.libero.envs import OffScreenRenderEnv

        cache_dir = Path(tempfile.gettempdir()) / "libero_asset_previews"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"{asset_type}.json"
        if cache_file.is_file():
            return json.loads(cache_file.read_text(encoding="utf-8"))

        spec = {
            "arena_id": "tabletop",
            "instruction": f"inspect {asset_type}",
            "items": [
                {
                    "name": f"{asset_type}_1",
                    "type": asset_type,
                    "kind": kind,
                    "x": 0.0,
                    "y": 0.0,
                    "z": 0.92,
                    "yaw": float(default_yaw),
                }
            ],
            "goals": [],
        }
        tmp_path = cache_dir / f"preview_{asset_type}.bddl"
        tmp_path.write_text(build_bddl(spec), encoding="utf-8")

        preview_env = OffScreenRenderEnv(
            bddl_file_name=str(tmp_path),
            camera_heights=128,
            camera_widths=128,
            horizon=40,
            ignore_done=True,
            control_freq=20,
        )
        try:
            preview_env.seed(42)
            preview_env.reset()
            _disable_camera_observables(preview_env)
            for _ in range(15):
                preview_env.step([0, 0, 0, 0, 0, 0, -1])
            renderer = preview_env.sim._render_context_offscreen
            renderer.scn.flags[mujoco.mjtRndFlag.mjRND_SHADOW] = 0
            renderer.scn.flags[mujoco.mjtRndFlag.mjRND_REFLECTION] = 0
            preview_env.sim.model.vis.quality.offsamples = 0
            renderer.update_offscreen_size(448, 448)

            front = preview_env.sim.render(width=448, height=448, camera_name="frontview", depth=False)
            agent = preview_env.sim.render(width=448, height=448, camera_name="agentview", depth=False)
            result = {
                "asset_type": asset_type,
                "kind": kind,
                "regions": ASSET_REGIONS.get(asset_type, []),
                "front_jpeg_base64": _encode_jpeg(front, quality=90),
                "agent_jpeg_base64": _encode_jpeg(agent, quality=90),
            }
            cache_file.write_text(json.dumps(result), encoding="utf-8")
            return result
        finally:
            preview_env.close()

    def _restore_env_to_snapshot(self, snapshot: np.ndarray):
        # Preserve any live-edited static fixture poses & goal_state across env.reset()
        saved_body_pos = self.env.sim.model.body_pos.copy()
        saved_body_quat = self.env.sim.model.body_quat.copy()
        saved_goals = list(self.env.env.parsed_problem.get("goal_state", []))
        self.env.reset()
        _disable_camera_observables(self.env)
        if self.env.sim.model.body_pos.shape == saved_body_pos.shape:
            self.env.sim.model.body_pos[:] = saved_body_pos
            self.env.sim.model.body_quat[:] = saved_body_quat
        if saved_goals:
            self.env.env.parsed_problem["goal_state"] = saved_goals
        # Clear solver warmstart accelerations left over from env.reset()'s
        # randomized placement so set_init_state() -> sim.forward() is strictly
        # bit-deterministic across repeated resets (play start / reset / save_replay).
        self.env.sim.data.qacc_warmstart[:] = 0.0
        obs = self.env.set_init_state(snapshot)
        return obs

    def op_play_start(self, cam_size: int = 256) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        with self._teleop_lock:
            self.play_epoch += 1
        self._clear_teleop_input()
        self._flush_sse_queues()
        self.play_snapshot = self.env.sim.get_state().flatten().copy()
        self.last_obs = self._restore_env_to_snapshot(self.play_snapshot)
        self.play_mode = True
        self._reset_play_tracking()
        return self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=False)

    def _restore_play_snapshot(self):
        if self.env is None or self.play_snapshot is None:
            raise RuntimeError("No play snapshot to restore")
        with self._teleop_lock:
            self.play_epoch += 1
        self._clear_teleop_input()
        self._flush_sse_queues()
        self.last_obs = self._restore_env_to_snapshot(self.play_snapshot)
        self._reset_play_tracking()

    def op_play_reset(self, cam_size: int = 256) -> dict:
        self._restore_play_snapshot()
        return self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=False)

    def op_play_stop(self, cam_size: int = 256) -> dict:
        self._clear_teleop_input()
        if self.play_snapshot is not None and self.env is not None:
            self._restore_play_snapshot()
        self.play_mode = False
        self.play_snapshot = None
        self.play_undo_stack = []
        self.play_redo_stack = []
        self.play_cached_goal_status = None
        return self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=False)

    def _apply_play_checkpoint(self, cp: dict):
        """Instantly restore exact MuJoCo, controller, gripper, Observable phase, and goal tracking to a checkpoint."""
        with self._teleop_lock:
            self.play_epoch += 1
            self.teleop_input["pos"] = [0.0, 0.0, 0.0]
            self.teleop_input["rot"] = [0.0, 0.0, 0.0]
            self.teleop_input["wait"] = False
            self.teleop_input["level_eef"] = False
            self.teleop_input["gripper"] = float(cp["gripper"])
            self.teleop_gripper_remaining = 0
        self.teleop_settle_remaining = 0
        self.teleop_was_moving = False
        self.teleop_is_running = False
        self._flush_sse_queues()

        obs = self._restore_full_sim_snapshot(cp["full_snap"])
        self.last_obs = obs
        self.step_count = int(cp["step_count"])
        self.play_goal_since = list(cp["play_goal_since"])
        self.play_all_success_step = cp["play_all_success_step"]
        self.play_cached_goal_status = copy.deepcopy(cp.get("goal_status"))
        self.teleop_target_pos = np.asarray(obs["robot0_eef_pos"], dtype=np.float64).copy()
        self.teleop_target_quat = np.asarray(obs["robot0_eef_quat"], dtype=np.float64).copy()

    def op_play_undo(self, cam_size: int = 256) -> dict:
        if self.env is None or not self.play_mode or not self.play_undo_stack:
            return {"noop": True, "reason": "not_in_play_mode", "play_history": self._play_history_summary()}
        inp, _ = self._snapshot_teleop_input()
        if any(abs(v) > 1e-6 for v in inp["pos"]) or any(abs(v) > 1e-6 for v in inp["rot"]) or inp["wait"] or inp.get("level_eef"):
            return {"noop": True, "reason": "moving", "play_history": self._play_history_summary()}

        if self.step_count > self.play_undo_stack[-1]["step_count"]:
            # User hit Undo right after releasing keys (during settle tail before pause checkpoint pushed)
            cur_cp = self._capture_play_checkpoint()
            target_cp = self.play_undo_stack[-1]
            cur_cp["trace_slice"] = self.play_trace[target_cp["step_count"] :]
            self.play_redo_stack.append(cur_cp)
            self.play_trace = self.play_trace[: target_cp["step_count"]]
        else:
            if len(self.play_undo_stack) <= 1:
                return {"noop": True, "reason": "empty", "play_history": self._play_history_summary()}
            cur_cp = self.play_undo_stack.pop()
            target_cp = self.play_undo_stack[-1]
            cur_cp["trace_slice"] = self.play_trace[target_cp["step_count"] : cur_cp["step_count"]]
            self.play_redo_stack.append(cur_cp)
            self.play_trace = self.play_trace[: target_cp["step_count"]]

        self._apply_play_checkpoint(target_cp)
        payload = self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=False)
        payload["gripper_closed"] = bool(target_cp["gripper"] > 0.0)
        payload["noop"] = False
        return payload

    def op_play_redo(self, cam_size: int = 256) -> dict:
        if self.env is None or not self.play_mode:
            return {"noop": True, "reason": "not_in_play_mode", "play_history": self._play_history_summary()}
        inp, _ = self._snapshot_teleop_input()
        if any(abs(v) > 1e-6 for v in inp["pos"]) or any(abs(v) > 1e-6 for v in inp["rot"]) or inp["wait"] or inp.get("level_eef"):
            return {"noop": True, "reason": "moving", "play_history": self._play_history_summary()}
        if not self.play_redo_stack:
            return {"noop": True, "reason": "empty", "play_history": self._play_history_summary()}

        next_cp = self.play_redo_stack.pop()
        trace_slice = next_cp.pop("trace_slice", [])
        if trace_slice:
            self.play_trace.extend(trace_slice)
        self.play_undo_stack.append(next_cp)

        self._apply_play_checkpoint(next_cp)
        payload = self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=False)
        payload["gripper_closed"] = bool(next_cp["gripper"] > 0.0)
        payload["noop"] = False
        return payload

    def op_save_replay(self, params: dict | None = None) -> dict:
        """Deterministically re-render the executed play_trace into official-compatible JSONL + metadata + watermarked MP4."""
        if self.env is None or not self.play_mode or self.play_snapshot is None:
            raise RuntimeError("请先在试玩模式中完成操作后再保存回放")
        if not self.play_trace:
            raise RuntimeError("当前尚无已执行的步数，无法保存空回放")

        params = params or {}
        # Pause any live motion while exporting
        with self._teleop_lock:
            self.teleop_input["pos"] = [0.0, 0.0, 0.0]
            self.teleop_input["rot"] = [0.0, 0.0, 0.0]
            self.teleop_input["wait"] = False
            self.teleop_input["level_eef"] = False
            self.teleop_gripper_remaining = 0
        self.teleop_settle_remaining = 0
        self.teleop_is_running = False

        REPLAYS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        raw_id = (
            params.get("project_id")
            or self.current_meta.get("scene_id")
            or self.current_meta.get("task_name")
            or "scene"
        )
        safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(raw_id)).strip("_")[:48] or "scene"
        total_steps = len(self.play_trace)
        folder_name = f"{ts}_{safe_id}_steps{total_steps}"
        out_dir = REPLAYS_DIR / folder_name
        out_dir.mkdir(parents=True, exist_ok=True)

        # Save complete live state so we can seamlessly resume play after deterministic replay rendering
        live_full = self._capture_full_sim_snapshot()
        live_goal_status = self._current_play_goal_status()
        live_obs = self.last_obs
        live_tpos = self.teleop_target_pos.copy() if self.teleop_target_pos is not None else None
        live_tquat = self.teleop_target_quat.copy() if self.teleop_target_quat is not None else None

        replay_size = 256
        replay_writer = ReplayWriter(out_dir)
        replay_writer.source = "teleop replay (256x256 side-by-side with corner step watermark; input-gated, idle pauses excluded)"
        max_eef_diff = 0.0
        replay_verified_success = False

        try:
            self._restore_env_to_snapshot(self.play_snapshot)
            self._configure_renderer(shadows=False, size=replay_size)

            def _render_pair():
                a_arr = self.env.sim.render(width=replay_size, height=replay_size, camera_name="agentview", depth=False)
                w_arr = self.env.sim.render(width=replay_size, height=replay_size, camera_name="robot0_eye_in_hand", depth=False)
                a_img = Image.fromarray(np.asarray(a_arr, dtype=np.uint8)[::-1]).convert("RGB")
                w_img = Image.fromarray(np.asarray(w_arr, dtype=np.uint8)[::-1]).convert("RGB")
                return a_img, w_img

            # Frame 0 precedes action 1 (exact alignment with evaluation_adapters/libero/replay.py)
            a0, w0 = _render_pair()
            a0_wm, w0_wm = _draw_step_watermark(a0, w0, 0, total_steps, success=False)
            replay_writer._append_views([a0_wm, w0_wm])

            # Deterministic replay + JSONL export
            jsonl_path = out_dir / "trajectory-steps.jsonl"
            with jsonl_path.open("w", encoding="utf-8") as jf:
                for rec in self.play_trace:
                    obs, _, _, _ = self.env.step(rec["action"])
                    eef_now = np.asarray(obs["robot0_eef_pos"], dtype=np.float64)
                    eef_rec = np.asarray(rec["eef_position"], dtype=np.float64)
                    max_eef_diff = max(max_eef_diff, float(np.linalg.norm(eef_now - eef_rec)))
                    ak, wk = _render_pair()
                    ak_wm, wk_wm = _draw_step_watermark(ak, wk, rec["step"], total_steps, success=bool(rec["success"]))
                    replay_writer._append_views([ak_wm, wk_wm])
                    jf.write(json.dumps(rec, ensure_ascii=False, allow_nan=False) + "\n")

            try:
                replay_verified_success = bool(self.env.check_success())
            except Exception:
                replay_verified_success = False
        finally:
            recording = replay_writer.close()
            # Always restore complete live play state so user's session stays bit-consistent
            self._restore_full_sim_snapshot(live_full)
            self.play_cached_goal_status = live_goal_status
            self.last_obs = live_obs
            self.teleop_target_pos = live_tpos
            self.teleop_target_quat = live_tquat

        recording["cameras"] = ["agentview", "robot0_eye_in_hand"]
        recording["watermark"] = True
        recording["input_gated"] = True
        (out_dir / "replay-info.json").write_text(json.dumps(recording, ensure_ascii=False, indent=2), encoding="utf-8")

        # Save initial state .npy for future deterministic direct replay / audit
        np.save(out_dir / "init_state.npy", self.play_snapshot)
        init_sha256 = hashlib.sha256(self.play_snapshot.tobytes()).hexdigest()

        stats = self._play_stats_summary()
        # Compute scoring v2 preview using official GoalScore when reference steps exist
        goal_details = self.play_trace[-1].get("targets") or []
        ref_steps_meta = self.current_meta.get("reference_steps")
        if not ref_steps_meta or len(ref_steps_meta) != len(goal_details):
            ref_steps_meta = stats["recommended_reference_steps"] or ([max(1, total_steps)] * len(goal_details))
        score_v2 = None
        targets_v2 = []
        if goal_details and ref_steps_meta and len(ref_steps_meta) == len(goal_details):
            try:
                gs = GoalScore([max(1, int(x)) for x in ref_steps_meta])
                for rec in self.play_trace:
                    t_states = [bool(t["completed"]) for t in (rec.get("targets") or [])]
                    if len(t_states) == len(ref_steps_meta):
                        gs.update(rec["step"], t_states)
                score_v2 = gs.result()
                targets_v2 = gs.targets()
                for t_out, t_meta in zip(targets_v2, goal_details):
                    t_out["predicate"] = t_meta.get("predicate")
                    t_out["args"] = t_meta.get("args")
            except Exception:
                targets_v2 = goal_details
        else:
            targets_v2 = goal_details

        wall_elapsed = round(max(0.0, time.monotonic() - self.play_started_wall), 2)
        success_matches = (not stats["all_goals_satisfied"]) or bool(replay_verified_success)
        replay_verified = bool(max_eef_diff < 5e-4 and success_matches)
        traj_payload = {
            "format": "wujie-libero-teleop-replay-v1",
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "task_name": self.current_meta.get("task_name") or normalize_task_name((self.current_spec or {}).get("instruction", "")),
            "instruction": (self.current_spec or {}).get("instruction") or self.current_meta.get("instruction", ""),
            "scene": {
                "mode": self.mode,
                "project_kind": params.get("project_kind") or self.mode,
                "project_id": params.get("project_id") or self.current_meta.get("scene_id") or safe_id,
                "label": params.get("project_label") or self.current_meta.get("label") or safe_id,
                "arena_id": (self.current_spec or {}).get("arena_id", "tabletop"),
                "init_state_id": self.current_meta.get("init_state_id"),
                "init_state_sha256": init_sha256,
            },
            "teleop_config": {
                "control_freq_hz": TELEOP_CONTROL_HZ,
                "v_max_m_s": TELEOP_V_MAX,
                "w_max_rad_s": TELEOP_W_MAX,
                "shift_scale": TELEOP_SHIFT_SCALE,
                "kp_pos": TELEOP_KP_POS,
                "kp_rot": TELEOP_KP_ROT,
                "max_lead_pos": TELEOP_MAX_LEAD_POS,
                "max_lead_rot": TELEOP_MAX_LEAD_ROT,
                "diagonal_mode": "libero-box",
                "input_gated": True,
            },
            "summary": {
                **stats,
                "wall_seconds": wall_elapsed,
                "replay_verified": replay_verified,
                "replay_verified_success": replay_verified_success,
                "replay_max_eef_diff_m": round(max_eef_diff, 7),
            },
            "status": "completed",
            "termination": "success" if stats["all_goals_satisfied"] else "manual_save",
            "execution_seconds": stats["active_sim_seconds"],
            "scoring_version": 2,
            "targets": targets_v2,
            "score": score_v2,
            "recording": recording,
            "steps": self.play_trace,
        }
        traj_tmp = out_dir / "trajectory.json.tmp"
        traj_tmp.write_text(json.dumps(traj_payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        traj_tmp.replace(out_dir / "trajectory.json")

        rel_dir = str(out_dir.relative_to(STUDIO_DIR)).replace("\\", "/")
        return {
            "saved": True,
            "replay_dir": rel_dir,
            "files": {
                "mp4": f"{rel_dir}/replay.mp4" if recording.get("available") else None,
                "jsonl": f"{rel_dir}/trajectory-steps.jsonl",
                "metadata": f"{rel_dir}/trajectory.json",
                "replay_info": f"{rel_dir}/replay-info.json",
                "init_state": f"{rel_dir}/init_state.npy",
            },
            "recording": recording,
            "summary": traj_payload["summary"],
            "targets": targets_v2,
        }

    def op_capture_state(self, clear: bool = False) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        if clear:
            self.saved_states = []
        else:
            self.saved_states.append(self.env.sim.get_state().flatten().copy())
        return {"saved_states_count": len(self.saved_states)}

    def op_export_pack(self, params: dict) -> dict:
        if self.env is None or self.current_spec is None:
            raise RuntimeError("No active scene to export")

        # Update spec with latest instruction & goals from export dialog
        spec = dict(self.current_spec)
        if params.get("instruction"):
            spec["instruction"] = params["instruction"]
        if params.get("goals") is not None:
            spec["goals"] = params["goals"]

        if len(spec.get("goals", [])) < 1:
            raise ValueError("官方 scoring.py v2 要求至少设置 1 个目标 (On / In)")

        bddl_text = build_bddl(spec)
        pack_rel = params.get("pack_dir", "custom-scene-pack").strip() or "custom-scene-pack"
        pack_dir = (WORKSPACE_DIR / pack_rel).resolve()
        if not pack_dir.is_relative_to(WORKSPACE_DIR):
            raise ValueError("pack_dir must be inside workspace")

        # Always use captured states (or current settled state if none captured yet)
        states = list(self.saved_states) if self.saved_states else [self.env.sim.get_state().flatten().copy()]
        if params.get("use_current_state_only", True):
            states = [self.env.sim.get_state().flatten().copy()]

        ref_steps = params.get("reference_steps")
        if not ref_steps:
            ref_steps = [700] * len(spec["goals"])
        if len(ref_steps) != len(spec["goals"]):
            ref_steps = [int(ref_steps[0])] * len(spec["goals"])

        exported = export_scene_pack(
            pack_dir=pack_dir,
            asset_id=params["asset_id"],
            suite=params.get("suite", "libero_spatial"),
            task_id=int(params.get("task_id", 2)),
            label=params.get("label", params["asset_id"]),
            instruction=spec["instruction"],
            bddl_text=bddl_text,
            states_list=states,
            max_steps=int(params.get("max_steps", 800)),
            reference_steps=[int(x) for x in ref_steps],
            seed=int(params.get("seed", 101)),
        )

        # Verify using official competition code!
        verification = verify_scene_pack_entry(pack_dir, exported["scene_entry"])
        return {
            "exported": exported,
            "verification": verification,
            "bddl_text": bddl_text,
        }


ENGINE = StudioEngine()

PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


def _safe_project_path(project_id: str) -> Path:
    if not isinstance(project_id, str) or not PROJECT_ID_RE.fullmatch(project_id):
        raise ValueError("无效的题目 ID（仅允许英文、数字、下划线和短横线）")
    p = (PROJECTS_DIR / f"{project_id}.json").resolve()
    if not p.is_relative_to(PROJECTS_DIR.resolve()):
        raise ValueError("Invalid project path")
    return p


def _list_custom_projects() -> list[dict]:
    items = []
    for p in PROJECTS_DIR.glob("*.json"):
        if p.name.startswith("_"):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            spec = data.get("spec") or {}
            items.append({
                "id": data.get("id", p.stem),
                "label": data.get("label", p.stem),
                "updated_at": data.get("updated_at", 0),
                "arena_id": spec.get("arena_id", "tabletop"),
                "instruction": spec.get("instruction", ""),
                "item_count": len(spec.get("items") or []),
                "goal_count": len(spec.get("goals") or []),
            })
        except Exception:
            continue
    items.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
    return items


def _save_custom_project(body: dict) -> dict:
    pid = (body.get("id") or "").strip()
    if not pid:
        pid = f"custom-{int(time.time())}"
    path = _safe_project_path(pid)
    existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    proj = {
        "id": pid,
        "label": (body.get("label") or existing.get("label") or pid).strip(),
        "updated_at": time.time(),
        "spec": body.get("spec") if body.get("spec") is not None else existing.get("spec", {}),
        "export_meta": body.get("export_meta") if body.get("export_meta") is not None else existing.get("export_meta", {}),
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(proj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return proj


def _read_custom_project(project_id: str) -> dict:
    path = _safe_project_path(project_id)
    if not path.is_file():
        raise ValueError(f"找不到原创题目: {project_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def _delete_custom_project(project_id: str) -> dict:
    path = _safe_project_path(project_id)
    if path.is_file():
        path.unlink()
    return {"deleted": project_id}


class StudioHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # Silence high-frequency teleop input logs so stderr stays clean
        if args and isinstance(args[0], str) and "/api/teleop/input" in args[0]:
            return
        sys.stderr.write(f"[studio] {self.address_string()} - {format % args}\n")

    def _handle_sse_stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        client_q = ENGINE.register_sse_client()
        try:
            hello = json.dumps({"type": "hello", "play_mode": ENGINE.play_mode, "step_count": ENGINE.step_count})
            self.wfile.write(f"data: {hello}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    msg = client_q.get(timeout=15.0)
                    self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            ENGINE.unregister_sse_client(client_q)

    def _send_json(self, data: dict, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str):
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                return self._send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            if path == "/style.css":
                return self._send_file(STATIC_DIR / "style.css", "text/css; charset=utf-8")
            if path == "/app.js":
                return self._send_file(STATIC_DIR / "app.js", "application/javascript; charset=utf-8")
            if path == "/gamepad.js":
                return self._send_file(STATIC_DIR / "gamepad.js", "application/javascript; charset=utf-8")
            if path == "/api/catalog":
                data = get_catalog()
                data["public_scenes"] = ENGINE._load_public_scenes_list()
                return self._send_json(data)
            if path == "/api/projects":
                return self._send_json({
                    "public": ENGINE._load_public_scenes_list(),
                    "custom": _list_custom_projects(),
                })
            if path == "/api/teleop/stream":
                return self._handle_sse_stream()
            if path == "/api/health":
                return self._send_json({"ok": True, "mode": ENGINE.mode})
            self.send_error(404, "Not found")
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=500)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json()
            if path == "/api/load_public":
                res = ENGINE.call(
                    ENGINE.op_load_public,
                    body["scene_id"],
                    body.get("init_state_id"),
                    bool(body.get("shadows", True)),
                    bool(body.get("include_geometry", True)),
                    body.get("cached_geometry_key"),
                )
                return self._send_json(res)
            if path == "/api/build_custom":
                res = ENGINE.call(
                    ENGINE.op_build_custom,
                    body["spec"],
                    int(body.get("settle_steps", 25)),
                    bool(body.get("shadows", True)),
                    body.get("cached_mesh_hashes"),
                    body.get("cached_texture_hashes"),
                    bool(body.get("include_geometry", True)),
                )
                return self._send_json(res)
            if path == "/api/set_item_pose":
                res = ENGINE.call(
                    ENGINE.op_set_item_pose,
                    body["name"],
                    float(body["x"]),
                    float(body["y"]),
                    float(body["z"]) if body.get("z") is not None else None,
                    float(body.get("yaw", 0.0)),
                    bool(body.get("shadows", True)),
                    body.get("quat"),
                )
                return self._send_json(res)
            if path == "/api/set_joint":
                res = ENGINE.call(
                    ENGINE.op_set_joint,
                    body["joint_name"],
                    float(body["value"]),
                    bool(body.get("shadows", False)),
                )
                return self._send_json(res)
            if path == "/api/place_in_region":
                res = ENGINE.call(
                    ENGINE.op_place_in_region,
                    body["name"],
                    body["target"],
                    int(body.get("settle_steps", 20)),
                )
                return self._send_json(res)
            if path == "/api/update_goals":
                res = ENGINE.call(
                    ENGINE.op_update_goals,
                    body.get("instruction"),
                    body.get("goals"),
                )
                return self._send_json(res)
            if path == "/api/settle":
                res = ENGINE.call(
                    ENGINE.op_settle,
                    int(body.get("steps", 30)),
                    bool(body.get("shadows", True)),
                )
                return self._send_json(res)
            if path == "/api/step":
                res = ENGINE.call(
                    ENGINE.op_step,
                    body["action"],
                    int(body.get("repeat", 3)),
                    bool(body.get("shadows", True)),
                    int(body.get("cam_size", 256)),
                )
                return self._send_json(res)
            if path == "/api/render_camera":
                res = ENGINE.call(
                    ENGINE.op_render_camera,
                    body.get("camera_name", "agentview"),
                    int(body.get("size", 640)),
                    bool(body.get("shadows", True)),
                )
                return self._send_json(res)
            if path == "/api/refresh_cameras":
                res = ENGINE.call(
                    ENGINE.op_refresh_cameras,
                    int(body.get("size", 256)),
                    bool(body.get("shadows", True)),
                )
                return self._send_json(res)
            if path == "/api/preview_asset":
                res = ENGINE.call(
                    ENGINE.op_preview_asset,
                    body["asset_type"],
                    body.get("kind", "object"),
                    float(body.get("default_yaw", 0.0)),
                )
                return self._send_json(res)
            if path == "/api/projects/save":
                proj = _save_custom_project(body)
                return self._send_json({"project": proj, "custom": _list_custom_projects()})
            if path == "/api/projects/load":
                proj = _read_custom_project(body["id"])
                res = ENGINE.call(
                    ENGINE.op_build_custom,
                    proj["spec"],
                    int(body.get("settle_steps", 20)),
                    bool(body.get("shadows", False)),
                    body.get("cached_mesh_hashes"),
                    body.get("cached_texture_hashes"),
                    bool(body.get("include_geometry", True)),
                )
                res["project"] = proj
                return self._send_json(res)
            if path == "/api/projects/delete":
                out = _delete_custom_project(body["id"])
                out["custom"] = _list_custom_projects()
                return self._send_json(out)
            if path == "/api/teleop/input":
                return self._send_json(ENGINE.update_teleop_input(body))
            if path == "/api/play/save_replay":
                res = ENGINE.call(ENGINE.op_save_replay, body)
                return self._send_json(res)
            if path == "/api/play/undo":
                res = ENGINE.call(ENGINE.op_play_undo, int(body.get("cam_size", 256)))
                return self._send_json(res)
            if path == "/api/play/redo":
                res = ENGINE.call(ENGINE.op_play_redo, int(body.get("cam_size", 256)))
                return self._send_json(res)
            if path == "/api/play/start":
                res = ENGINE.call(ENGINE.op_play_start, int(body.get("cam_size", 256)))
                return self._send_json(res)
            if path == "/api/play/reset":
                res = ENGINE.call(ENGINE.op_play_reset, int(body.get("cam_size", 256)))
                return self._send_json(res)
            if path == "/api/play/stop":
                res = ENGINE.call(ENGINE.op_play_stop, int(body.get("cam_size", 256)))
                return self._send_json(res)
            if path == "/api/capture_state":
                res = ENGINE.call(ENGINE.op_capture_state, bool(body.get("clear", False)))
                return self._send_json(res)
            if path == "/api/export_pack":
                res = ENGINE.call(ENGINE.op_export_pack, body)
                return self._send_json(res)
            self.send_error(404, "Unknown API endpoint")
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=400)


def main():
    port = int(os.environ.get("STUDIO_PORT", "8765"))
    server = ThreadingHTTPServer(("0.0.0.0", port), StudioHandler)
    print(f"LIBERO Scene Studio listening on http://127.0.0.1:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
