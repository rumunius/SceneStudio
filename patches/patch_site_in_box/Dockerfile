FROM streetartist/uestc-libero-controller:latest
RUN python - <<'PY'
from pathlib import Path

# 1. Patch SiteObject.in_box (exact OBB in site-local frame) and SiteObject.under (world->local uses this_mat.T)
p_site = Path("/opt/LIBERO/libero/libero/envs/objects/site_object.py")
text = p_site.read_text(encoding="utf-8")

old_in_box = """        # (TODO) Yifeng: The transformation for size is a little bit
        # hacky at the moment. Will dig deeper into it.
        total_size = np.abs(this_mat @ self.size)

        ub = this_position + total_size
        lb = this_position - total_size

        lb[2] -= 0.01
        # print(np.all(other_position > lb), np.all(other_position < ub))
        # print(lb, other_position, ub)
        return np.all(other_position > lb) and np.all(other_position < ub)"""

new_in_box = """        # Exact oriented bounding box (OBB) test in site-local frame.
        # Preserves original -0.01m world-Z lower tolerance regardless of site orientation/yaw.
        size = np.asarray(self.size, dtype=np.float64)
        local_pos = this_mat.T @ (other_position - this_position)
        z_local = this_mat.T @ np.array([0.0, 0.0, 1.0], dtype=np.float64)
        lb = -size - np.maximum(0.0, z_local) * 0.01
        ub = size + np.maximum(0.0, -z_local) * 0.01
        return bool(np.all(local_pos > lb) and np.all(local_pos < ub))"""

assert new_in_box in text or old_in_box in text, f"in_box pattern not found in {p_site}"
if old_in_box in text:
    text = text.replace(old_in_box, new_in_box, 1)

old_under = "delta_position = this_mat @ (other_position - this_position)"
new_under = "delta_position = this_mat.T @ (other_position - this_position)"
assert new_under in text or old_under in text, f"under pattern not found in {p_site}"
if old_under in text:
    text = text.replace(old_under, new_under, 1)

p_site.write_text(text, encoding="utf-8")
print(f"Patched {p_site}: SiteObject.in_box (OBB) & SiteObject.under (this_mat.T)")

# 2. Patch TargetZone.in_box with the same exact OBB test
p_tz = Path("/opt/LIBERO/libero/libero/envs/objects/target_zones.py")
tz_text = p_tz.read_text(encoding="utf-8")

old_tz_in_box = """        total_size = np.abs(this_mat @ self.size)

        ub = this_position + total_size
        lb = this_position - total_size

        lb[2] -= 0.01
        return np.all(other_position > lb) and np.all(other_position < ub)"""

new_tz_in_box = """        size = np.asarray(self.size, dtype=np.float64)
        local_pos = this_mat.T @ (other_position - this_position)
        z_local = this_mat.T @ np.array([0.0, 0.0, 1.0], dtype=np.float64)
        lb = -size - np.maximum(0.0, z_local) * 0.01
        ub = size + np.maximum(0.0, -z_local) * 0.01
        return bool(np.all(local_pos > lb) and np.all(local_pos < ub))"""

assert new_tz_in_box in tz_text or old_tz_in_box in tz_text, f"in_box pattern not found in {p_tz}"
if old_tz_in_box in tz_text:
    tz_text = tz_text.replace(old_tz_in_box, new_tz_in_box, 1)

p_tz.write_text(tz_text, encoding="utf-8")
print(f"Patched {p_tz}: TargetZone.in_box (OBB)")
PY
