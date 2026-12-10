import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { TransformControls } from 'three/addons/controls/TransformControls.js';
import {
  GAMEPAD_PRESETS,
  GAMEPAD_SHARED_ROWS,
  GAMEPAD_SPEED_STEPS,
  GamepadTeleopManager,
} from '/gamepad.js';

// Match MuJoCo Z-up coordinate system natively (zero axis swapping!)
THREE.Object3D.DEFAULT_UP.set(0, 0, 1);

const state = {
  catalog: null,
  projects: { public: [], custom: [] },
  activeProject: null, // { kind: 'public' | 'custom', id, label }
  playMode: false,
  driverModePref: false,
  driverModeActive: false,
  preDriverPixel128: false,
  preDriverKbdTeleop: true,
  dirty: false,
  undoStack: [],
  redoStack: [],
  dragBeforeSnapshot: null,
  sceneData: null,
  spec: null,
  selectedName: null,
  previewingAsset: null,
  gripperClosed: false,
  assetCategory: 'all',
  busy: false,
  stepping: false,
  teleopState: 'paused',
  playEpoch: 0,
  lastPlayRun: null,
};
let inactivePublicGeometry = null;

// --- Three.js Setup ---
const viewportEl = document.getElementById('viewport');
const labelsLayer = document.getElementById('labels-layer');

const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
renderer.setSize(viewportEl.clientWidth, viewportEl.clientHeight);
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.shadowMap.enabled = false;
viewportEl.appendChild(renderer.domElement);

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x11151e);

const camera = new THREE.PerspectiveCamera(45, viewportEl.clientWidth / viewportEl.clientHeight, 0.02, 50);
camera.up.set(0, 0, 1);
camera.position.set(1.15, -0.85, 1.55);

const orbit = new OrbitControls(camera, renderer.domElement);
orbit.enableDamping = true;
orbit.dampingFactor = 0.08;
orbit.target.set(0, 0, 0.9);

const transform = new TransformControls(camera, renderer.domElement);
transform.setSpace('world');
transform.setSize(0.85);
const transformHelper = typeof transform.getHelper === 'function' ? transform.getHelper() : transform;
scene.add(transformHelper);

let dragAnchorStartInv = null;
let dragBodyStarts = null;

transform.addEventListener('dragging-changed', (ev) => {
  orbit.enabled = !ev.value;
  if (ev.value && state.selectedName && state.spec) {
    // Capture pre-drag snapshot for Ctrl+Z undo + kinematic tree transforms for whole-fixture drag
    state.dragBeforeSnapshot = captureHistorySnapshot();
    const anchor = itemAnchors.get(state.selectedName);
    const item = findRuntimeItem(state.selectedName);
    if (anchor && item) {
      anchor.updateMatrixWorld(true);
      dragAnchorStartInv = anchor.matrixWorld.clone().invert();
      dragBodyStarts = new Map();
      const ids = item.body_ids?.length ? item.body_ids : [item.body_id];
      for (const bid of ids) {
        const bg = bodyGroups.get(String(bid));
        if (bg) {
          bg.updateMatrixWorld(true);
          dragBodyStarts.set(String(bid), bg.matrixWorld.clone());
        }
      }
    }
  }
  if (!ev.value && state.selectedName) {
    dragAnchorStartInv = null;
    dragBodyStarts = null;
    if (state.dragBeforeSnapshot) {
      pushUndoSnapshot(state.dragBeforeSnapshot);
      state.dragBeforeSnapshot = null;
    }
    commitSelectedTransform();
  }
});

const _deltaMat = new THREE.Matrix4();
const _targetMat = new THREE.Matrix4();
const _tmpPos = new THREE.Vector3();
const _tmpQuat = new THREE.Quaternion();
const _tmpScale = new THREE.Vector3();

transform.addEventListener('objectChange', () => {
  if (!state.selectedName) return;
  const anchor = itemAnchors.get(state.selectedName);
  if (!anchor) return;
  if (dragAnchorStartInv && dragBodyStarts) {
    anchor.updateMatrixWorld(true);
    _deltaMat.multiplyMatrices(anchor.matrixWorld, dragAnchorStartInv);
    for (const [bid, startMat] of dragBodyStarts.entries()) {
      const bg = bodyGroups.get(bid);
      if (!bg) continue;
      _targetMat.multiplyMatrices(_deltaMat, startMat);
      _targetMat.decompose(_tmpPos, _tmpQuat, _tmpScale);
      bg.position.copy(_tmpPos);
      bg.quaternion.copy(_tmpQuat);
    }
  } else {
    const item = findRuntimeItem(state.selectedName);
    if (item) {
      const bg = bodyGroups.get(String(item.body_id));
      if (bg) {
        bg.position.copy(anchor.position);
        bg.quaternion.copy(anchor.quaternion);
      }
    }
  }
  updateInspectorInputs(anchor.position.x, anchor.position.y, anchor.position.z, anchor.quaternion);
});

// Lighting
scene.add(new THREE.AmbientLight(0xffffff, 0.58));
const dirLight = new THREE.DirectionalLight(0xffffff, 1.02);
dirLight.position.set(1.2, -1.0, 2.8);
dirLight.castShadow = false;
scene.add(dirLight);
scene.add(dirLight.target);
const fillLight = new THREE.DirectionalLight(0x99bbff, 0.34);
fillLight.position.set(-2.0, 2.0, 1.5);
scene.add(fillLight);

// Reference grid (Z-up)
const gridHelper = new THREE.GridHelper(3, 30, 0x3b445e, 0x222736);
gridHelper.rotation.x = Math.PI / 2;
scene.add(gridHelper);

const worldRoot = new THREE.Group();
scene.add(worldRoot);

const bodyGroups = new Map();       // body_id(str) -> THREE.Group
const bodyInterp = new Map();       // body_id(str) -> { fromPos, toPos, fromQuat, toQuat, startMs, durationMs }
const itemAnchors = new Map();      // item.name -> THREE.Object3D (gizmo target)
const pickableMeshes = [];          // meshes with userData.itemName
const labelElements = new Map();    // item.name -> HTMLElement

const raycaster = new THREE.Raycaster();
const pointer = new THREE.Vector2();
let pointerDownPos = null;

// --- Helpers ---
function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add('hidden'), 3200);
}

function setLoading(flag, text = '正在处理...') {
  state.busy = flag;
  const ov = document.getElementById('loading-overlay');
  document.getElementById('loading-text').textContent = text;
  ov.classList.toggle('hidden', !flag);
}

async function api(path, body = null) {
  const opts = body === null
    ? { method: 'GET' }
    : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok || data.error) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

function b64ToFloat32(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Float32Array(bytes.buffer);
}

function b64ToUint32(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Uint32Array(bytes.buffer);
}

function quatToYaw(q) {
  const siny = 2 * (q.w * q.z + q.x * q.y);
  const cosy = 1 - 2 * (q.y * q.y + q.z * q.z);
  return Math.atan2(siny, cosy);
}

function yawToQuat(yaw) {
  return new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 0, 1), yaw);
}

function itemQuatToThree(it) {
  if (Array.isArray(it?.quat) && it.quat.length === 4) {
    return new THREE.Quaternion(it.quat[1], it.quat[2], it.quat[3], it.quat[0]).normalize();
  }
  return yawToQuat(it?.yaw || 0);
}

function normalizeTaskName(instr) {
  return instr.trim().toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
}

function findRuntimeItem(name) {
  return (state.sceneData?.items || []).find((i) => i.name === name) || null;
}

function preserveActivePublicGeometry() {
  if (state.activeProject?.kind !== 'public' || !state.sceneData?.geometry_key || !state.sceneData?.geometry) return;
  inactivePublicGeometry = {
    key: state.sceneData.geometry_key,
    geometry: state.sceneData.geometry,
  };
}

function geometryAssetCacheRequest() {
  const geometry = state.sceneData?.geometry;
  return {
    geometry,
    body: {
      cached_mesh_hashes: Object.values(geometry?.mesh_hashes || {}),
      cached_texture_hashes: Object.values(geometry?.texture_hashes || {}),
    },
  };
}

function restoreCachedGeometryAssets(data, cachedGeometry) {
  if (!data.geometry || !cachedGeometry) return;

  const cachedMeshes = new Map();
  for (const [id, hash] of Object.entries(cachedGeometry.mesh_hashes || {})) {
    if (cachedGeometry.meshes?.[id]) cachedMeshes.set(hash, cachedGeometry.meshes[id]);
  }
  for (const [id, hash] of Object.entries(data.geometry.mesh_hashes || {})) {
    if (!data.geometry.meshes[id]) {
      const mesh = cachedMeshes.get(hash);
      if (!mesh) throw new Error('几何网格缓存缺失，请重新加载');
      data.geometry.meshes[id] = mesh;
    }
  }

  const cachedTextures = new Map();
  for (const [id, hash] of Object.entries(cachedGeometry.texture_hashes || {})) {
    if (cachedGeometry.textures?.[id]) cachedTextures.set(hash, cachedGeometry.textures[id]);
  }
  for (const [id, hash] of Object.entries(data.geometry.texture_hashes || {})) {
    if (!data.geometry.textures[id]) {
      const texture = cachedTextures.get(hash);
      if (!texture) throw new Error('几何纹理缓存缺失，请重新加载');
      data.geometry.textures[id] = texture;
    }
  }
}

function findSpecItem(name) {
  return (state.spec?.items || []).find((i) => i.name === name) || null;
}

// --- Build 3D Scene from MuJoCo Geometry ---
const texLoader = new THREE.TextureLoader();
const activeTextures = [];

function clearWorld() {
  transform.detach();
  while (worldRoot.children.length > 0) {
    const child = worldRoot.children.pop();
    child.traverse((obj) => {
      if (obj.geometry) obj.geometry.dispose();
      if (obj.material) obj.material.dispose();
    });
  }
  while (activeTextures.length > 0) {
    activeTextures.pop().dispose();
  }
  bodyGroups.clear();
  itemAnchors.clear();
  pickableMeshes.length = 0;
  labelsLayer.innerHTML = '';
  labelElements.clear();
}

function buildGeometryFromMuJoCo(data) {
  clearWorld();
  const { meshes, textures = {}, geoms } = data.geometry;
  const cachedMeshGeos = new Map();
  const cachedTextures = new Map();

  for (const [tid, b64] of Object.entries(textures)) {
    const tex = texLoader.load(`data:image/jpeg;base64,${b64}`);
    tex.colorSpace = THREE.SRGBColorSpace;
    tex.wrapS = THREE.RepeatWrapping;
    tex.wrapT = THREE.RepeatWrapping;
    tex.flipY = false;
    activeTextures.push(tex);
    cachedTextures.set(tid, tex);
  }

  for (const [mid, mdata] of Object.entries(meshes)) {
    const verts = b64ToFloat32(mdata.verts_b64);
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.BufferAttribute(verts, 3));
    if (mdata.indexed === false && mdata.uvs_b64) {
      const uvs = b64ToFloat32(mdata.uvs_b64);
      geo.setAttribute('uv', new THREE.BufferAttribute(uvs, 2));
    } else if (mdata.faces_b64) {
      const faces = b64ToUint32(mdata.faces_b64);
      geo.setIndex(new THREE.BufferAttribute(faces, 1));
    }
    geo.computeVertexNormals();
    cachedMeshGeos.set(mid, geo);
  }

  // Map body_id -> itemName for picking
  const bodyToItem = new Map();
  for (const it of data.items || []) {
    if (it.body_id >= 0) bodyToItem.set(String(it.body_id), it.name);
  }

  // Create body groups
  for (const bid of Object.keys(data.bodies)) {
    const grp = new THREE.Group();
    grp.userData.bodyId = bid;
    worldRoot.add(grp);
    bodyGroups.set(bid, grp);
  }

  const showRobot = document.getElementById('chk-robot').checked;

  for (const g of geoms) {
    const bid = String(g.body_id);
    const parent = bodyGroups.get(bid);
    if (!parent) continue;

    let geo = null;
    if (g.type === 7 && cachedMeshGeos.has(String(g.mesh_id))) {
      geo = cachedMeshGeos.get(String(g.mesh_id)).clone();
    } else if (g.type === 6) {
      geo = new THREE.BoxGeometry(g.size[0] * 2, g.size[1] * 2, g.size[2] * 2);
    } else if (g.type === 2) {
      geo = new THREE.SphereGeometry(g.size[0], 18, 14);
    } else if (g.type === 5) {
      geo = new THREE.CylinderGeometry(g.size[0], g.size[0], g.size[1] * 2, 18);
      geo.rotateX(Math.PI / 2);
    } else if (g.type === 3) {
      geo = new THREE.CapsuleGeometry(g.size[0], g.size[1] * 2, 8, 14);
      geo.rotateX(Math.PI / 2);
    } else if (g.type === 0) {
      const pw = g.size[0] > 0 ? g.size[0] * 2 : 6;
      const ph = g.size[1] > 0 ? g.size[1] * 2 : 6;
      geo = new THREE.PlaneGeometry(pw, ph);
    }
    if (!geo) continue;

    const [r, gr, b, a] = g.rgba;
    let mapTex = null;
    if (g.tex_id !== undefined && g.tex_id >= 0 && cachedTextures.has(String(g.tex_id))) {
      const baseTex = cachedTextures.get(String(g.tex_id));
      const rep = g.tex_repeat || [1, 1];
      const isUniform = g.tex_uniform !== undefined ? g.tex_uniform : g.type === 0;
      let rx = rep[0];
      let ry = rep[1];
      if (isUniform) {
        if (g.type === 0) {
          rx *= g.size[0] > 0 ? g.size[0] : 3;
          ry *= g.size[1] > 0 ? g.size[1] : 3;
        } else if (g.type === 6) {
          rx *= Math.max(0.1, g.size[0]);
          ry *= Math.max(0.1, g.size[1]);
        }
      }
      if (rx !== 1 || ry !== 1) {
        mapTex = baseTex.clone();
        mapTex.repeat.set(Math.max(0.1, rx), Math.max(0.1, ry));
        mapTex.needsUpdate = true;
        activeTextures.push(mapTex);
      } else {
        mapTex = baseTex;
      }
    }
    const mat = new THREE.MeshStandardMaterial({
      color: new THREE.Color(r, gr, b),
      map: mapTex,
      roughness: 0.62,
      metalness: 0.06,
      transparent: a < 0.99,
      opacity: a,
    });
    const mesh = new THREE.Mesh(geo, mat);
    mesh.position.set(g.pos[0], g.pos[1], g.pos[2]);
    // MuJoCo quat is [w, x, y, z]
    mesh.quaternion.set(g.quat[1], g.quat[2], g.quat[3], g.quat[0]);

    const isRobot = g.body_name.startsWith('robot0_') || g.body_name.startsWith('gripper0_');
    mesh.userData.isRobot = isRobot;
    if (isRobot) mesh.visible = showRobot;

    // Associate with editable item
    let itemName = bodyToItem.get(bid) || null;
    if (!itemName) {
      for (const it of data.items || []) {
        if (g.body_name === it.name || g.body_name.startsWith(it.name + '_')) {
          itemName = it.name;
          break;
        }
      }
    }
    if (itemName) {
      mesh.userData.itemName = itemName;
      pickableMeshes.push(mesh);
    }
    parent.add(mesh);
  }

  // Create gizmo anchors & 2D labels for each editable item
  for (const it of data.items || []) {
    const anchor = new THREE.Object3D();
    anchor.position.set(it.x, it.y, it.z);
    anchor.quaternion.copy(itemQuatToThree(it));
    worldRoot.add(anchor);
    itemAnchors.set(it.name, anchor);

    const lbl = document.createElement('div');
    lbl.className = 'item-label';
    lbl.textContent = it.name;
    labelsLayer.appendChild(lbl);
    labelElements.set(it.name, lbl);
  }

  // Position grid, light target & orbit target at arena table surface
  const zTable = data.arena?.table_offset?.[2] ?? 0.9;
  gridHelper.position.set(0, 0, zTable - 0.002);
  dirLight.position.set(1.2, -1.0, zTable + 1.9);
  dirLight.target.position.set(0, 0, zTable);
  dirLight.target.updateMatrixWorld();
  orbit.target.set(0, 0, zTable + 0.08);
  camera.position.set(1.05, -0.75, zTable + 0.72);
  orbit.update();

  applyStateUpdate(data);
}

