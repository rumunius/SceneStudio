"""Docker-side HTTP server for LIBERO Scene Studio (Interactive Inspector + Unity-style Authoring)."""
from __future__ import annotations

import base64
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import mujoco
import numpy as np
from PIL import Image

STUDIO_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = Path(os.environ.get("STUDIO_WORKSPACE", "/workspace")).resolve()
STATIC_DIR = STUDIO_DIR / "static"
PROJECTS_DIR = STUDIO_DIR / "projects"
PROJECTS_DIR.mkdir(parents=True, exist_ok=True)

if str(STUDIO_DIR) not in sys.path:
    sys.path.insert(0, str(STUDIO_DIR))
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

from bddl_builder import build_bddl, export_scene_pack, normalize_task_name, verify_scene_pack_entry
from catalog import ARENA_BY_ID, ARENA_BY_PROBLEM, ASSET_REGIONS, FIXTURE_TYPES, get_catalog


def quat_wxyz_to_yaw(q) -> float:
    w, x, y, z = float(q[0]), float(q[1]), float(q[2]), float(q[3])
    siny_cosp = 2.0 * (w * z + x * y)
    cosy_cosp = 1.0 - 2.0 * (y * y + z * z)
    return float(math.atan2(siny_cosp, cosy_cosp))


def yaw_to_quat_wxyz(yaw: float) -> list[float]:
    half = 0.5 * float(yaw)
    return [math.cos(half), 0.0, 0.0, math.sin(half)]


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
        self._worker = threading.Thread(target=self._loop, daemon=True)
        self._worker.start()

    def _loop(self):
        while True:
            fn, args, kwargs, reply_q = self._task_queue.get()
            try:
                res = fn(*args, **kwargs)
                reply_q.put((True, res))
            except BaseException as exc:
                traceback.print_exc()
                reply_q.put((False, str(exc)))

    def call(self, fn, *args, **kwargs):
        reply_q: queue.Queue = queue.Queue(maxsize=1)
        self._task_queue.put((fn, args, kwargs, reply_q))
        ok, payload = reply_q.get()
        if not ok:
            raise RuntimeError(payload)
        return payload

    def _close_env(self):
        self.play_mode = False
        self.play_snapshot = None
        if self.env is not None:
            try:
                self.env.close()
            except Exception:
                pass
            self.env = None
            self.last_obs = None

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

    def _detect_containing_region(self, obj_name: str, obj_pos: np.ndarray) -> str | None:
        """Detect if a free-joint object currently sits inside a known container/drawer site."""
        m = self.env.sim.model
        d = self.env.sim.data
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
                local = smat.T @ (obj_pos - spos)
                # Drawer/container sites are boxes in local site frame; add gentle margin
                hx = max(float(ssize[0]), 0.06) + 0.03
                hy = max(float(ssize[1]), 0.06) + 0.03
                hz = max(float(ssize[2]), 0.04) + 0.04
                if abs(local[0]) <= hx and abs(local[1]) <= hy and abs(local[2]) <= hz:
                    return full_site
        return None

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
                    carrier_sites.append(s)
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
            if not hit:
                for sid in carrier_sites:
                    spos = d.site_xpos[sid]
                    smat = d.site_xmat[sid].reshape(3, 3)
                    ssize = m.site_size[sid]
                    local = smat.T @ (pos - spos)
                    hx = max(float(ssize[0]), 0.06) + 0.04
                    hy = max(float(ssize[1]), 0.06) + 0.04
                    hz = max(float(ssize[2]), 0.04) + 0.05
                    if abs(local[0]) <= hx and abs(local[1]) <= hy and abs(local[2]) <= hz:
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
                    inside_region = self._detect_containing_region(name, pos)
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

    def _render_cameras(self, size: int = 256, extra_cam: str | None = None, shadows: bool = True) -> dict:
        size = max(128, min(int(size), 512))
        self._configure_renderer(shadows=shadows, size=max(size, 256))
        cams = {}
        quality = 90 if size <= 128 else 88
        for cname in ("agentview", "robot0_eye_in_hand"):
            arr = self.env.sim.render(width=size, height=size, camera_name=cname, depth=False)
            cams[cname] = _encode_jpeg(arr, quality=quality)
        if extra_cam:
            hd_size = min(max(size, 512), 768)
            self._configure_renderer(shadows=shadows, size=hd_size)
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

    def _extract_full_geometry(self) -> dict:
        m = self.env.sim.model
        meshes = {}
        textures = {}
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
                meshes[str(mid)] = {
                    "indexed": False,
                    "verts_b64": base64.b64encode(exp_verts.tobytes()).decode("ascii"),
                    "uvs_b64": base64.b64encode(exp_uvs.tobytes()).decode("ascii"),
                }
            else:
                meshes[str(mid)] = {
                    "indexed": True,
                    "verts_b64": base64.b64encode(verts.tobytes()).decode("ascii"),
                    "faces_b64": base64.b64encode(faces.tobytes()).decode("ascii"),
                }

        for tid in sorted(used_textures):
            b64 = self._extract_texture_jpeg(m, tid, max_dim=512)
            if b64:
                textures[str(tid)] = b64

        available_cams = [m.camera_id2name(i) for i in range(m.ncam)]
        return {
            "meshes": meshes,
            "textures": textures,
            "geoms": geoms,
            "available_cameras": available_cams,
        }

    def _state_payload(self, include_geometry: bool = False, cam_size: int = 256, extra_cam: str | None = None, shadows: bool = True) -> dict:
        arena = ARENA_BY_ID.get((self.current_spec or {}).get("arena_id", "tabletop"), ARENA_BY_ID["tabletop"])
        payload = {
            "mode": self.mode,
            "play_mode": self.play_mode,
            "meta": self.current_meta,
            "spec": self.current_spec,
            "arena": arena,
            "step_count": self.step_count,
            "saved_states_count": len(self.saved_states),
            "bodies": self._build_body_poses(),
            "items": self._extract_items_runtime(),
            "joints": self._extract_articulated_joints(),
            "goal_status": self._eval_goals(),
            "cameras": self._render_cameras(size=cam_size, extra_cam=extra_cam, shadows=shadows),
            "bddl_preview": self.current_bddl_text,
        }
        if self.last_obs is not None:
            payload["robot"] = {
                "eef_pos": [round(float(v), 4) for v in self.last_obs["robot0_eef_pos"]],
                "gripper_qpos": [round(float(v), 4) for v in self.last_obs["robot0_gripper_qpos"]],
            }
        if include_geometry:
            payload["geometry"] = self._extract_full_geometry()
        return payload

    # --- Public operations (run inside worker thread) ---

    def op_load_public(self, scene_id: str, init_state_id: int | None = None, shadows: bool = True) -> dict:
        import torch
        from libero.libero import benchmark, get_libero_path
        from libero.libero.envs import OffScreenRenderEnv

        scenes = self._load_public_scenes_list()
        scene = next((s for s in scenes if s["id"] == scene_id), None)
        if scene is None:
            raise ValueError(f"Unknown public scene: {scene_id}")

        self._close_env()
        suite = benchmark.get_benchmark_dict()[scene["suite"]](task_order_index=0)
        task = suite.get_task(scene["task_id"])
        bddl_path = Path(suite.get_task_bddl_file_path(scene["task_id"]))
        bddl_text = bddl_path.read_text(encoding="utf-8")

        env = OffScreenRenderEnv(
            bddl_file_name=str(bddl_path),
            camera_heights=128,
            camera_widths=128,
            horizon=scene.get("max_steps", 600) + 50,
            ignore_done=True,
            control_freq=20,
        )
        env.seed(scene.get("seed", 42))
        env.reset()

        states_file = Path(get_libero_path("init_states")) / task.problem_folder / task.init_states_file
        states = torch.load(states_file, map_location="cpu", weights_only=False)
        idx = scene["init_state_id"] if init_state_id is None else int(init_state_id)
        idx = max(0, min(idx, len(states) - 1))
        obs = env.set_init_state(states[idx])
        for _ in range(10):
            obs, _, _, _ = env.step([0, 0, 0, 0, 0, 0, -1])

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
        return self._state_payload(include_geometry=True, cam_size=256, extra_cam="agentview", shadows=shadows)

    def op_build_custom(self, spec: dict, settle_steps: int = 25, shadows: bool = True) -> dict:
        from libero.libero.envs import OffScreenRenderEnv

        bddl_text = build_bddl(spec)
        self._tmp_bddl.write_text(bddl_text, encoding="utf-8")
        self._close_env()

        env = OffScreenRenderEnv(
            bddl_file_name=str(self._tmp_bddl),
            camera_heights=128,
            camera_widths=128,
            horizon=2000,
            ignore_done=True,
            control_freq=20,
        )
        env.seed(int(spec.get("seed", 101)))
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
                    else:
                        d.qpos[qadr + 3 : qadr + 7] = yaw_to_quat_wxyz(float(item.get("yaw", 0.0)))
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
        return self._state_payload(include_geometry=True, cam_size=256, extra_cam="agentview", shadows=shadows)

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
                    # Rotate object yaw by same delta yaw
                    old_yaw = quat_wxyz_to_yaw(d.qpos[c_qadr + 3 : c_qadr + 7])
                    dyaw = math.atan2(rot_delta[1, 0], rot_delta[0, 0])
                    d.qpos[c_qadr + 3 : c_qadr + 7] = yaw_to_quat_wxyz(old_yaw + dyaw)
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

        # Resolve target site (or target body if placing directly on an object like plate_1)
        try:
            sid = m.site_name2id(target_site)
        except Exception:
            sid = -1
        if sid >= 0:
            spos = d.site_xpos[sid].copy()
            smat = d.site_xmat[sid].reshape(3, 3)
            site_yaw = math.atan2(float(smat[1, 0]), float(smat[0, 0]))
            z_off = 0.04 if target_site.endswith("top_side") else 0.008
            d.qpos[qadr : qadr + 3] = [float(spos[0]), float(spos[1]), float(spos[2]) + z_off]
            d.qpos[qadr + 3 : qadr + 7] = yaw_to_quat_wxyz(site_yaw)
        else:
            tbid = _find_item_body_id(m, target_site)
            if tbid < 0:
                raise ValueError(f"Unknown target region or item: {target_site}")
            tpos = d.body_xpos[tbid].copy()
            d.qpos[qadr : qadr + 3] = [float(tpos[0]), float(tpos[1]), float(tpos[2]) + 0.05]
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
        return self._state_payload(include_geometry=False, cam_size=256, extra_cam="agentview", shadows=shadows)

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

    def op_play_start(self, cam_size: int = 256) -> dict:
        if self.env is None:
            raise RuntimeError("No active scene")
        self.play_snapshot = self.env.sim.get_state().flatten().copy()
        self.play_mode = True
        self.step_count = 0
        return self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=False)

    def _restore_play_snapshot(self):
        if self.env is None or self.play_snapshot is None:
            raise RuntimeError("No play snapshot to restore")
        obs = self.env.set_init_state(self.play_snapshot)
        obs, _, _, _ = self.env.step([0, 0, 0, 0, 0, 0, -1])
        self.last_obs = obs
        self.step_count = 0

    def op_play_reset(self, cam_size: int = 256) -> dict:
        self._restore_play_snapshot()
        return self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=False)

    def op_play_stop(self, cam_size: int = 256) -> dict:
        if self.play_snapshot is not None and self.env is not None:
            self._restore_play_snapshot()
        self.play_mode = False
        self.play_snapshot = None
        return self._state_payload(include_geometry=False, cam_size=max(128, min(int(cam_size), 512)), shadows=False)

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
    def log_message(self, format, *args):
        sys.stderr.write(f"[studio] {self.address_string()} - {format % args}\n")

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
            if path == "/api/catalog":
                data = get_catalog()
                data["public_scenes"] = ENGINE._load_public_scenes_list()
                return self._send_json(data)
            if path == "/api/projects":
                return self._send_json({
                    "public": ENGINE._load_public_scenes_list(),
                    "custom": _list_custom_projects(),
                })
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
                )
                return self._send_json(res)
            if path == "/api/build_custom":
                res = ENGINE.call(
                    ENGINE.op_build_custom,
                    body["spec"],
                    int(body.get("settle_steps", 25)),
                    bool(body.get("shadows", True)),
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
                )
                res["project"] = proj
                return self._send_json(res)
            if path == "/api/projects/delete":
                out = _delete_custom_project(body["id"])
                out["custom"] = _list_custom_projects()
                return self._send_json(out)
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