function isTextEditingElement(el) {
  if (!el) return false;
  const tag = el.tagName;
  if (tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (tag === 'INPUT') {
    return !['checkbox', 'radio', 'button', 'submit', 'range'].includes((el.type || '').toLowerCase());
  }
  return Boolean(el.isContentEditable);
}

function getDesiredCamSize() {
  if (state.driverModeActive || (state.playMode && state.driverModePref)) return 128;
  return document.getElementById('chk-pixel-128')?.checked ? 128 : 256;
}

function applyPixel128Class(enabled) {
  document.getElementById('cam-agentview')?.classList.toggle('pixelated', Boolean(enabled));
  document.getElementById('cam-wrist')?.classList.toggle('pixelated', Boolean(enabled));
}

async function refreshCamerasNow(size) {
  if (!state.sceneData) return;
  try {
    const res = await api('/api/refresh_cameras', { size, shadows: false });
    if (res.cameras?.agentview) {
      document.getElementById('cam-agentview').src = `data:image/jpeg;base64,${res.cameras.agentview}`;
    }
    if (res.cameras?.robot0_eye_in_hand) {
      document.getElementById('cam-wrist').src = `data:image/jpeg;base64,${res.cameras.robot0_eye_in_hand}`;
    }
  } catch (err) {
    showToast('刷新相机视角失败: ' + err.message);
  }
}

function syncDriverModeCheckboxes(checked) {
  state.driverModePref = Boolean(checked);
  const topChk = document.getElementById('chk-driver-mode');
  const teleopChk = document.getElementById('chk-driver-mode-teleop');
  if (topChk) topChk.checked = state.driverModePref;
  if (teleopChk) teleopChk.checked = state.driverModePref;
}

function updateCameraCaptions(isDriver) {
  const caps = document.querySelectorAll('#camera-section .cam-pair figcaption');
  if (caps.length >= 2) {
    if (!isDriver) {
      caps[0].textContent = 'agentview (外部相机)';
      caps[1].textContent = 'eye_in_hand (腕部相机)';
      return;
    }
    const gpOn = Boolean(gamepadMgr?.connected && gamepadMgr?.settings?.enabled);
    const frame = gpOn ? gamepadMgr.getEffectiveControlFrame() : null;
    const isOW = gpOn && gamepadMgr.settings.preset === 'outer_wilds';
    caps[0].textContent = frame === 'world'
      ? (isOW ? 'AGENTVIEW · 外部视角 (128×128) · 着陆视角' : 'AGENTVIEW · 外部视角 (128×128) · 操控对齐')
      : 'AGENTVIEW · 外部视角 (128×128)';
    caps[1].textContent = frame === 'wrist_cockpit'
      ? 'EYE-IN-HAND · 腕部视角 (128×128) · 🚀 飞船驾驶舱'
      : frame === 'wrist_horiz'
        ? 'EYE-IN-HAND · 腕部视角 (128×128) · 水平随动'
        : frame === 'wrist_3d'
          ? 'EYE-IN-HAND · 腕部视角 (128×128) · 3D 飞行'
          : 'EYE-IN-HAND · 腕部视角 (128×128)';
  }
}

function resizeViewport() {
  const w = viewportEl.clientWidth;
  const h = viewportEl.clientHeight;
  if (w <= 0 || h <= 0) return;
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
  renderer.setSize(w, h);
}

function renderDriverHeader() {
  const projEl = document.getElementById('driver-project-label');
  const promptEl = document.getElementById('driver-prompt');
  const goalsEl = document.getElementById('driver-goals');
  if (!projEl || !promptEl || !goalsEl) return;

  const meta = state.sceneData?.meta || {};
  projEl.textContent = state.activeProject?.kind === 'custom'
    ? `原创题 · ${state.activeProject.label}`
    : `公开题 · ${meta.scene_id || state.activeProject?.id || '-'} (Init #${meta.init_state_id ?? 0})`;

  const instr = (state.spec?.instruction || state.sceneData?.spec?.instruction || meta.instruction || '').trim();
  promptEl.textContent = instr || '(未设置英文 Prompt 指令)';

  const goalStatus = state.sceneData?.goal_status;
  document.body.classList.toggle('driver-success', Boolean(state.driverModeActive && goalStatus?.success));

  if (!goalStatus || !goalStatus.goals?.length) {
    goalsEl.innerHTML = '<span class="driver-goal-pill warn">⚠ 当前场景尚未设置目标谓词</span>';
    return;
  }

  const total = goalStatus.goals.length;
  const doneCount = goalStatus.goals.filter((g) => g.satisfied).length;
  const pills = [];
  const allAt = goalStatus.all_attainment_step ? ` @${goalStatus.all_attainment_step}` : '';
  pills.push(
    `<span class="driver-goal-pill summary ${goalStatus.success ? 'ok' : ''}">` +
    `${goalStatus.success ? `✅ 任务全部达成 (${doneCount}/${total}${allAt})` : `⏳ 目标进度 ${doneCount}/${total}`}</span>`
  );
  for (const g of goalStatus.goals) {
    const atTxt = g.attainment_step ? ` · @${g.attainment_step}` : '';
    pills.push(
      `<span class="driver-goal-pill notranslate ${g.satisfied ? 'ok' : ''}" translate="no">` +
      `${g.satisfied ? '✅' : '⬜'} ${g.predicate}(${g.args.join(', ')})${atTxt}</span>`
    );
  }
  goalsEl.innerHTML = pills.join('');
}

function getCurrentProjectKey() {
  if (!state.activeProject) return 'none';
  return `${state.activeProject.kind}:${state.activeProject.id}`;
}

function recordMeasuredPlayRun(playStats) {
  if (!playStats || !(playStats.total_steps > 0)) return;
  state.lastPlayRun = {
    projectKey: getCurrentProjectKey(),
    totalSteps: Number(playStats.total_steps),
    allGoalsSatisfied: Boolean(playStats.all_goals_satisfied),
    allAttainmentStep: playStats.all_goals_attainment_step ?? null,
    perTargetSteps: Array.isArray(playStats.per_target_attainment_steps) ? [...playStats.per_target_attainment_steps] : [],
    recommendedRefSteps: Array.isArray(playStats.recommended_reference_steps) ? [...playStats.recommended_reference_steps] : [],
  };
}

function updateSaveReplayButtons(stepCount) {
  const canSave = Boolean(state.playMode && (stepCount || 0) > 0 && !state.busy);
  for (const id of ['btn-play-save-replay', 'btn-driver-save-replay']) {
    const btn = document.getElementById(id);
    if (btn) btn.disabled = !canSave;
  }
}

function updatePlayHistoryButtons(playHistory) {
  const undoCount = Number(playHistory?.undo_count ?? 0);
  const redoCount = Number(playHistory?.redo_count ?? 0);
  const pausedOrCalm = state.teleopState !== 'moving' && state.teleopState !== 'wait';
  const canUndo = Boolean(state.playMode && !state.busy && pausedOrCalm && undoCount > 0);
  const canRedo = Boolean(state.playMode && !state.busy && pausedOrCalm && redoCount > 0);
  for (const id of ['btn-play-undo', 'btn-driver-undo']) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.disabled = !canUndo;
    btn.textContent = undoCount > 0 ? `↶ 撤回 (${undoCount}) [Z]` : '↶ 撤回 (Z)';
  }
  for (const id of ['btn-play-redo', 'btn-driver-redo']) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.disabled = !canRedo;
    btn.textContent = redoCount > 0 ? `↷ 重做 (${redoCount}) [X]` : '↷ 重做 (X)';
  }
}

function updateTeleopStatePill(tState) {
  state.teleopState = tState || 'paused';
  const el = document.getElementById('teleop-state-pill');
  if (!el) return;
  if (!state.playMode) {
    el.classList.add('hidden');
    return;
  }
  el.classList.remove('hidden', 'live', 'settling', 'paused');
  if (tState === 'moving') {
    el.classList.add('live');
    el.textContent = '● 20Hz 实时';
  } else if (tState === 'gripper') {
    el.classList.add('live');
    el.textContent = '🤏 夹爪动作';
  } else if (tState === 'settling' || tState === 'wait') {
    el.classList.add('settling');
    el.textContent = tState === 'wait' ? '⏳ 手动推进' : '⏳ 物理落稳';
  } else {
    el.classList.add('paused');
    el.textContent = '⏸ 停表思考';
  }
}

function setDriverModeActive(active, { refreshCameras = false } = {}) {
  const next = Boolean(active && state.playMode);
  const pixelChk = document.getElementById('chk-pixel-128');
  const kbdChk = document.getElementById('chk-kbd-teleop');

  if (next && !state.driverModeActive) {
    state.preDriverPixel128 = Boolean(pixelChk?.checked);
    state.preDriverKbdTeleop = Boolean(kbdChk?.checked);
    state.driverModeActive = true;
    document.body.classList.add('driver-mode');
    if (pixelChk) {
      pixelChk.checked = true;
      pixelChk.disabled = true;
    }
    applyPixel128Class(true);
    if (kbdChk) kbdChk.checked = true;
    updateCameraCaptions(true);
    renderDriverHeader();
    if (document.activeElement && typeof document.activeElement.blur === 'function') {
      document.activeElement.blur();
    }
    if (refreshCameras) refreshCamerasNow(128);
    if (state.playMode) sendTeleopInput(true);
  } else if (!next && state.driverModeActive) {
    state.driverModeActive = false;
    document.body.classList.remove('driver-mode', 'driver-success', 'shift-precision', 'alt-uninvert');
    if (pixelChk) {
      pixelChk.disabled = false;
      pixelChk.checked = state.preDriverPixel128;
    }
    applyPixel128Class(state.preDriverPixel128);
    if (kbdChk) kbdChk.checked = state.preDriverKbdTeleop;
    updateCameraCaptions(false);
    requestAnimationFrame(resizeViewport);
    if (refreshCameras) refreshCamerasNow(state.preDriverPixel128 ? 128 : 256);
    if (state.playMode) sendTeleopInput(true);
  } else if (next) {
    renderDriverHeader();
  }
  syncGamepadCockpitUI();
}

function syncPlayModeUI(isPlay) {
  const wasPlay = state.playMode;
  state.playMode = !!isPlay;
  document.body.classList.toggle('play-mode', state.playMode);
  document.getElementById('btn-play-start').classList.toggle('hidden', state.playMode);
  document.getElementById('btn-play-undo')?.classList.toggle('hidden', !state.playMode);
  document.getElementById('btn-play-redo')?.classList.toggle('hidden', !state.playMode);
  document.getElementById('btn-play-save-replay')?.classList.toggle('hidden', !state.playMode);
  document.getElementById('btn-play-reset').classList.toggle('hidden', !state.playMode);
  document.getElementById('btn-play-stop').classList.toggle('hidden', !state.playMode);
  document.getElementById('teleop-locked-hint').classList.toggle('hidden', state.playMode);

  // Lock edit-only toolbar buttons while in Play Mode
  for (const id of ['btn-save-project', 'btn-undo', 'btn-redo', 'btn-tool-translate', 'btn-tool-rotate', 'btn-tool-space', 'btn-settle', 'btn-export-modal', 'btn-new-level-modal', 'btn-open-projects']) {
    const el = document.getElementById(id);
    if (el) el.disabled = state.playMode;
  }
  if (!state.playMode) {
    updateHistoryButtons();
    updateSaveUI();
  }
  const hud = document.getElementById('hud-hint');
  if (hud) {
    hud.textContent = state.playMode
      ? '▶ 20Hz 实时遥操：按住 WASD(斜向) · R/F 升降 · Q/E Yaw · ↑↓←→ 姿态 · Space 夹爪 · Shift 屏息 ×0.25 · 停表按 Z 撤回 / X 重做'
      : '✎ 编辑模式 (Edit Mode)：左键旋转 · 右键平移 · 滚轮缩放 · 点击物品拖放 XYZ 手柄 · W 移动 / E 旋转 · Ctrl+Z/Y 撤销重做 · Ctrl+S 保存';
  }
  if (state.playMode) {
    selectItem(null, false);
    if (state.driverModePref) {
      setDriverModeActive(true);
    }
    if (!wasPlay) {
      connectTeleopStream();
      updateTeleopStatePill('paused');
    }
  } else {
    if (wasPlay) {
      clearTeleopInput({ sendZero: false });
      disconnectTeleopStream();
      bodyInterp.clear();
    }
    updateTeleopStatePill('paused');
    updatePrecisionBadge(false);
    updateAltUninvertBadge(false);
    setDriverModeActive(false);
  }
  updateSaveReplayButtons(state.sceneData?.step_count ?? 0);
  updatePlayHistoryButtons(state.sceneData?.play_history);
}

function applyStateUpdate(data) {
  state.sceneData = data;
  if (typeof data.play_epoch === 'number') {
    state.playEpoch = data.play_epoch;
  }
  syncPlayModeUI(Boolean(data.play_mode));
  if (data.spec && !state.playMode) {
    state.spec = structuredClone(data.spec);
  }

  // Update body transforms immediately (clear interpolation buffer on full state sync)
  bodyInterp.clear();
  for (const [bid, pose] of Object.entries(data.bodies || {})) {
    const grp = bodyGroups.get(bid);
    if (!grp) continue;
    grp.position.set(pose[0], pose[1], pose[2]);
    grp.quaternion.set(pose[4], pose[5], pose[6], pose[3]);
  }

  // Sync anchors
  for (const it of data.items || []) {
    const anchor = itemAnchors.get(it.name);
    if (anchor && !(transform.dragging && state.selectedName === it.name)) {
      anchor.position.set(it.x, it.y, it.z);
      anchor.quaternion.copy(itemQuatToThree(it));
    }
  }

  // Update cameras
  if (data.cameras?.agentview) {
    document.getElementById('cam-agentview').src = `data:image/jpeg;base64,${data.cameras.agentview}`;
  }
  if (data.cameras?.robot0_eye_in_hand) {
    document.getElementById('cam-wrist').src = `data:image/jpeg;base64,${data.cameras.robot0_eye_in_hand}`;
  }

  // Mode badge
  const badge = document.getElementById('mode-badge');
  const prefix = state.playMode ? '▶ 试玩中 · ' : '';
  badge.textContent = state.activeProject?.kind === 'custom'
    ? `${prefix}原创题: ${state.activeProject.label}`
    : `${prefix}公开题: ${data.meta?.scene_id || ''} (Init #${data.meta?.init_state_id ?? 0})`;
  document.getElementById('init-state-wrap').classList.toggle('hidden', state.activeProject?.kind === 'custom' || state.playMode);
  updateSaveUI();

  // Arena select
  if (data.arena?.id) {
    document.getElementById('arena-select').value = data.arena.id;
  }

  // Robot EEF, gripper width & step count
  if (data.robot?.eef_pos) {
    const gq = data.robot.gripper_qpos || [0.04, -0.04];
    const widthCm = ((Math.abs(gq[0]) + Math.abs(gq[1])) * 100).toFixed(1);
    document.getElementById('robot-eef-text').textContent =
      `EEF: [${data.robot.eef_pos.map((v) => v.toFixed(2)).join(', ')}] · 夹爪 ${widthCm}cm`;
  }
  document.getElementById('step-count-text').textContent = `Steps: ${data.step_count ?? 0}`;
  document.getElementById('exp-states-count').textContent = `已保存: ${data.saved_states_count ?? 1} 组`;
  if (state.playMode && data.play_stats) {
    recordMeasuredPlayRun(data.play_stats);
  }
  updateSaveReplayButtons(data.step_count ?? 0);
  updatePlayHistoryButtons(data.play_history);

  renderGoalHud(data.goal_status);
  if (state.driverModeActive) {
    renderDriverHeader();
  }
  renderHierarchy();
  renderJoints(data.joints || []);
  renderGoalsEditor();

  if (state.selectedName && findRuntimeItem(state.selectedName)) {
    selectItem(state.selectedName, false);
  } else {
    selectItem(null, false);
  }
}

// --- UI Rendering ---
function renderGoalHud(goalStatus) {
  const hud = document.getElementById('goal-hud');
  if (!goalStatus || !goalStatus.goals?.length) {
    hud.innerHTML = '<div class="goal-pill">⚠ 尚未设置任务目标（请在右侧添加至少 1 个）</div>';
    return;
  }
  const pills = [];
  if (state.playMode) {
    const atTxt = goalStatus.all_attainment_step ? ` · @${goalStatus.all_attainment_step}步` : '';
    pills.push(
      `<div class="goal-pill ${goalStatus.success ? 'ok' : ''}">` +
      `${goalStatus.success ? `✅ 任务已达成${atTxt}` : '⏳ 任务进行中'}</div>`
    );
  } else {
    const anySatisfied = goalStatus.goals.some((g) => g.satisfied);
    let cls = '';
    let text = '✎ 编辑模式 · 待试玩';
    if (goalStatus.success) {
      cls = 'warn';
      text = '⚠ 编辑模式 · 初始已达成目标 (check_success=True)';
    } else if (anySatisfied) {
      cls = 'warn';
      text = '⚠ 编辑模式 · 部分初始目标已满足';
    }
    pills.push(`<div class="goal-pill ${cls}">${text}</div>`);
  }
  for (const g of goalStatus.goals || []) {
    const gAt = g.attainment_step ? ` @${g.attainment_step}` : '';
    pills.push(
      `<div class="goal-pill ${g.satisfied ? 'ok' : ''}">` +
      `${g.satisfied ? '✅' : '⬜'} ${g.predicate}(${g.args.join(', ')})${gAt}</div>`
    );
  }
  hud.innerHTML = pills.join('');
}

function renderHierarchy() {
  const list = document.getElementById('hierarchy-list');
  const items = state.sceneData?.items || [];
  document.getElementById('item-count').textContent = String(items.length);
  list.innerHTML = '';

  for (const it of items) {
    const row = document.createElement('div');
    row.className = `list-item ${state.selectedName === it.name ? 'selected' : ''}`;
    const subTag = it.inside_region ? `<div class="small muted" style="font-size:10px;">↳ ${it.inside_region}</div>` : '';
    row.innerHTML = `
      <div style="min-width:0;flex:1;">
        <div class="item-title" title="${it.name}">${it.name}</div>
        ${subTag}
      </div>
      <span class="${it.kind === 'fixture' ? 'tag-fixture' : 'tag-object'}">
        ${it.kind === 'fixture' ? '家具' : '物体'}
      </span>
    `;
    row.addEventListener('click', () => selectItem(it.name));
    list.appendChild(row);
  }
}

function renderJoints(joints) {
  const box = document.getElementById('joints-list');
  if (!joints.length) {
    box.innerHTML = '<div class="muted small">当前场景无外部可动关节</div>';
    return;
  }
  box.innerHTML = '';
  for (const j of joints) {
    const div = document.createElement('div');
    div.className = 'joint-row';
    div.innerHTML = `
      <div class="row between small">
        <span>${j.name}</span>
        <span class="mono muted">${j.value.toFixed(3)}</span>
      </div>
      <input type="range" min="${j.min}" max="${j.max}" step="0.005" value="${j.value}" />
    `;
    const slider = div.querySelector('input');
    const valSpan = div.querySelector('.mono');
    slider.addEventListener('input', () => {
      valSpan.textContent = Number(slider.value).toFixed(3);
    });
    slider.addEventListener('change', async () => {
      pushUndoSnapshot();
      try {
        const res = await api('/api/set_joint', {
          joint_name: j.name,
          value: Number(slider.value),
          shadows: false,
        });
        applyStateUpdate(res);
        scheduleAutoSave();
        if (res.carried_objects?.length) {
          showToast(`已联动带动物体: ${res.carried_objects.join(', ')}`);
        }
      } catch (err) {
        showToast('关节调节失败: ' + err.message);
      }
    });
    box.appendChild(div);
  }
}

function renderAssetsLibrary() {
  const grid = document.getElementById('asset-grid');
  const q = document.getElementById('asset-search').value.trim().toLowerCase();
  const assets = (state.catalog?.assets || []).filter((a) => {
    if (state.assetCategory !== 'all' && a.category !== state.assetCategory) return false;
    if (q && !a.type.toLowerCase().includes(q) && !a.label.toLowerCase().includes(q)) return false;
    return true;
  });
  grid.innerHTML = '';
  for (const a of assets) {
    const card = document.createElement('div');
    card.className = 'asset-card';
    card.innerHTML = `
      <div>
        <div><strong>${a.label}</strong></div>
        <div class="mono muted small">${a.type}</div>
      </div>
      <div class="asset-card-actions">
        <button class="btn btn-xs btn-preview" title="单独查看该资产带真实贴图的实拍效果">👁 预览</button>
        <button class="btn btn-xs btn-add">+ 添加</button>
      </div>
    `;
    card.querySelector('.btn-preview').addEventListener('click', (e) => {
      e.stopPropagation();
      previewAsset(a);
    });
    card.querySelector('.btn-add').addEventListener('click', (e) => {
      e.stopPropagation();
      addAssetToScene(a);
    });
    grid.appendChild(card);
  }
}

async function previewAsset(asset) {
  state.previewingAsset = asset;
  setLoading(true, `正在渲染资产 ${asset.label} (${asset.type}) 的贴图实拍...`);
  try {
    const res = await api('/api/preview_asset', {
      asset_type: asset.type,
      kind: asset.kind,
      default_yaw: asset.default_yaw || 0.0,
    });
    document.getElementById('ap-title').textContent = `资产预览 · ${asset.label} (${asset.type})`;
    document.getElementById('ap-meta').textContent = `类型: ${asset.kind === 'fixture' ? '固定家具 (Fixture)' : '可抓取物体 (Object)'}`;
    document.getElementById('ap-regions').textContent =
      res.regions?.length ? `可放置子区域: ${res.regions.join(', ')}` : '可放置子区域: 表面 (On)';
    document.getElementById('ap-front-img').src = `data:image/jpeg;base64,${res.front_jpeg_base64}`;
    document.getElementById('ap-agent-img').src = `data:image/jpeg;base64,${res.agent_jpeg_base64}`;
    document.getElementById('asset-preview-modal').classList.remove('hidden');
  } catch (err) {
    showToast('预览失败: ' + err.message);
  } finally {
    setLoading(false);
  }
}

function getTargetOptionsForPredicate(predicate = null) {
  const opts = [];
  const REGION_LABELS = {
    heating_region: '内部加热腔 (In)',
    contain_region: '内部容器腔 (In)',
    top_region: '上层抽屉/隔层 (In/On)',
    middle_region: '中层抽屉 (In)',
    bottom_region: '下层抽屉/隔层 (In/On)',
    top_side: '顶部平面 (On)',
    cook_region: '炉灶加热区 (On)',
    left_region: '左侧槽 (In/On)',
    right_region: '右侧槽 (In/On)',
    front_contain_region: '前格 (In)',
    back_contain_region: '后格 (In)',
    left_contain_region: '左格 (In)',
    right_contain_region: '右格 (In)',
  };
  for (const it of state.spec?.items || []) {
    const regs = state.catalog?.asset_regions?.[it.type] || [];
    // Bare object/fixture body: ONLY supports On (checks contact + XY center distance < 3cm); In raises NotImplementedError!
    if (predicate !== 'In') {
      const hint = it.kind === 'fixture' ? '本体中心±3cm On，大件建议选 top_side' : '物体表面 On (±3cm)';
      opts.push({ value: it.name, label: `${it.name} (${hint})` });
    }
    for (const r of regs) {
      const isSurfaceOnly = r === 'top_side' || r === 'cook_region';
      if (predicate === 'In' && isSurfaceOnly) continue;
      if (predicate === 'On' && (r === 'heating_region' || r.endsWith('contain_region'))) continue;
      opts.push({
        value: `${it.name}_${r}`,
        label: `${it.name} → ${r} · ${REGION_LABELS[r] || r}`,
      });
    }
  }
  return opts;
}

function getAllTargetOptions() {
  return getTargetOptionsForPredicate(null);
}

let goalsSyncTimer = null;
async function syncGoalsToServer(immediate = false) {
  if (!state.spec || !state.sceneData || state.playMode) return;
  clearTimeout(goalsSyncTimer);
  const run = async () => {
    try {
      const res = await api('/api/update_goals', {
        instruction: state.spec.instruction || '',
        goals: state.spec.goals || [],
      });
      if (res.goal_status) {
        state.sceneData.goal_status = res.goal_status;
        renderGoalHud(res.goal_status);
      }
    } catch (err) {
      showToast('同步目标失败: ' + err.message);
    }
  };
  if (immediate) await run();
  else goalsSyncTimer = setTimeout(run, 200);
}

function renderGoalsEditor() {
  const instrInput = document.getElementById('instruction-input');
  const instr = state.spec?.instruction || '';
  if (document.activeElement !== instrInput) {
    instrInput.value = instr;
  }
  document.getElementById('task-name-preview').textContent =
    `task_name: ${normalizeTaskName(instr) || '(请输入英文指令)'}`;

  const container = document.getElementById('goals-editor');
  container.innerHTML = '';
  const items = state.spec?.items || [];
  const goals = state.spec?.goals || [];

  goals.forEach((g, idx) => {
    const row = document.createElement('div');
    row.className = 'goal-row';

    const predSel = document.createElement('select');
    for (const p of ['On', 'In']) {
      const o = document.createElement('option');
      o.value = p;
      o.textContent = p;
      if (g.predicate === p) o.selected = true;
      predSel.appendChild(o);
    }

    const objSel = document.createElement('select');
    for (const it of items) {
      const o = document.createElement('option');
      o.value = it.name;
      o.textContent = it.name;
      if (g.obj === it.name) o.selected = true;
      objSel.appendChild(o);
    }

    const targetOpts = getTargetOptionsForPredicate(g.predicate);
    const tgtSel = document.createElement('select');
    for (const t of targetOpts) {
      const o = document.createElement('option');
      o.value = t.value;
      o.textContent = t.label;
      if (g.target === t.value) o.selected = true;
      tgtSel.appendChild(o);
    }
    if (targetOpts.length && !targetOpts.some((t) => t.value === g.target)) {
      g.target = targetOpts[0].value;
      tgtSel.value = g.target;
    }

    const delBtn = document.createElement('button');
    delBtn.className = 'btn btn-xs btn-danger';
    delBtn.textContent = '×';
    delBtn.addEventListener('click', () => {
      pushUndoSnapshot();
      state.spec.goals.splice(idx, 1);
      renderGoalsEditor();
      syncGoalsToServer(true);
      scheduleAutoSave();
    });

    predSel.addEventListener('change', () => {
      pushUndoSnapshot();
      g.predicate = predSel.value;
      renderGoalsEditor();
      syncGoalsToServer(true);
      scheduleAutoSave();
    });
    objSel.addEventListener('change', () => {
      pushUndoSnapshot();
      g.obj = objSel.value;
      syncGoalsToServer(true);
      scheduleAutoSave();
    });
    tgtSel.addEventListener('change', () => {
      pushUndoSnapshot();
      g.target = tgtSel.value;
      syncGoalsToServer(true);
      scheduleAutoSave();
    });

    row.append(predSel, objSel, tgtSel, delBtn);
    container.appendChild(row);
  });
}

const _inspEuler = new THREE.Euler(0, 0, 0, 'XYZ');
function updateInspectorInputs(x, y, z, quatOrYaw) {
  document.getElementById('insp-x').value = Number(x).toFixed(3);
  document.getElementById('insp-y').value = Number(y).toFixed(3);
  document.getElementById('insp-z').value = Number(z).toFixed(3);
  if (quatOrYaw && typeof quatOrYaw === 'object' && 'w' in quatOrYaw) {
    _inspEuler.setFromQuaternion(quatOrYaw, 'XYZ');
  } else {
    _inspEuler.set(0, 0, Number(quatOrYaw || 0), 'XYZ');
  }
  const toDeg = (rad) => {
    const d = Math.round((rad * 180) / Math.PI);
    return Object.is(d, -0) ? 0 : d;
  };
  document.getElementById('insp-roll').value = toDeg(_inspEuler.x);
  document.getElementById('insp-pitch').value = toDeg(_inspEuler.y);
  document.getElementById('insp-yaw').value = toDeg(_inspEuler.z);
}

function selectItem(name, focusGizmo = true) {
  state.selectedName = name;
  for (const [k, el] of labelElements.entries()) {
    el.classList.toggle('selected', k === name);
  }
  renderHierarchy();

  const emptyEl = document.getElementById('inspector-empty');
  const bodyEl = document.getElementById('inspector-body');
  if (!name) {
    transform.detach();
    emptyEl.classList.remove('hidden');
    bodyEl.classList.add('hidden');
    return;
  }

  const it = findRuntimeItem(name);
  if (!it) return;

  emptyEl.classList.add('hidden');
  bodyEl.classList.remove('hidden');
  document.getElementById('insp-name').textContent = it.name;
  document.getElementById('insp-kind').textContent = it.kind === 'fixture' ? '固定家具 (Fixture)' : '可抓取物体 (Object)';
  updateInspectorInputs(it.x, it.y, it.z, itemQuatToThree(it));

  // Populate quick "place inside drawer/container" dropdown for movable objects
  const placeBox = document.getElementById('insp-place-box');
  if (placeBox) {
    const isObj = it.kind !== 'fixture';
    placeBox.classList.toggle('hidden', !isObj);
    if (isObj) {
      const sel = document.getElementById('insp-place-target');
      const opts = getAllTargetOptions().filter((o) => !o.value.startsWith(it.name));
      sel.innerHTML = opts.length
        ? opts.map((o) => `<option value="${o.value}">${o.label}</option>`).join('')
        : '<option value="">(场景中暂无其他容器或抽屉)</option>';
      if (it.inside_region && opts.some((o) => o.value === it.inside_region)) {
        sel.value = it.inside_region;
      }
    }
  }

  if (focusGizmo) {
    const anchor = itemAnchors.get(name);
    if (anchor) {
      transform.attach(anchor);
    }
  }
}

// --- Actions ---
function switchLeftTab(tabName) {
  document.querySelectorAll('.tab').forEach((t) => t.classList.toggle('active', t.dataset.tab === tabName));
  document.querySelectorAll('.tab-content').forEach((c) => c.classList.toggle('active', c.id === `tab-${tabName}`));
}

function updateSaveStatus(text, mode = 'saved') {
  const el = document.getElementById('save-status');
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('readonly', mode === 'readonly');
  el.classList.toggle('dirty', mode === 'dirty');
}

function updateSaveUI() {
  const saveBtn = document.getElementById('btn-save-project');
  const isCustom = state.activeProject?.kind === 'custom';
  if (state.playMode) {
    updateSaveStatus('试玩中 (不覆盖出题)', 'readonly');
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.classList.remove('dirty');
    }
    return;
  }
  if (!isCustom) {
    updateSaveStatus('只读公开题', 'readonly');
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.classList.remove('dirty');
    }
    return;
  }
  if (state.dirty) {
    updateSaveStatus('● 未保存', 'dirty');
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.classList.add('dirty');
    }
  } else {
    updateSaveStatus('✓ 已保存', 'saved');
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.classList.remove('dirty');
    }
  }
}

function markDirty() {
  if (state.playMode || state.activeProject?.kind !== 'custom') return;
  state.dirty = true;
  updateSaveUI();
}

function captureHistorySnapshot() {
  if (!state.spec) return null;
  const joints = {};
  for (const j of state.sceneData?.joints || []) {
    joints[j.name] = j.value;
  }
  return {
    spec: structuredClone(state.spec),
    joints,
  };
}

function clearHistory() {
  state.undoStack = [];
  state.redoStack = [];
  updateHistoryButtons();
}

function pushUndoSnapshot(snapshot = null) {
  if (state.playMode) return;
  const snap = snapshot || captureHistorySnapshot();
  if (!snap) return;
  state.undoStack.push(snap);
  if (state.undoStack.length > 50) state.undoStack.shift();
  state.redoStack = [];
  updateHistoryButtons();
}

function updateHistoryButtons() {
  const undoBtn = document.getElementById('btn-undo');
  const redoBtn = document.getElementById('btn-redo');
  if (undoBtn) undoBtn.disabled = state.playMode || state.undoStack.length === 0;
  if (redoBtn) redoBtn.disabled = state.playMode || state.redoStack.length === 0;
}

async function applyHistorySnapshot(targetSnap) {
  if (!targetSnap || !targetSnap.spec) return;
  const prevSpec = state.spec;
  const nextSpec = structuredClone(targetSnap.spec);
  nextSpec.joint_overrides = targetSnap.joints || {};

  // Check if structure (arena, item names/types) is unchanged for fast 5ms in-place restore (works for both objects AND fixtures!)
  const sameStructure =
    prevSpec &&
    prevSpec.arena_id === nextSpec.arena_id &&
    (prevSpec.items || []).length === (nextSpec.items || []).length &&
    (prevSpec.items || []).every((it, idx) => {
      const o = nextSpec.items[idx];
      return o && it.name === o.name && it.type === o.type && it.kind === o.kind;
    });

  state.spec = nextSpec;
  if (sameStructure) {
    setLoading(true, '正在恢复历史状态...');
    try {
      let lastRes = null;
      for (const it of nextSpec.items || []) {
        lastRes = await api('/api/set_item_pose', {
          name: it.name,
          x: it.x,
          y: it.y,
          z: it.z,
          yaw: it.yaw || 0,
          quat: it.quat,
          shadows: false,
        });
      }
      for (const [jname, jval] of Object.entries(targetSnap.joints || {})) {
        lastRes = await api('/api/set_joint', { joint_name: jname, value: jval, shadows: false });
      }
      const synced = await api('/api/update_goals', {
        instruction: nextSpec.instruction || '',
        goals: nextSpec.goals || [],
      });
      if (lastRes) {
        lastRes.spec = nextSpec;
        lastRes.goal_status = synced.goal_status;
        applyStateUpdate(lastRes);
      } else {
        renderGoalsEditor();
        renderGoalHud(synced.goal_status);
      }
    } finally {
      setLoading(false);
    }
  } else {
    await rebuildCustomScene(10, { skipDirty: true });
  }
  markDirty();
  updateHistoryButtons();
}

async function performUndo() {
  if (state.playMode || state.busy || state.undoStack.length === 0) return;
  const current = captureHistorySnapshot();
  const prev = state.undoStack.pop();
  if (current) state.redoStack.push(current);
  await applyHistorySnapshot(prev);
  showToast('已撤销 (Ctrl+Z)');
}

async function performRedo() {
  if (state.playMode || state.busy || state.redoStack.length === 0) return;
  const current = captureHistorySnapshot();
  const next = state.redoStack.pop();
  if (current) state.undoStack.push(current);
  await applyHistorySnapshot(next);
  showToast('已重做 (Ctrl+Y)');
}

async function saveCurrentProject(silent = false) {
  if (state.playMode || state.activeProject?.kind !== 'custom' || !state.spec) return false;
  updateSaveStatus('保存中...', 'dirty');
  try {
    const jointOverrides = {};
    for (const j of state.sceneData?.joints || []) {
      jointOverrides[j.name] = j.value;
    }
    const specToSave = structuredClone(state.spec);
    specToSave.joint_overrides = jointOverrides;
    const res = await api('/api/projects/save', {
      id: state.activeProject.id,
      label: state.activeProject.label,
      spec: specToSave,
    });
    state.projects.custom = res.custom || state.projects.custom;
    state.dirty = false;
    renderProjectsPanel();
    updateSaveUI();
    if (!silent) showToast(`已保存「${state.activeProject.label}」`);
    return true;
  } catch (err) {
    updateSaveStatus('保存失败', 'dirty');
    showToast('保存失败: ' + err.message);
    return false;
  }
}

async function confirmDiscardOrSave() {
  if (!state.dirty || state.activeProject?.kind !== 'custom') return true;
  const shouldSave = confirm(`当前原创题「${state.activeProject.label}」有未保存的修改。\n点击「确定」先保存并切换，点击「取消」放弃修改并切换。`);
  if (shouldSave) {
    await saveCurrentProject(true);
  }
  return true;
}

function scheduleAutoSave() {
  // Strict save mode: only mark dirty instead of auto-writing on every edit
  markDirty();
}

function rememberActiveProject() {
  if (state.activeProject) {
    try {
      localStorage.setItem('libero_studio_last_project', JSON.stringify(state.activeProject));
    } catch {}
  }
}

async function refreshProjectsList() {
  try {
    state.projects = await api('/api/projects');
    renderProjectsPanel();
  } catch (err) {
    showToast('读取题目列表失败: ' + err.message);
  }
}

function renderProjectsPanel() {
  const customBox = document.getElementById('custom-projects-list');
  const publicBox = document.getElementById('public-projects-list');
  const arenaMap = Object.fromEntries((state.catalog?.arenas || []).map((a) => [a.id, a.label]));

  // Custom projects
  customBox.innerHTML = '';
  const customs = state.projects.custom || [];
  if (!customs.length) {
    customBox.innerHTML = '<div class="muted small">暂无原创题。点右上「+ 新建」或克隆下方公开题即可开始创作，刷新不丢失。</div>';
  } else {
    for (const p of customs) {
      const isActive = state.activeProject?.kind === 'custom' && state.activeProject.id === p.id;
      const card = document.createElement('div');
      card.className = `project-card ${isActive ? 'active' : ''}`;
      const timeStr = p.updated_at ? new Date(p.updated_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
      card.innerHTML = `
        <div class="project-card-top">
          <span class="project-card-title" title="${p.label}">${p.label}</span>
          <span class="small muted">${timeStr}</span>
        </div>
        <div class="project-card-meta">
          <span>${arenaMap[p.arena_id] || p.arena_id}</span>
          <span>${p.item_count} 物品 · ${p.goal_count} 目标</span>
        </div>
        <div class="project-card-actions">
          <button class="btn btn-xs btn-rename">改名</button>
          <button class="btn btn-xs btn-clone">复制</button>
          <button class="btn btn-xs btn-danger btn-del">删除</button>
        </div>
      `;
      card.addEventListener('click', () => loadCustomProject(p.id));
      card.querySelector('.btn-rename').addEventListener('click', async (e) => {
        e.stopPropagation();
        const nextName = prompt('输入新的中文题目名称：', p.label);
        if (!nextName || !nextName.trim()) return;
        const res = await api('/api/projects/save', { id: p.id, label: nextName.trim() });
        state.projects.custom = res.custom;
        if (state.activeProject?.id === p.id) {
          state.activeProject.label = nextName.trim();
          rememberActiveProject();
          document.getElementById('mode-badge').textContent = `原创题: ${state.activeProject.label}`;
        }
        renderProjectsPanel();
      });
      card.querySelector('.btn-clone').addEventListener('click', async (e) => {
        e.stopPropagation();
        await cloneCustomProject(p);
      });
      card.querySelector('.btn-del').addEventListener('click', async (e) => {
        e.stopPropagation();
        if (!confirm(`确定删除原创题「${p.label}」吗？`)) return;
        const res = await api('/api/projects/delete', { id: p.id });
        state.projects.custom = res.custom;
        if (state.activeProject?.kind === 'custom' && state.activeProject.id === p.id) {
          await loadPublicScene('libero-1');
        } else {
          renderProjectsPanel();
        }
        showToast(`已删除「${p.label}」`);
      });
      customBox.appendChild(card);
    }
  }

  // Public projects
  publicBox.innerHTML = '';
  for (const s of state.projects.public || []) {
    const isActive = state.activeProject?.kind === 'public' && state.activeProject.id === s.id;
    const card = document.createElement('div');
    card.className = `project-card ${isActive ? 'active' : ''}`;
    card.innerHTML = `
      <div class="project-card-top">
        <span class="project-card-title" title="${s.label}">${s.label}</span>
        <span class="badge small">${s.id}</span>
      </div>
      <div class="project-card-meta">
        <span>${s.suite} · ${s.max_steps} 步</span>
        <button class="btn btn-xs btn-fork">克隆为原创</button>
      </div>
    `;
    card.addEventListener('click', () => loadPublicScene(s.id));
    card.querySelector('.btn-fork').addEventListener('click', async (e) => {
      e.stopPropagation();
      await forkPublicToCustom(s.id, s.label);
    });
    publicBox.appendChild(card);
  }
}

async function loadCustomProject(projectId, skipConfirm = false) {
  if (!skipConfirm) await confirmDiscardOrSave();
  setLoading(true, `正在加载原创题 ${projectId}...`);
  try {
    const geometryCache = geometryAssetCacheRequest();
    const data = await api('/api/projects/load', {
      id: projectId,
      settle_steps: 20,
      ...geometryCache.body,
    });
    restoreCachedGeometryAssets(data, geometryCache.geometry);
    const proj = data.project;
    preserveActivePublicGeometry();
    state.activeProject = { kind: 'custom', id: proj.id, label: proj.label };
    state.dirty = false;
    clearHistory();
    rememberActiveProject();
    state.gripperClosed = false;
    syncGripperButton();
    buildGeometryFromMuJoCo(data);
    renderProjectsPanel();
    // Pre-fill export modal fields from this project
    document.getElementById('exp-asset-id').value = proj.id;
    document.getElementById('exp-label').value = proj.label;
    showToast(`已加载原创题「${proj.label}」`);
  } catch (err) {
    showToast('加载原创题失败: ' + err.message);
  } finally {
    setLoading(false);
  }
}

async function cloneCustomProject(p) {
  setLoading(true, `正在复制「${p.label}」...`);
  try {
    const loaded = await api('/api/projects/load', {
      id: p.id,
      settle_steps: 5,
      include_geometry: false,
    });
    const newId = `custom-${Date.now().toString(36)}`;
    const newLabel = `${p.label} (副本)`;
    const saved = await api('/api/projects/save', { id: newId, label: newLabel, spec: loaded.spec });
    state.projects.custom = saved.custom;
    await loadCustomProject(newId);
  } catch (err) {
    showToast('复制失败: ' + err.message);
  } finally {
    setLoading(false);
  }
}

async function forkPublicToCustom(sceneId, label) {
  setLoading(true, `正在克隆公开题 ${sceneId} 为原创题...`);
  try {
    const pub = await api('/api/load_public', {
      scene_id: sceneId,
      init_state_id: 0,
      include_geometry: false,
    });
    const newId = `custom-${sceneId}-${Date.now().toString(36).slice(-4)}`;
    const newLabel = `${label} (原创改版)`;
    const saved = await api('/api/projects/save', { id: newId, label: newLabel, spec: pub.spec });
    state.projects.custom = saved.custom;
    await loadCustomProject(newId);
    showToast(`已克隆为原创题「${newLabel}」`);
  } catch (err) {
    showToast('克隆失败: ' + err.message);
  } finally {
    setLoading(false);
  }
}

function syncGripperButton() {
  const btn = document.getElementById('btn-gripper-toggle');
  if (!btn) return;
  btn.textContent = state.gripperClosed ? '夹爪: 已闭合' : '夹爪: 已张开';
  btn.classList.toggle('btn-accent', state.gripperClosed);
}

async function loadPublicScene(sceneId, skipConfirm = false) {
  if (!skipConfirm) await confirmDiscardOrSave();
  const initId = Number(document.getElementById('init-state-input').value || 0);
  setLoading(true, `正在加载公开题 ${sceneId} (Init #${initId})...`);
  try {
    const currentPublic = state.activeProject?.kind === 'public'
      && state.sceneData?.geometry_key
      && state.sceneData?.geometry
      ? { key: state.sceneData.geometry_key, geometry: state.sceneData.geometry }
      : null;
    const targetScene = (state.projects.public || []).find((scene) => scene.id === sceneId);
    const expectedGeometryKey = targetScene ? `${targetScene.suite}:${targetScene.task_id}` : null;
    const cachedGeometry = currentPublic?.key === expectedGeometryKey
      ? currentPublic.geometry
      : inactivePublicGeometry?.key === expectedGeometryKey
        ? inactivePublicGeometry.geometry
        : null;
    const data = await api('/api/load_public', {
      scene_id: sceneId,
      init_state_id: initId,
      shadows: false,
      include_geometry: true,
      cached_geometry_key: cachedGeometry ? expectedGeometryKey : null,
    });
    if (!data.geometry && data.geometry_included === false
        && cachedGeometry && data.geometry_key === expectedGeometryKey) {
      data.geometry = cachedGeometry;
    }
    if (!data.geometry || !data.geometry_key) {
      throw new Error('公开题几何缓存不可用，请重新加载');
    }
    if (currentPublic && currentPublic.key !== data.geometry_key) {
      inactivePublicGeometry = currentPublic;
    } else if (inactivePublicGeometry?.key === data.geometry_key) {
      inactivePublicGeometry = null;
    }
    state.activeProject = { kind: 'public', id: sceneId, label: data.meta?.label || sceneId };
    state.dirty = false;
    clearHistory();
    rememberActiveProject();
    state.gripperClosed = false;
    syncGripperButton();
    buildGeometryFromMuJoCo(data);
    renderProjectsPanel();
    showToast(`已加载 ${data.meta?.label || sceneId}`);
  } catch (err) {
    showToast('加载失败: ' + err.message);
  } finally {
    setLoading(false);
  }
}

async function rebuildCustomScene(settleSteps = 20, opts = {}) {
  if (!state.spec) return;
  if (!state.spec.items?.length) {
    showToast('请先从左侧资产库至少添加 1 个物品');
    return;
  }
  setLoading(true, '正在按当前布局重建 MuJoCo 物理环境...');
  try {
    const jointOverrides = {};
    for (const j of state.sceneData?.joints || []) {
      jointOverrides[j.name] = j.value;
    }
    const specToSend = structuredClone(state.spec);
    if (!specToSend.joint_overrides) {
      specToSend.joint_overrides = jointOverrides;
    }

    const geometryCache = geometryAssetCacheRequest();
    const data = await api('/api/build_custom', {
      spec: specToSend,
      settle_steps: settleSteps,
      shadows: false,
      ...geometryCache.body,
    });
    restoreCachedGeometryAssets(data, geometryCache.geometry);
    preserveActivePublicGeometry();
    state.gripperClosed = false;
    syncGripperButton();
    buildGeometryFromMuJoCo(data);
    if (!opts.skipDirty) markDirty();
    showToast('物理环境重建完成');
  } catch (err) {
    showToast('重建失败: ' + err.message);
  } finally {
    setLoading(false);
  }
}

async function commitSelectedTransform() {
  if (!state.selectedName) return;
  const anchor = itemAnchors.get(state.selectedName);
  if (!anchor) return;
  const x = anchor.position.x;
  const y = anchor.position.y;
  const z = anchor.position.z;
  const q = anchor.quaternion;
  const yaw = quatToYaw(q);
  const quat = [q.w, q.x, q.y, q.z];

  try {
    const res = await api('/api/set_item_pose', {
      name: state.selectedName,
      x, y, z, yaw, quat,
      shadows: false,
    });
    applyStateUpdate(res);
    scheduleAutoSave();
  } catch (err) {
    showToast('更新位姿失败: ' + err.message);
  }
}

async function addAssetToScene(asset) {
  if (state.playMode) return;
  pushUndoSnapshot();
  if (!state.spec) {
    state.spec = {
      arena_id: document.getElementById('arena-select').value || 'tabletop',
      instruction: 'pick up the object and place it on the target',
      items: [],
      goals: [],
    };
  }
  // Generate unique name like ketchup_1, ketchup_2...
  let idx = 1;
  while (state.spec.items.some((i) => i.name === `${asset.type}_${idx}`)) idx++;
  const name = `${asset.type}_${idx}`;
  const zTable = state.sceneData?.arena?.table_offset?.[2] ?? 0.9;
  // Slightly stagger spawn position so items don't overlap
  const angle = (state.spec.items.length * 1.15) % (Math.PI * 2);
  const rad = 0.08 + (state.spec.items.length % 3) * 0.06;
  state.spec.items.push({
    name,
    type: asset.type,
    kind: asset.kind,
    x: Number((Math.cos(angle) * rad).toFixed(3)),
    y: Number((Math.sin(angle) * rad).toFixed(3)),
    z: Number((zTable + 0.04).toFixed(3)),
    yaw: asset.default_yaw || 0.0,
  });
  await rebuildCustomScene(20);
  selectItem(name);
  showToast(`已添加 ${asset.label} (${name})`);
}

// --- Continuous 20Hz Real-Time Teleop (SSE Stream + Input-Gated Control) ---
// Map physical KeyboardEvent.code -> canonical key so Windows Chinese IME / CapsLock never breaks controls
const TELEOP_CODE_TO_KEY = {
  KeyW: 'w',
  KeyS: 's',
  KeyA: 'a',
  KeyD: 'd',
  KeyR: 'r',
  KeyF: 'f',
  KeyQ: 'q',
  KeyE: 'e',
  KeyC: 'c',
  KeyZ: 'z',
  KeyX: 'x',
  ArrowLeft: 'arrowleft',
  ArrowRight: 'arrowright',
  ArrowUp: 'arrowup',
  ArrowDown: 'arrowdown',
};

function resolveTeleopKey(e) {
  return TELEOP_CODE_TO_KEY[e.code] || (e.key ? e.key.toLowerCase() : '');
}

const TELEOP_KEY_MAP = {
  w: { axis: 0, sign: -1, wasd: true },
  s: { axis: 0, sign: 1, wasd: true },
  a: { axis: 1, sign: -1, wasd: true },
  d: { axis: 1, sign: 1, wasd: true },
  r: { axis: 2, sign: 1, wasd: false },
  f: { axis: 2, sign: -1, wasd: false },
  arrowleft: { axis: 3, sign: -1, wasd: false },
  arrowright: { axis: 3, sign: 1, wasd: false },
  arrowup: { axis: 4, sign: -1, wasd: false },
  arrowdown: { axis: 4, sign: 1, wasd: false },
  q: { axis: 5, sign: 1, wasd: false },
  e: { axis: 5, sign: -1, wasd: false },
};

const teleopCtrl = {
  keys: new Set(),
  pointerAct: null,   // [dx, dy, dz, rx, ry, rz] while holding an on-screen button
  pointerWasd: false,
  pointerWait: false,
  shift: false,
  alt: false,
  lastSig: '',
  heartbeatTimer: null,
  sse: null,
};

function computeTeleopPayload() {
  const vec = [0, 0, 0, 0, 0, 0];
  const wasdSign = teleopCtrl.alt ? -1 : 1;

  for (const k of teleopCtrl.keys) {
    const m = TELEOP_KEY_MAP[k];
    if (!m) continue;
    vec[m.axis] += m.sign * (m.wasd ? wasdSign : 1);
  }
  if (teleopCtrl.pointerAct) {
    const pSign = teleopCtrl.pointerWasd && teleopCtrl.alt ? -1 : 1;
    for (let i = 0; i < 6; i++) {
      vec[i] += teleopCtrl.pointerAct[i] * pSign;
    }
  }
  const hasKbdOrPtr = vec.some((v) => v !== 0) || teleopCtrl.keys.has('c') || teleopCtrl.pointerWait;

  const gpActive = Boolean(gamepadMgr?.connected && gamepadMgr?.settings?.enabled);
  const gpOut = gpActive ? gamepadMgr.output : null;
  const hasGp = Boolean(gpOut && (gpOut.hasMotion || gpOut.wait || gpOut.levelEef));

  let speedScale = teleopCtrl.shift ? 0.25 : 1.0;
  let controlFrame = 'world';
  let levelEef = false;

  if (hasGp && !hasKbdOrPtr) {
    for (let i = 0; i < 3; i++) {
      vec[i] = gpOut.pos[i];
      vec[i + 3] = gpOut.rot[i];
    }
    speedScale = gpOut.speedScale;
    controlFrame = gpOut.controlFrame;
    levelEef = Boolean(gpOut.levelEef);
  } else if (hasGp && hasKbdOrPtr) {
    for (let i = 0; i < 3; i++) {
      vec[i] += gpOut.pos[i];
      vec[i + 3] += gpOut.rot[i];
    }
    speedScale = Math.min(speedScale, gpOut.speedScale);
    levelEef = Boolean(gpOut.levelEef);
  } else if (gpActive) {
    speedScale = gpOut.speedScale;
    controlFrame = gpOut.controlFrame;
  }

  // LIBERO box-bounded per-axis clamp [-1, 1] (no diagonal L2 normalization)
  for (let i = 0; i < 6; i++) {
    vec[i] = Math.max(-1, Math.min(1, vec[i]));
  }
  const wait = teleopCtrl.keys.has('c') || teleopCtrl.pointerWait || Boolean(gpOut?.wait);
  return {
    pos: vec.slice(0, 3),
    rot: vec.slice(3, 6),
    shift: Boolean(teleopCtrl.shift || gpOut?.precisionActive),
    speed_scale: speedScale,
    control_frame: controlFrame,
    level_eef: levelEef,
    gripper: state.gripperClosed ? 1.0 : -1.0,
    wait,
    cam_size: getDesiredCamSize(),
    driver_mode: Boolean(state.driverModeActive),
    epoch: state.playEpoch,
  };
}

function sendTeleopInput(force = false) {
  if (!state.playMode || state.busy || !state.sceneData) return;
  const payload = computeTeleopPayload();
  const sig = JSON.stringify(payload);
  const hasContinuous = payload.wait || payload.level_eef || payload.pos.some((v) => v !== 0) || payload.rot.some((v) => v !== 0);

  if (force || sig !== teleopCtrl.lastSig) {
    teleopCtrl.lastSig = sig;
    fetch('/api/teleop/input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: sig,
      keepalive: true,
    }).catch(() => {});
  }

  if (hasContinuous && !teleopCtrl.heartbeatTimer) {
    teleopCtrl.heartbeatTimer = setInterval(() => {
      if (!state.playMode || state.busy) {
        clearTeleopInput({ sendZero: false });
        return;
      }
      const p = computeTeleopPayload();
      const active = p.wait || p.level_eef || p.pos.some((v) => v !== 0) || p.rot.some((v) => v !== 0);
      if (!active) {
        clearInterval(teleopCtrl.heartbeatTimer);
        teleopCtrl.heartbeatTimer = null;
        return;
      }
      fetch('/api/teleop/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(p),
      }).catch(() => {});
    }, 150);
  } else if (!hasContinuous && teleopCtrl.heartbeatTimer) {
    clearInterval(teleopCtrl.heartbeatTimer);
    teleopCtrl.heartbeatTimer = null;
  }
}

function clearTeleopInput({ sendZero = true } = {}) {
  teleopCtrl.keys.clear();
  teleopCtrl.pointerAct = null;
  teleopCtrl.pointerWasd = false;
  teleopCtrl.pointerWait = false;
  teleopCtrl.shift = false;
  teleopCtrl.alt = false;
  teleopCtrl.lastSig = '';
  if (gamepadMgr) gamepadMgr.resetMotionState(false);
  if (teleopCtrl.heartbeatTimer) {
    clearInterval(teleopCtrl.heartbeatTimer);
    teleopCtrl.heartbeatTimer = null;
  }
  document.querySelectorAll('#teleop-controls .btn.holding').forEach((b) => b.classList.remove('holding'));
  if (sendZero && state.playMode && state.sceneData) {
    sendTeleopInput(true);
  }
}

function applyTeleopFrame(frame) {
  if (!state.playMode || !state.sceneData) return;
  if (typeof frame.play_epoch === 'number' && frame.play_epoch !== state.playEpoch) return;

  // Queue smooth 60 FPS interpolation targets for 3D bodies
  const now = performance.now();
  for (const [bid, pose] of Object.entries(frame.bodies || {})) {
    const grp = bodyGroups.get(bid);
    if (!grp) continue;
    let tr = bodyInterp.get(bid);
    if (!tr) {
      tr = {
        fromPos: grp.position.clone(),
        toPos: new THREE.Vector3(pose[0], pose[1], pose[2]),
        fromQuat: grp.quaternion.clone(),
        toQuat: new THREE.Quaternion(pose[4], pose[5], pose[6], pose[3]),
        startMs: now,
        durationMs: 55,
      };
      bodyInterp.set(bid, tr);
    } else {
      tr.fromPos.copy(grp.position);
      tr.toPos.set(pose[0], pose[1], pose[2]);
      tr.fromQuat.copy(grp.quaternion);
      tr.toQuat.set(pose[4], pose[5], pose[6], pose[3]);
      tr.startMs = now;
      tr.durationMs = 55;
    }
  }

  // Update cameras when attached
  if (frame.cameras?.agentview) {
    document.getElementById('cam-agentview').src = `data:image/jpeg;base64,${frame.cameras.agentview}`;
  }
  if (frame.cameras?.robot0_eye_in_hand) {
    document.getElementById('cam-wrist').src = `data:image/jpeg;base64,${frame.cameras.robot0_eye_in_hand}`;
  }

  state.sceneData.step_count = frame.step_count ?? state.sceneData.step_count;
  if (frame.robot) state.sceneData.robot = frame.robot;
  if (frame.goal_status) state.sceneData.goal_status = frame.goal_status;
  if (frame.play_stats) {
    state.sceneData.play_stats = frame.play_stats;
    recordMeasuredPlayRun(frame.play_stats);
  }

  if (frame.robot?.eef_pos) {
    const gq = frame.robot.gripper_qpos || [0.04, -0.04];
    const widthCm = ((Math.abs(gq[0]) + Math.abs(gq[1])) * 100).toFixed(1);
    document.getElementById('robot-eef-text').textContent =
      `EEF: [${frame.robot.eef_pos.map((v) => v.toFixed(2)).join(', ')}] · 夹爪 ${widthCm}cm`;
  }
  if (frame.play_history) {
    state.sceneData.play_history = frame.play_history;
  }
  document.getElementById('step-count-text').textContent = `Steps: ${frame.step_count ?? 0}`;
  updateTeleopStatePill(frame.teleop_state || 'paused');
  updateSaveReplayButtons(frame.step_count ?? 0);
  updatePlayHistoryButtons(state.sceneData.play_history);

  if (frame.goal_status) {
    renderGoalHud(frame.goal_status);
    if (state.driverModeActive) {
      renderDriverHeader();
    }
  }
  gamepadMgr?.onServerFrame(frame);
}

function connectTeleopStream() {
  disconnectTeleopStream();
  const es = new EventSource('/api/teleop/stream');
  es.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'tick') {
        applyTeleopFrame(msg);
      }
    } catch {}
  };
  teleopCtrl.sse = es;
}

function disconnectTeleopStream() {
  if (teleopCtrl.sse) {
    teleopCtrl.sse.close();
    teleopCtrl.sse = null;
  }
}

async function performPlayHistory(action) {
  if (!state.playMode || state.busy || !state.sceneData) return;
  const gpBusy = Boolean(gamepadMgr?.output?.hasMotion || gamepadMgr?.output?.wait || gamepadMgr?.output?.levelEef);
  if (teleopCtrl.keys.size > 0 || teleopCtrl.pointerAct || teleopCtrl.pointerWait || gpBusy || state.teleopState === 'moving' || state.teleopState === 'wait') {
    gamepadMgr?.triggerFeedback('historyBlocked');
    showToast('请先松手停表后再撤回 / 重做');
    return;
  }
  clearTeleopInput({ sendZero: false });
  const endpoint = action === 'undo' ? '/api/play/undo' : '/api/play/redo';
  state.busy = true;
  updatePlayHistoryButtons(state.sceneData?.play_history);
  try {
    const res = await api(endpoint, { cam_size: getDesiredCamSize() });
    if (res.noop) {
      updatePlayHistoryButtons(res.play_history);
      gamepadMgr?.triggerFeedback('historyBlocked');
      if (res.reason === 'moving') {
        showToast('请先松手停表后再撤回 / 重做');
      } else {
        showToast(action === 'undo' ? '已回到起点，没有可撤回的步骤' : '没有可重做的步骤');
      }
      return;
    }
    if (typeof res.gripper_closed === 'boolean') {
      state.gripperClosed = res.gripper_closed;
      syncGripperButton();
    }
    applyStateUpdate(res);
    updateTeleopStatePill('paused');
    teleopCtrl.lastSig = '';
    gamepadMgr?.resetSessionFeedback();
    gamepadMgr?.triggerFeedback('historyTick');
    const hist = res.play_history || {};
    if (action === 'undo') {
      showToast(`↶ 已撤回至 Step ${res.step_count ?? 0}（还可撤回 ${hist.undo_count ?? 0} 步）`);
    } else {
      showToast(`↷ 已重做至 Step ${res.step_count ?? 0}（还可重做 ${hist.redo_count ?? 0} 步）`);
    }
  } catch (err) {
    showToast((action === 'undo' ? '撤回' : '重做') + '失败: ' + err.message);
  } finally {
    state.busy = false;
    updateSaveReplayButtons(state.sceneData?.step_count ?? 0);
    updatePlayHistoryButtons(state.sceneData?.play_history);
  }
}

async function saveCurrentReplay() {
  if (!state.playMode || state.busy) return;
  const steps = state.sceneData?.step_count ?? 0;
  if (steps <= 0) {
    showToast('当前步数为 0，请先操作机械臂再保存回放');
    return;
  }
  clearTeleopInput({ sendZero: true });
  setLoading(true, `正在确定性重演 ${steps} 步并编码双视口水印 MP4 + JSONL 回放...`);
  try {
    const res = await api('/api/play/save_replay', {
      project_kind: state.activeProject?.kind || state.sceneData?.mode || 'public',
      project_id: state.activeProject?.id || state.sceneData?.meta?.scene_id || 'scene',
      project_label: state.activeProject?.label || state.sceneData?.meta?.label || 'scene',
    });
    const statusEl = document.getElementById('teleop-replay-status');
    const diffMm = ((res.summary?.replay_max_eef_diff_m ?? 0) * 1000).toFixed(2);
    const liveOk = Boolean(res.summary?.all_goals_satisfied);
    const repOk = Boolean(res.summary?.replay_verified_success);
    let verified = `✅ 复现一致 (最大误差 ${diffMm}mm)`;
    if (!res.summary?.replay_verified) {
      if (liveOk && !repOk) {
        verified = `❌ 回放复现失败：目标未一致达成 (最大误差 ${diffMm}mm)`;
      } else {
        verified = `⚠ 回放存在数值偏差 (最大误差 ${diffMm}mm)`;
      }
    }
    const mp4Info = res.files?.mp4 ? 'replay.mp4 + ' : '';
    if (statusEl) {
      statusEl.classList.remove('hidden');
      statusEl.textContent = `💾 已保存回放 (${steps} 步 · ${verified})：${res.replay_dir}/ (${mp4Info}trajectory-steps.jsonl + trajectory.json)`;
    }
    showToast(`回放已保存至 ${res.replay_dir}/ (${verified})`);
  } catch (err) {
    showToast('保存回放失败: ' + err.message);
  } finally {
    setLoading(false);
    updateTeleopStatePill('paused');
    updateSaveReplayButtons(state.sceneData?.step_count ?? 0);
    updatePlayHistoryButtons(state.sceneData?.play_history);
  }
}

// --- Raycast Picking ---
renderer.domElement.addEventListener('pointerdown', (e) => {
  pointerDownPos = { x: e.clientX, y: e.clientY };
});

renderer.domElement.addEventListener('pointerup', (e) => {
  if (!pointerDownPos) return;
  const dist = Math.hypot(e.clientX - pointerDownPos.x, e.clientY - pointerDownPos.y);
  pointerDownPos = null;
  if (dist > 5 || transform.dragging || state.playMode) return;

  const rect = renderer.domElement.getBoundingClientRect();
  pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
  pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
  raycaster.setFromCamera(pointer, camera);
  const hits = raycaster.intersectObjects(pickableMeshes, false);
  if (hits.length > 0 && hits[0].object.userData.itemName) {
    selectItem(hits[0].object.userData.itemName);
  } else {
    selectItem(null);
  }
});

// --- Event Bindings ---
for (const chkId of ['chk-driver-mode', 'chk-driver-mode-teleop']) {
  const el = document.getElementById(chkId);
  if (!el) continue;
  el.addEventListener('change', (e) => {
    const checked = e.target.checked;
    syncDriverModeCheckboxes(checked);
    if (state.playMode) {
      setDriverModeActive(checked, { refreshCameras: true });
      showToast(checked
        ? '已切换至驾驶员模式（128×128 双目视窗 + 键盘控制）'
        : '已退出驾驶员视图，恢复 3D 视口（仍处于试玩模式）');
    }
    if (typeof e.target.blur === 'function') e.target.blur();
  });
}

document.getElementById('btn-driver-exit-zen').addEventListener('click', () => {
  if (!state.driverModeActive) return;
  syncDriverModeCheckboxes(false);
  setDriverModeActive(false, { refreshCameras: true });
  showToast('已退出驾驶员视图，恢复 3D 视口（仍处于试玩模式）');
});

document.getElementById('btn-driver-undo')?.addEventListener('click', () => performPlayHistory('undo'));
document.getElementById('btn-play-undo')?.addEventListener('click', () => performPlayHistory('undo'));
document.getElementById('btn-driver-redo')?.addEventListener('click', () => performPlayHistory('redo'));
document.getElementById('btn-play-redo')?.addEventListener('click', () => performPlayHistory('redo'));
document.getElementById('btn-driver-save-replay')?.addEventListener('click', saveCurrentReplay);
document.getElementById('btn-play-save-replay')?.addEventListener('click', saveCurrentReplay);

document.getElementById('btn-driver-reset').addEventListener('click', () => {
  document.getElementById('btn-play-reset').click();
});

document.getElementById('btn-driver-stop').addEventListener('click', () => {
  document.getElementById('btn-play-stop').click();
});

document.getElementById('btn-play-start').addEventListener('click', async () => {
  if (!state.sceneData || state.busy) return;
  const wantDriver = state.driverModePref;
  const camSize = wantDriver || document.getElementById('chk-pixel-128').checked ? 128 : 256;
  setLoading(true, wantDriver ? '正在进入驾驶员模式 (128×128 选手视窗)...' : '正在冻结当前布局并进入 20Hz 实时试玩...');
  try {
    const res = await api('/api/play/start', { cam_size: camSize });
    state.gripperClosed = false;
    syncGripperButton();
    gamepadMgr?.resetSessionFeedback();
    document.getElementById('teleop-replay-status')?.classList.add('hidden');
    applyStateUpdate(res);
    syncGamepadCockpitUI();
    sendTeleopInput(true);
    if (document.activeElement && typeof document.activeElement.blur === 'function') {
      document.activeElement.blur();
    }
    showToast(wantDriver
      ? '已进入驾驶员模式：20Hz 实时遥操 + 128×128 双目视窗已就绪 (Esc 切回 3D)'
      : '已进入 20Hz 实时试玩模式（按住即走、松手停表，退出自动还原布局）');
  } catch (err) {
    showToast('进入试玩失败: ' + err.message);
  } finally {
    setLoading(false);
  }
});

document.getElementById('btn-play-reset').addEventListener('click', async () => {
  if (!state.playMode || state.busy) return;
  clearTeleopInput({ sendZero: true });
  setLoading(true, '正在瞬间恢复初始布局...');
  try {
    const res = await api('/api/play/reset', { cam_size: getDesiredCamSize() });
    state.gripperClosed = false;
    syncGripperButton();
    gamepadMgr?.resetSessionFeedback();
    document.getElementById('teleop-replay-status')?.classList.add('hidden');
    applyStateUpdate(res);
    updateTeleopStatePill('paused');
    syncGamepadCockpitUI();
    sendTeleopInput(true);
    if (document.activeElement && typeof document.activeElement.blur === 'function') {
      document.activeElement.blur();
    }
    showToast('已重开本局，所有物品与机械臂已复原');
  } catch (err) {
    showToast('重开失败: ' + err.message);
  } finally {
    setLoading(false);
  }
});

document.getElementById('btn-play-stop').addEventListener('click', async () => {
  if (!state.playMode || state.busy) return;
  clearTeleopInput({ sendZero: true });
  const restoreCamSize = (state.driverModeActive ? state.preDriverPixel128 : document.getElementById('chk-pixel-128').checked) ? 128 : 256;
  setLoading(true, '正在退出试玩并还原编辑布局...');
  try {
    const res = await api('/api/play/stop', { cam_size: restoreCamSize });
    state.gripperClosed = false;
    syncGripperButton();
    applyStateUpdate(res);
    showToast('已退出试玩，布局已完整还原至编辑模式');
  } catch (err) {
    showToast('退出试玩失败: ' + err.message);
  } finally {
    setLoading(false);
  }
});

document.getElementById('btn-open-projects').addEventListener('click', () => switchLeftTab('projects'));
document.getElementById('btn-proj-new').addEventListener('click', () => document.getElementById('btn-new-level-modal').click());
document.getElementById('init-state-input').addEventListener('change', () => {
  if (state.activeProject?.kind === 'public') {
    loadPublicScene(state.activeProject.id);
  }
});

document.querySelectorAll('.tab').forEach((tab) => {
  tab.addEventListener('click', () => switchLeftTab(tab.dataset.tab));
});

document.querySelectorAll('#asset-category-chips .chip').forEach((chip) => {
  chip.addEventListener('click', () => {
    document.querySelectorAll('#asset-category-chips .chip').forEach((c) => c.classList.remove('active'));
    chip.classList.add('active');
    state.assetCategory = chip.dataset.cat;
    renderAssetsLibrary();
  });
});

document.getElementById('asset-search').addEventListener('input', renderAssetsLibrary);

document.getElementById('btn-save-project').addEventListener('click', () => saveCurrentProject(false));
document.getElementById('btn-undo').addEventListener('click', performUndo);
document.getElementById('btn-redo').addEventListener('click', performRedo);

document.getElementById('btn-tool-translate').addEventListener('click', () => {
  transform.setMode('translate');
  document.getElementById('btn-tool-translate').classList.add('active');
  document.getElementById('btn-tool-rotate').classList.remove('active');
});

document.getElementById('btn-tool-rotate').addEventListener('click', () => {
  transform.setMode('rotate');
  document.getElementById('btn-tool-rotate').classList.add('active');
  document.getElementById('btn-tool-translate').classList.remove('active');
});

document.getElementById('btn-tool-space').addEventListener('click', (e) => {
  const next = transform.space === 'world' ? 'local' : 'world';
  transform.setSpace(next);
  e.target.textContent = next === 'world' ? '🌐 世界' : '📦 局部';
});

document.getElementById('btn-settle').addEventListener('click', async () => {
  pushUndoSnapshot();
  setLoading(true, '正在运行真实 MuJoCo 重力落稳...');
  try {
    const res = await api('/api/settle', {
      steps: 35,
      shadows: false,
    });
    applyStateUpdate(res);
    markDirty();
    showToast('物理落稳完成，坐标已同步（记得点「💾 保存」）');
  } catch (err) {
    showToast('落稳失败: ' + err.message);
  } finally {
    setLoading(false);
  }
});

document.getElementById('btn-new-level-modal').addEventListener('click', () => {
  document.getElementById('new-arena-select').value = document.getElementById('arena-select').value || 'tabletop';
  document.getElementById('new-level-modal').classList.remove('hidden');
});

document.getElementById('btn-new-empty').addEventListener('click', () => {
  document.getElementById('btn-new-level-modal').click();
});

document.getElementById('btn-create-level').addEventListener('click', async () => {
  const arenaId = document.getElementById('new-arena-select').value || 'tabletop';
  const tpl = document.getElementById('new-template-select').value;
  const label = document.getElementById('new-label-input').value.trim() || '原创关卡';
  const customInstr = document.getElementById('new-instr-input').value.trim();
  const arena = (state.catalog?.arenas || []).find((a) => a.id === arenaId);
  const z = (arena?.table_offset?.[2] ?? 0.9) + 0.03;

  const templates = {
    minimal: {
      instruction: customInstr || 'pick up the object and place it on the plate',
      items: [
        { name: 'plate_1', type: 'plate', kind: 'object', x: 0.05, y: 0.15, z, yaw: 0.0 },
      ],
      goals: [],
    },
    drawer: {
      instruction: customInstr || 'put the ketchup in the top drawer of the wooden cabinet',
      items: [
        { name: 'wooden_cabinet_1', type: 'wooden_cabinet', kind: 'fixture', x: 0.03, y: -0.27, z: z - 0.03, yaw: 2.7 },
        { name: 'ketchup_1', type: 'ketchup', kind: 'object', x: -0.10, y: 0.08, z, yaw: 0.0 },
        { name: 'cookies_1', type: 'cookies', kind: 'object', x: 0.08, y: 0.06, z, yaw: 0.0 },
      ],
      goals: [{ predicate: 'In', obj: 'ketchup_1', target: 'wooden_cabinet_1_top_region' }],
    },
    microwave: {
      instruction: customInstr || 'put the akita black bowl inside the microwave',
      items: [
        { name: 'microwave_1', type: 'microwave', kind: 'fixture', x: -0.15, y: -0.25, z: z - 0.03, yaw: 0.0 },
        { name: 'akita_black_bowl_1', type: 'akita_black_bowl', kind: 'object', x: 0.05, y: 0.08, z, yaw: 0.0 },
        { name: 'alphabet_soup_1', type: 'alphabet_soup', kind: 'object', x: 0.12, y: -0.05, z, yaw: 0.0 },
      ],
      goals: [{ predicate: 'In', obj: 'akita_black_bowl_1', target: 'microwave_1_heating_region' }],
    },
    basket: {
      instruction: customInstr || 'put the tomato sauce in the basket and put the butter on the wooden tray',
      items: [
        { name: 'basket_1', type: 'basket', kind: 'object', x: 0.0, y: 0.24, z, yaw: 0.0 },
        { name: 'wooden_tray_1', type: 'wooden_tray', kind: 'object', x: 0.05, y: -0.22, z, yaw: 0.0 },
        { name: 'tomato_sauce_1', type: 'tomato_sauce', kind: 'object', x: -0.12, y: 0.04, z, yaw: 0.0 },
        { name: 'butter_1', type: 'butter', kind: 'object', x: -0.10, y: -0.10, z, yaw: 0.0 },
      ],
      goals: [
        { predicate: 'In', obj: 'tomato_sauce_1', target: 'basket_1_contain_region' },
        { predicate: 'On', obj: 'butter_1', target: 'wooden_tray_1' },
      ],
    },
  };

  const chosen = templates[tpl] || templates.minimal;
  const newId = `custom-${Date.now().toString(36)}`;
  const spec = {
    arena_id: arenaId,
    label,
    instruction: chosen.instruction,
    items: chosen.items,
    goals: chosen.goals,
  };
  document.getElementById('new-level-modal').classList.add('hidden');
  setLoading(true, `正在创建并保存原创题「${label}」...`);
  try {
    const saved = await api('/api/projects/save', { id: newId, label, spec });
    state.projects.custom = saved.custom;
    await loadCustomProject(newId);
    switchLeftTab('hierarchy');
  } catch (err) {
    showToast('创建失败: ' + err.message);
  } finally {
    setLoading(false);
  }
});

document.getElementById('btn-ap-add').addEventListener('click', async () => {
  if (!state.previewingAsset) return;
  document.getElementById('asset-preview-modal').classList.add('hidden');
  await addAssetToScene(state.previewingAsset);
});

document.getElementById('arena-select').addEventListener('change', (e) => {
  if (!state.spec) return;
  pushUndoSnapshot();
  state.spec.arena_id = e.target.value;
  rebuildCustomScene(20);
});

// Inspector manual input edits
for (const id of ['insp-x', 'insp-y', 'insp-z', 'insp-roll', 'insp-pitch', 'insp-yaw']) {
  document.getElementById(id).addEventListener('change', async () => {
    if (!state.selectedName) return;
    pushUndoSnapshot();
    const x = Number(document.getElementById('insp-x').value);
    const y = Number(document.getElementById('insp-y').value);
    const z = Number(document.getElementById('insp-z').value);
    const roll = (Number(document.getElementById('insp-roll').value) * Math.PI) / 180;
    const pitch = (Number(document.getElementById('insp-pitch').value) * Math.PI) / 180;
    const yaw = (Number(document.getElementById('insp-yaw').value) * Math.PI) / 180;
    const anchor = itemAnchors.get(state.selectedName);
    if (anchor) {
      anchor.position.set(x, y, z);
      anchor.quaternion.setFromEuler(new THREE.Euler(roll, pitch, yaw, 'XYZ'));
    }
    await commitSelectedTransform();
  });
}

document.getElementById('btn-snap-table').addEventListener('click', async () => {
  if (!state.selectedName) return;
  pushUndoSnapshot();
  const zTable = state.sceneData?.arena?.table_offset?.[2] ?? 0.9;
  document.getElementById('insp-z').value = (zTable + 0.04).toFixed(3);
  const anchor = itemAnchors.get(state.selectedName);
  if (anchor) anchor.position.z = zTable + 0.04;
  await commitSelectedTransform();
});

document.getElementById('btn-dup-item').addEventListener('click', async () => {
  if (!state.selectedName || !state.spec) return;
  pushUndoSnapshot();
  const src = findSpecItem(state.selectedName);
  if (!src) return;
  let idx = 1;
  while (state.spec.items.some((i) => i.name === `${src.type}_${idx}`)) idx++;
  const clone = { ...src, name: `${src.type}_${idx}`, x: Number((src.x + 0.08).toFixed(3)) };
  state.spec.items.push(clone);
  await rebuildCustomScene(20);
  selectItem(clone.name);
});

function removeItemFromLocalView(name) {
  const rt = findRuntimeItem(name);
  if (rt) {
    const ids = rt.body_ids?.length ? rt.body_ids : (rt.body_id >= 0 ? [rt.body_id] : []);
    for (const bid of ids) {
      const bg = bodyGroups.get(String(bid));
      if (bg) {
        worldRoot.remove(bg);
        bg.traverse((obj) => {
          if (obj.geometry) obj.geometry.dispose();
          if (obj.material) obj.material.dispose();
        });
        bodyGroups.delete(String(bid));
      }
    }
  }
  const anchor = itemAnchors.get(name);
  if (anchor) {
    worldRoot.remove(anchor);
    itemAnchors.delete(name);
  }
  const lbl = labelElements.get(name);
  if (lbl) {
    lbl.remove();
    labelElements.delete(name);
  }
  for (let i = pickableMeshes.length - 1; i >= 0; i--) {
    if (pickableMeshes[i].userData?.itemName === name) {
      pickableMeshes.splice(i, 1);
    }
  }
  if (state.sceneData?.items) {
    state.sceneData.items = state.sceneData.items.filter((i) => i.name !== name);
  }
}

document.getElementById('btn-del-item').addEventListener('click', async () => {
  if (!state.selectedName || !state.spec || state.playMode || state.busy) return;
  pushUndoSnapshot();
  const name = state.selectedName;
  state.spec.items = state.spec.items.filter((i) => i.name !== name);
  state.spec.goals = (state.spec.goals || []).filter((g) => g.obj !== name && !g.target.startsWith(name));
  selectItem(null);
  removeItemFromLocalView(name);
  renderHierarchy();
  renderGoalsEditor();
  if (state.spec.items.length > 0) {
    await rebuildCustomScene(20);
  } else {
    markDirty();
    showToast(`已删除 ${name}（当前场景已无物品，可从左侧资产库添加）`);
  }
});

document.getElementById('btn-place-in').addEventListener('click', async () => {
  if (!state.selectedName || state.playMode || state.busy) return;
  const target = document.getElementById('insp-place-target').value;
  if (!target) {
    showToast('请先选择目标抽屉或容器');
    return;
  }
  pushUndoSnapshot();
  setLoading(true, `正在将 ${state.selectedName} 放入 ${target} 并物理落稳...`);
  try {
    const res = await api('/api/place_in_region', {
      name: state.selectedName,
      target,
      settle_steps: 20,
    });
    applyStateUpdate(res);
    markDirty();
    showToast(`已将 ${state.selectedName} 稳妥放入 ${target}，现在可以直接滑动抽屉关门`);
  } catch (err) {
    showToast('放入失败: ' + err.message);
  } finally {
    setLoading(false);
  }
});

document.getElementById('instruction-input').addEventListener('input', (e) => {
  if (!state.spec) return;
  state.spec.instruction = e.target.value;
  document.getElementById('task-name-preview').textContent =
    `task_name: ${normalizeTaskName(e.target.value) || '(请输入英文指令)'}`;
  syncGoalsToServer(false);
  scheduleAutoSave();
});

document.getElementById('btn-add-goal').addEventListener('click', () => {
  if (!state.spec || state.playMode) return;
  state.spec.goals = state.spec.goals || [];
  const items = state.spec.items || [];
  if (items.length < 2) {
    showToast('场景至少需要 2 个物品才能设置目标');
    return;
  }
  pushUndoSnapshot();
  const objItem = items.find((i) => i.kind !== 'fixture') || items[0];
  const targetOpts = getTargetOptionsForPredicate('On').filter((t) => !t.value.startsWith(objItem.name));
  const fallbackOpts = getTargetOptionsForPredicate('In').filter((t) => !t.value.startsWith(objItem.name));
  if (targetOpts.length) {
    state.spec.goals.push({ predicate: 'On', obj: objItem.name, target: targetOpts[0].value });
  } else if (fallbackOpts.length) {
    state.spec.goals.push({ predicate: 'In', obj: objItem.name, target: fallbackOpts[0].value });
  } else {
    state.spec.goals.push({ predicate: 'On', obj: items[0].name, target: items[1].name });
  }
  renderGoalsEditor();
  syncGoalsToServer(true);
  scheduleAutoSave();
});

// Teleop buttons: press-and-hold continuous 20Hz motion (Shift = 0.25x speed, Alt = invert WASD)
document.querySelectorAll('.teleop-grid [data-act]').forEach((btn) => {
  const actVec = btn.dataset.act.split(',').map(Number);
  const isWasd = btn.dataset.wasd === '1';

  const startHold = (e) => {
    if (!state.playMode) {
      showToast('请先点击顶部「▶ 试玩 (Play)」再操作机械臂');
      return;
    }
    if (state.busy || !state.sceneData) return;
    e.preventDefault();
    teleopCtrl.shift = Boolean(e.shiftKey);
    teleopCtrl.alt = Boolean(e.altKey);
    updatePrecisionBadge(teleopCtrl.shift);
    updateAltUninvertBadge(teleopCtrl.alt);
    teleopCtrl.pointerAct = actVec;
    teleopCtrl.pointerWasd = isWasd;
    btn.classList.add('holding');
    sendTeleopInput(true);
  };

  const stopHold = () => {
    if (teleopCtrl.pointerAct === actVec) {
      teleopCtrl.pointerAct = null;
      teleopCtrl.pointerWasd = false;
      btn.classList.remove('holding');
      sendTeleopInput(true);
    }
  };

  btn.addEventListener('pointerdown', startHold);
  btn.addEventListener('pointerup', stopHold);
  btn.addEventListener('pointerleave', stopHold);
  btn.addEventListener('pointercancel', stopHold);
});

document.getElementById('btn-gripper-toggle').addEventListener('click', () => {
  if (!state.playMode) {
    showToast('请先点击顶部「▶ 试玩 (Play)」再操作机械臂');
    return;
  }
  if (state.busy || !state.sceneData) return;
  state.gripperClosed = !state.gripperClosed;
  syncGripperButton();
  sendTeleopInput(true);
});

{
  const waitBtn = document.getElementById('btn-wait-step');
  const startWait = (e) => {
    if (!state.playMode) {
      showToast('请先点击顶部「▶ 试玩 (Play)」再操作机械臂');
      return;
    }
    if (state.busy || !state.sceneData) return;
    e.preventDefault();
    teleopCtrl.pointerWait = true;
    waitBtn.classList.add('holding');
    sendTeleopInput(true);
  };
  const stopWait = () => {
    if (teleopCtrl.pointerWait) {
      teleopCtrl.pointerWait = false;
      waitBtn.classList.remove('holding');
      sendTeleopInput(true);
    }
  };
  waitBtn.addEventListener('pointerdown', startWait);
  waitBtn.addEventListener('pointerup', stopWait);
  waitBtn.addEventListener('pointerleave', stopWait);
  waitBtn.addEventListener('pointercancel', stopWait);
}

document.getElementById('chk-robot').addEventListener('change', (e) => {
  worldRoot.traverse((obj) => {
    if (obj.userData?.isRobot) obj.visible = e.target.checked;
  });
});

document.getElementById('chk-pixel-128').addEventListener('change', (e) => {
  const use128 = e.target.checked;
  applyPixel128Class(use128);
  refreshCamerasNow(use128 ? 128 : 256);
  if (state.playMode) sendTeleopInput(true);
});

// Shift "breath-hold" precision & Alt WASD un-invert indicators
function updatePrecisionBadge(isShift) {
  const active = Boolean(state.playMode && isShift);
  const el = document.getElementById('precision-badge');
  if (el) el.classList.toggle('hidden', !active);
  document.body.classList.toggle('shift-precision', active);
  const banner = document.getElementById('driver-shift-banner');
  if (banner) {
    banner.innerHTML = active
      ? '🎯 <strong>屏息降速已激活 ×0.25</strong> · 释放 Shift 恢复常规速度'
      : '<kbd>Shift</kbd> 按住屏息降速 ×0.25';
  }
}

function updateAltUninvertBadge(isAlt) {
  const active = Boolean(state.playMode && isAlt);
  const el = document.getElementById('alt-invert-badge');
  if (el) el.classList.toggle('hidden', !active);
  document.body.classList.toggle('alt-uninvert', active);
  const banner = document.getElementById('driver-alt-banner');
  if (banner) {
    banner.innerHTML = active
      ? '⇄ <strong>WASD 反转已生效</strong> · 释放 Alt 恢复'
      : '<kbd>Alt</kbd> 按住反转 WASD';
  }
}

window.addEventListener('keyup', (e) => {
  if (e.key === 'Shift') {
    teleopCtrl.shift = false;
    updatePrecisionBadge(false);
    if (state.playMode) sendTeleopInput(false);
  }
  if (e.key === 'Alt') {
    if (state.playMode) e.preventDefault();
    teleopCtrl.alt = false;
    updateAltUninvertBadge(false);
    if (state.playMode) sendTeleopInput(false);
  }
  const k = resolveTeleopKey(e);
  if (teleopCtrl.keys.has(k)) {
    teleopCtrl.keys.delete(k);
    if (state.playMode) sendTeleopInput(false);
  }
});

window.addEventListener('blur', () => {
  clearTeleopInput({ sendZero: true });
  updatePrecisionBadge(false);
  updateAltUninvertBadge(false);
});

document.addEventListener('visibilitychange', () => {
  if (document.hidden && state.playMode) {
    clearTeleopInput({ sendZero: true });
    updatePrecisionBadge(false);
    updateAltUninvertBadge(false);
  }
});

// Keyboard shortcuts
window.addEventListener('keydown', (e) => {
  if (e.key === 'Shift') {
    teleopCtrl.shift = true;
    updatePrecisionBadge(true);
    if (state.playMode) sendTeleopInput(false);
  }
  if (e.key === 'Alt') {
    if (state.playMode) e.preventDefault();
    teleopCtrl.alt = true;
    updateAltUninvertBadge(true);
    if (state.playMode) sendTeleopInput(false);
  }
  // Ctrl+S / Ctrl+Z / Ctrl+Y work globally in Edit Mode (even if focus is on buttons)
  if ((e.ctrlKey || e.metaKey) && !state.playMode) {
    const k = e.key.toLowerCase();
    if (k === 's') {
      e.preventDefault();
      saveCurrentProject(false);
      return;
    }
    if (!['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)) {
      if (k === 'z' && !e.shiftKey) {
        e.preventDefault();
        performUndo();
        return;
      }
      if (k === 'y' || (k === 'z' && e.shiftKey)) {
        e.preventDefault();
        performRedo();
        return;
      }
    }
  }
  if (isTextEditingElement(document.activeElement)) return;
  if (document.getElementById('gamepad-settings-dialog')?.open) return;
  if (state.playMode && state.driverModeActive && e.key === 'Escape') {
    e.preventDefault();
    syncDriverModeCheckboxes(false);
    setDriverModeActive(false, { refreshCameras: true });
    showToast('已退出驾驶员视图，恢复 3D 视口（仍处于试玩模式）');
    return;
  }
  if (state.playMode && document.getElementById('chk-kbd-teleop').checked) {
    const k = resolveTeleopKey(e);
    if (TELEOP_KEY_MAP[k] || k === 'c') {
      e.preventDefault();
      teleopCtrl.shift = Boolean(e.shiftKey);
      teleopCtrl.alt = Boolean(e.altKey);
      updatePrecisionBadge(teleopCtrl.shift);
      updateAltUninvertBadge(teleopCtrl.alt);
      if (!teleopCtrl.keys.has(k)) {
        teleopCtrl.keys.add(k);
        sendTeleopInput(false);
      }
      return;
    }
    if (e.code === 'Space') {
      e.preventDefault();
      if (!e.repeat && !state.busy && state.sceneData) {
        state.gripperClosed = !state.gripperClosed;
        syncGripperButton();
        sendTeleopInput(true);
      }
      return;
    }
    if (k === 'z' || k === 'x') {
      e.preventDefault();
      if (!e.repeat) {
        performPlayHistory(k === 'z' ? 'undo' : 'redo');
      }
      return;
    }
  } else if (!state.playMode) {
    if (e.key.toLowerCase() === 'w') document.getElementById('btn-tool-translate').click();
    if (e.key.toLowerCase() === 'e') document.getElementById('btn-tool-rotate').click();
    if (e.key === 'Escape') selectItem(null);
  }
});

// Modals
document.querySelectorAll('[data-close]').forEach((btn) => {
  btn.addEventListener('click', () => {
    document.getElementById(btn.dataset.close).classList.add('hidden');
  });
});

document.getElementById('btn-hd-modal').addEventListener('click', async () => {
  const modal = document.getElementById('hd-modal');
  const sel = document.getElementById('hd-cam-select');
  const cams = state.sceneData?.geometry?.available_cameras || ['agentview', 'frontview', 'birdview', 'sideview', 'robot0_eye_in_hand'];
  sel.innerHTML = cams.map((c) => `<option value="${c}">${c}</option>`).join('');
  sel.value = 'agentview';
  modal.classList.remove('hidden');
  await renderHdCamera();
});

async function renderHdCamera() {
  const cam = document.getElementById('hd-cam-select').value;
  const size = Number(document.getElementById('hd-size-select').value);
  setLoading(true, `正在渲染 ${cam} (${size}×${size})...`);
  try {
    const res = await api('/api/render_camera', {
      camera_name: cam,
      size,
      shadows: false,
    });
    document.getElementById('hd-img').src = `data:image/jpeg;base64,${res.image_jpeg_base64}`;
  } catch (err) {
    showToast('渲染失败: ' + err.message);
  } finally {
    setLoading(false);
  }
}
document.getElementById('btn-render-hd').addEventListener('click', renderHdCamera);

function getMeasuredRefStepsForCurrentScene() {
  const run = state.lastPlayRun;
  if (!run || run.projectKey !== getCurrentProjectKey() || !(run.totalSteps > 0)) return null;
  const goalsLen = Math.max(1, state.spec?.goals?.length || 1);
  const sharedStep = Math.max(1, Math.round(Number(run.allAttainmentStep || run.totalSteps)));
  const vals = Array(goalsLen).fill(sharedStep);
  return { vals, run };
}

function syncFillMeasuredStepsButton() {
  const btn = document.getElementById('btn-fill-measured-steps');
  if (!btn) return;
  const info = getMeasuredRefStepsForCurrentScene();
  if (!info) {
    btn.classList.add('hidden');
    return;
  }
  const tag = info.run.allGoalsSatisfied ? '通关实测' : '上次实测';
  btn.textContent = `⚡ 填入${tag}: ${info.vals.join(', ')}`;
  btn.classList.remove('hidden');
}

document.getElementById('btn-fill-measured-steps')?.addEventListener('click', () => {
  const info = getMeasuredRefStepsForCurrentScene();
  if (!info) {
    showToast('当前题目暂无试玩实测步数');
    return;
  }
  document.getElementById('exp-ref-steps').value = info.vals.join(', ');
  const maxInput = document.getElementById('exp-max-steps');
  const maxRef = Math.max(...info.vals);
  if (maxInput && Number(maxInput.value) < Math.ceil(maxRef * 1.5)) {
    const suggestedMax = Math.ceil((maxRef * 1.5) / 50) * 50;
    showToast(`已填入实测 reference_steps: ${info.vals.join(', ')}（提示：建议 max_steps ≥ ${suggestedMax}）`);
  } else {
    showToast(`已填入实测 reference_steps: ${info.vals.join(', ')}`);
  }
});

document.getElementById('btn-export-modal').addEventListener('click', () => {
  document.getElementById('export-result').classList.add('hidden');
  const goalsLen = Math.max(1, state.spec?.goals?.length || 1);
  document.getElementById('exp-ref-steps').value =
    goalsLen === 1 ? '700' : Array(goalsLen).fill('1100').join(', ');
  syncFillMeasuredStepsButton();
  document.getElementById('export-modal').classList.remove('hidden');
});

document.getElementById('btn-capture-state').addEventListener('click', async () => {
  try {
    const res = await api('/api/capture_state', { clear: false });
    document.getElementById('exp-states-count').textContent = `已保存: ${res.saved_states_count} 组`;
    showToast(`已捕获当前物理状态（共 ${res.saved_states_count} 组）`);
  } catch (err) {
    showToast('捕获失败: ' + err.message);
  }
});

document.getElementById('btn-do-export').addEventListener('click', async () => {
  const baseVal = document.getElementById('exp-base').value.split(':');
  const refSteps = document.getElementById('exp-ref-steps').value
    .split(',')
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n) && n > 0);
  setLoading(true, '正在导出私题包并执行官方代码校验...');
  try {
    if (state.activeProject?.kind === 'custom' && state.dirty) {
      await saveCurrentProject(true);
    }
    const res = await api('/api/export_pack', {
      asset_id: document.getElementById('exp-asset-id').value.trim(),
      label: document.getElementById('exp-label').value.trim(),
      suite: baseVal[0],
      task_id: Number(baseVal[1]),
      pack_dir: document.getElementById('exp-pack-dir').value.trim(),
      max_steps: Number(document.getElementById('exp-max-steps').value),
      reference_steps: refSteps,
      seed: Number(document.getElementById('exp-seed').value),
      instruction: state.spec?.instruction || '',
      goals: state.spec?.goals || [],
      use_current_state_only: false,
    });
    const out = document.getElementById('export-result');
    out.classList.remove('hidden');
    out.textContent =
      `✅ 官方校验全部通过！(validate_scenarios + load_scene_asset + create_environment + native_goals)\n\n` +
      `Asset ID: ${res.exported.asset_id}\n` +
      `Task Name: ${res.exported.task_name}\n` +
      `BDDL: ${res.exported.bddl_path}\n` +
      `States (.npy): ${res.exported.states_path} (${res.exported.num_states} 组状态, dim=${res.verification.state_dim})\n` +
      `Manifest: ${res.exported.manifest_path}\n` +
      `测试场景文件: ${res.exported.scenes_path}\n` +
      `初始目标状态: ${JSON.stringify(res.verification.initial_targets)} (check_success=${res.verification.check_success})`;
    showToast('导出并校验通过！');
  } catch (err) {
    const out = document.getElementById('export-result');
    out.classList.remove('hidden');
    out.textContent = '❌ 导出或校验失败:\n' + err.message;
  } finally {
    setLoading(false);
  }
});

// --- Xbox / XInput Gamepad Integration & Settings Dialog ---
const gpDialog = document.getElementById('gamepad-settings-dialog');

function isAnyModalOpen() {
  if (gpDialog?.open) return true;
  return Boolean(document.querySelector('.modal:not(.hidden)'));
}

const gamepadMgr = new GamepadTeleopManager({
  onConnectionChange: (connected, deviceName) => {
    syncGamepadCockpitUI();
    syncGamepadDialogUI();
    if (connected) {
      showToast(`🎮 已连接手柄：${deviceName.split('(')[0].trim() || 'Xbox / XInput'}`);
    } else {
      showToast('🎮 手柄已断开连接');
    }
  },
  onMotionUpdate: (force) => {
    sendTeleopInput(Boolean(force));
  },
  onToggleGripper: () => {
    if (!state.playMode || state.busy || !state.sceneData) return state.gripperClosed;
    state.gripperClosed = !state.gripperClosed;
    syncGripperButton();
    sendTeleopInput(true);
    return state.gripperClosed;
  },
  onHistory: (action) => {
    performPlayHistory(action);
  },
  onToggleDriverMode: () => {
    if (!state.playMode || state.busy) return;
    const next = !state.driverModeActive;
    syncDriverModeCheckboxes(next);
    setDriverModeActive(next, { refreshCameras: true });
    showToast(next
      ? '🎮 已切换至驾驶员双目模式（128×128）'
      : '🎮 已退出驾驶员视图，恢复 3D 视口');
  },
  onResetEpisode: () => {
    if (state.playMode && !state.busy) {
      document.getElementById('btn-play-reset')?.click();
    }
  },
  onSaveReplay: () => {
    if (state.playMode && !state.busy) {
      saveCurrentReplay();
    }
  },
  onResetProgress: (progress) => {
    const wrap = document.getElementById('gp-reset-progress-wrap');
    const bar = document.getElementById('gp-reset-progress');
    if (!wrap || !bar) return;
    const active = progress > 0.02;
    wrap.classList.toggle('hidden', !active);
    bar.value = Math.round(progress * 100);
  },
  onHudUpdate: () => {
    syncGamepadCockpitUI();
  },
  onPreviewUpdate: (preview) => {
    renderGamepadLivePreview(preview);
  },
});

function syncGamepadCockpitUI() {
  const active = Boolean(gamepadMgr.connected && gamepadMgr.settings.enabled);
  const frame = gamepadMgr.getEffectiveControlFrame();

  document.body.classList.toggle('gamepad-active', active);
  if (active) {
    document.body.dataset.gpFrame = frame;
  } else {
    delete document.body.dataset.gpFrame;
  }

  for (const id of ['btn-gamepad-settings', 'btn-driver-gamepad']) {
    const btn = document.getElementById(id);
    if (!btn) continue;
    btn.classList.toggle('connected', gamepadMgr.connected);
    btn.textContent = gamepadMgr.connected
      ? (gamepadMgr.settings.enabled ? '🎮 已连接' : '🎮 已停用')
      : '🎮 手柄';
  }

  const presetMeta = GAMEPAD_PRESETS[gamepadMgr.settings.preset] || GAMEPAD_PRESETS.paddle_pro;
  const presetPill = document.getElementById('gp-pill-preset');
  if (presetPill) presetPill.textContent = `🎮 ${presetMeta.shortName}`;

  const framePill = document.getElementById('gp-pill-frame');
  if (framePill) {
    framePill.classList.remove('frame-world', 'frame-wrist-horiz', 'frame-wrist-3d', 'frame-wrist-cockpit');
    if (frame === 'wrist_cockpit') {
      framePill.classList.add('frame-wrist-cockpit');
      framePill.textContent = '🚀 右屏驾驶舱';
    } else if (frame === 'wrist_horiz') {
      framePill.classList.add('frame-wrist-horiz');
      framePill.textContent = '→ 右屏水平随动';
    } else if (frame === 'wrist_3d') {
      framePill.classList.add('frame-wrist-3d');
      framePill.textContent = '→ 右屏 3D 飞行';
    } else {
      framePill.classList.add('frame-world');
      framePill.textContent = gamepadMgr.settings.preset === 'outer_wilds' ? '← 左屏着陆视角' : '← 左屏外部系';
    }
  }

  const speedPill = document.getElementById('gp-pill-speed');
  if (speedPill) {
    const prec = gamepadMgr.precisionLocked || gamepadMgr.precisionMomentary;
    const eff = gamepadMgr.getEffectiveSpeedScale();
    speedPill.classList.toggle('precision-on', prec);
    speedPill.textContent = prec
      ? `🎯 屏息 ×${eff.toFixed(2)}`
      : `⚡ 速度 ×${eff.toFixed(2)}`;
  }

  const alertPill = document.getElementById('gp-pill-alert');
  if (alertPill) {
    if (gamepadMgr.output.levelEef) {
      alertPill.textContent = '📐 垂直回正中';
      alertPill.classList.remove('hidden');
    } else if (gamepadMgr.rollLayerActive) {
      alertPill.textContent = gamepadMgr.settings.preset === 'outer_wilds' ? '↻ Roll 模式' : '↻ Roll 模拟层';
      alertPill.classList.remove('hidden');
    } else {
      alertPill.classList.add('hidden');
    }
  }

  if (state.driverModeActive) {
    updateCameraCaptions(true);
  }
}

function renderGamepadPresetCards() {
  const container = document.getElementById('gp-preset-cards');
  if (!container) return;
  const cur = gamepadMgr.settings.preset;
  container.innerHTML = Object.values(GAMEPAD_PRESETS).map((p) => `
    <label class="gp-preset-card ${p.id === cur ? 'selected' : ''}">
      <div class="gp-preset-card-top">
        <input type="radio" name="gp-preset" value="${p.id}" ${p.id === cur ? 'checked' : ''} />
        <span>${p.name}</span>
      </div>
      <div class="gp-preset-card-desc">${p.summary}</div>
    </label>
  `).join('');

  container.querySelectorAll('input[name="gp-preset"]').forEach((radio) => {
    radio.addEventListener('change', (e) => {
      if (!e.target.checked) return;
      gamepadMgr.updateSettings({ preset: e.target.value });
      syncGamepadDialogUI();
    });
  });
}

function renderGamepadKeymapTable() {
  const el = document.getElementById('gp-keymap-preview');
  if (!el) return;
  const preset = GAMEPAD_PRESETS[gamepadMgr.settings.preset] || GAMEPAD_PRESETS.paddle_pro;
  const axisHtml = preset.rows.map(([k, v]) => `
    <div class="gp-keymap-row"><span class="gp-keymap-key">${k}</span><span>${v}</span></div>
  `).join('');
  const sharedHtml = GAMEPAD_SHARED_ROWS.map(([k, v]) => `
    <div class="gp-keymap-row"><span class="gp-keymap-key">${k}</span><span>${v}</span></div>
  `).join('');
  el.innerHTML = `${axisHtml}<hr class="gp-keymap-sep" />${sharedHtml}`;
}

function syncGamepadDialogUI() {
  const s = gamepadMgr.settings;
  const badge = document.getElementById('gp-dlg-conn-badge');
  const devName = document.getElementById('gp-dlg-device-name');
  if (badge) {
    badge.textContent = gamepadMgr.connected ? '已连接' : '未连接';
    badge.style.color = gamepadMgr.connected ? '#8ef5a4' : '';
    badge.style.borderColor = gamepadMgr.connected ? 'var(--success)' : '';
  }
  if (devName) {
    if (gamepadMgr.connected) {
      const rumbleHint = gamepadMgr.supportsRumble ? '支持双马达震动' : '当前浏览器不支持震动 API';
      devName.textContent = `${gamepadMgr.gamepadId} · ${rumbleHint}`;
    } else {
      devName.textContent = '插入或蓝牙连接 Xbox / XInput 手柄后，轻按任意键唤醒';
    }
  }

  const setVal = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.value = String(val);
  };
  const setChk = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.checked = Boolean(val);
  };

  setChk('gp-set-enabled', s.enabled);
  setVal('gp-set-rumble', s.rumbleLevel);
  setVal('gp-set-base-speed', s.baseSpeedIdx);
  const dzPct = Math.round(s.deadzone * 100);
  setVal('gp-set-deadzone', dzPct);
  const dzLabel = document.getElementById('gp-deadzone-val');
  if (dzLabel) dzLabel.textContent = `${dzPct}%`;
  setChk('gp-set-squircle', s.squircle);
  setChk('gp-set-invert-z', s.invertZ);
  setChk('gp-set-invert-pitch', s.invertPitch);
  setVal('gp-set-lb-role', s.paddleLbRole);

  const lbRoleWrap = document.getElementById('gp-lb-role-wrap');
  if (lbRoleWrap) lbRoleWrap.classList.toggle('hidden', s.preset !== 'paddle_pro');

  const testBtn = document.getElementById('btn-gp-test-rumble');
  if (testBtn) testBtn.disabled = !gamepadMgr.connected || !gamepadMgr.supportsRumble;

  renderGamepadPresetCards();
  renderGamepadKeymapTable();
}

function renderGamepadLivePreview(preview) {
  if (!gpDialog?.open) return;
  const moveDot = (id, x, y) => {
    const dot = document.getElementById(id);
    if (!dot) return;
    dot.style.left = `${50 + x * 38}%`;
    dot.style.top = `${50 + y * 38}%`;
  };
  moveDot('gp-dot-ls', preview.ls[0], preview.ls[1]);
  moveDot('gp-dot-rs', preview.rs[0], preview.rs[1]);
  const ltBar = document.getElementById('gp-bar-lt');
  const rtBar = document.getElementById('gp-bar-rt');
  if (ltBar) ltBar.value = Math.round(preview.lt * 100);
  if (rtBar) rtBar.value = Math.round(preview.rt * 100);
  document.getElementById('gp-ind-lb')?.classList.toggle('active', Boolean(preview.lb));
  document.getElementById('gp-ind-rb')?.classList.toggle('active', Boolean(preview.rb));
}

function openGamepadSettingsDialog() {
  if (!gpDialog) return;
  clearTeleopInput({ sendZero: true });
  syncGamepadDialogUI();
  if (!gpDialog.open) gpDialog.showModal();
}

for (const id of ['btn-gamepad-settings', 'btn-driver-gamepad', 'gp-pill-preset']) {
  document.getElementById(id)?.addEventListener('click', openGamepadSettingsDialog);
}

document.getElementById('btn-gp-dlg-close')?.addEventListener('click', () => {
  gpDialog?.close();
});

// Fallback light-dismiss for browsers without native <dialog closedby="any">
if (gpDialog && !('closedBy' in HTMLDialogElement.prototype)) {
  const isOutside = (e) => {
    const r = gpDialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  let pressedOutside = false;
  gpDialog.addEventListener('pointerdown', (e) => { pressedOutside = isOutside(e); });
  gpDialog.addEventListener('pointerup', (e) => {
    if (pressedOutside && isOutside(e)) gpDialog.close();
  });
}

gpDialog?.addEventListener('close', () => {
  gpDialog.returnValue = '';
  syncGamepadCockpitUI();
  if (state.playMode) sendTeleopInput(true);
});

document.getElementById('gp-set-enabled')?.addEventListener('change', (e) => {
  gamepadMgr.updateSettings({ enabled: e.target.checked });
  syncGamepadDialogUI();
});
document.getElementById('gp-set-rumble')?.addEventListener('change', (e) => {
  gamepadMgr.updateSettings({ rumbleLevel: e.target.value });
  if (e.target.value !== 'off' && gamepadMgr.connected) gamepadMgr.triggerFeedback('precisionToggle');
});
document.getElementById('gp-set-base-speed')?.addEventListener('change', (e) => {
  gamepadMgr.updateSettings({ baseSpeedIdx: Number(e.target.value) });
});
document.getElementById('gp-set-deadzone')?.addEventListener('input', (e) => {
  const pct = Number(e.target.value);
  const lbl = document.getElementById('gp-deadzone-val');
  if (lbl) lbl.textContent = `${pct}%`;
  gamepadMgr.updateSettings({ deadzone: pct / 100 });
});
document.getElementById('gp-set-squircle')?.addEventListener('change', (e) => {
  gamepadMgr.updateSettings({ squircle: e.target.checked });
});
document.getElementById('gp-set-invert-z')?.addEventListener('change', (e) => {
  gamepadMgr.updateSettings({ invertZ: e.target.checked });
});
document.getElementById('gp-set-invert-pitch')?.addEventListener('change', (e) => {
  gamepadMgr.updateSettings({ invertPitch: e.target.checked });
});
document.getElementById('gp-set-lb-role')?.addEventListener('change', (e) => {
  gamepadMgr.updateSettings({ paddleLbRole: e.target.value });
});
document.getElementById('btn-gp-test-rumble')?.addEventListener('click', () => {
  gamepadMgr.testRumble();
});
document.getElementById('btn-gp-calibrate')?.addEventListener('click', () => {
  const ok = gamepadMgr.calibrateCenter();
  showToast(ok ? '已重新校准摇杆静置零点' : '未检测到已连接的手柄');
});
document.getElementById('btn-gp-reset-defaults')?.addEventListener('click', () => {
  gamepadMgr.resetDefaults();
  syncGamepadDialogUI();
  showToast('已恢复手柄默认设置');
});

syncGamepadCockpitUI();

// --- Render Loop & 3D Labels ---
const tmpVec = new THREE.Vector3();
function animate() {
  requestAnimationFrame(animate);

  // Poll Xbox/XInput gamepad at 60Hz even in Driver Mode (before 3D render early return!)
  gamepadMgr.poll(performance.now(), {
    canTeleop: Boolean(state.playMode && !state.busy && state.sceneData && !document.hidden),
    modalOpen: isAnyModalOpen(),
  });

  if (state.driverModeActive) return;

  // Smooth 60 FPS pose interpolation between 20Hz MuJoCo SSE frames
  if (state.playMode && bodyInterp.size > 0) {
    const now = performance.now();
    for (const [bid, tr] of bodyInterp.entries()) {
      const grp = bodyGroups.get(bid);
      if (!grp) continue;
      const alpha = tr.durationMs > 0 ? Math.min(1, (now - tr.startMs) / tr.durationMs) : 1;
      grp.position.lerpVectors(tr.fromPos, tr.toPos, alpha);
      grp.quaternion.slerpQuaternions(tr.fromQuat, tr.toQuat, alpha);
    }
    // Keep 3D item labels smoothly attached to lifted/moved objects
    for (const it of state.sceneData?.items || []) {
      const grp = bodyGroups.get(String(it.body_id));
      const anchor = itemAnchors.get(it.name);
      if (grp && anchor) {
        anchor.position.copy(grp.position);
      }
    }
  }

  orbit.update();
  renderer.render(scene, camera);

  const showLabels = document.getElementById('chk-labels').checked;
  const w = viewportEl.clientWidth;
  const h = viewportEl.clientHeight;
  for (const [name, lbl] of labelElements.entries()) {
    if (!showLabels) {
      lbl.style.display = 'none';
      continue;
    }
    const anchor = itemAnchors.get(name);
    if (!anchor) continue;
    tmpVec.copy(anchor.position);
    tmpVec.z += 0.08;
    tmpVec.project(camera);
    if (tmpVec.z > 1) {
      lbl.style.display = 'none';
    } else {
      lbl.style.display = 'block';
      lbl.style.left = `${(tmpVec.x * 0.5 + 0.5) * w}px`;
      lbl.style.top = `${(-tmpVec.y * 0.5 + 0.5) * h}px`;
    }
  }
}

window.addEventListener('resize', resizeViewport);

// --- Bootstrap ---
async function init() {
  try {
    state.catalog = await api('/api/catalog');
    const arenaOpts = state.catalog.arenas
      .map((a) => `<option value="${a.id}">${a.label}</option>`)
      .join('');
    document.getElementById('arena-select').innerHTML = arenaOpts;
    document.getElementById('new-arena-select').innerHTML = arenaOpts;
    const baseSel = document.getElementById('exp-base');
    baseSel.innerHTML = state.catalog.supported_bases
      .map((b) => `<option value="${b.suite}:${b.task_id}">${b.label}</option>`)
      .join('');
    renderAssetsLibrary();
    await refreshProjectsList();
    animate();

    // Restore last opened problem (custom or public) across refreshes!
    let restored = false;
    try {
      const last = JSON.parse(localStorage.getItem('libero_studio_last_project') || 'null');
      if (last?.kind === 'custom' && (state.projects.custom || []).some((p) => p.id === last.id)) {
        await loadCustomProject(last.id);
        restored = true;
      } else if (last?.kind === 'public' && last.id) {
        await loadPublicScene(last.id);
        restored = true;
      }
    } catch {}
    if (!restored) {
      await loadPublicScene('libero-1');
    }
  } catch (err) {
    showToast('初始化失败: ' + err.message);
  }
}

init();
