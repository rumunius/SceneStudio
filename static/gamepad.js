// Xbox / XInput Gamepad Teleop Engine (Presets, Curves, Reference Frames, Dual-Rumble Haptics)

export const GAMEPAD_STORAGE_KEY = 'libero_studio_gamepad_settings_v1';
export const GAMEPAD_SPEED_STEPS = [0.20, 0.40, 0.70, 1.00];

export const DEFAULT_GAMEPAD_SETTINGS = Object.freeze({
  enabled: true,
  preset: 'paddle_pro',        // 'paddle_pro' | 'twin_stick' | 'outer_wilds' | 'drone_mode2'
  deadzone: 0.12,              // 0.06 .. 0.22
  squircle: true,              // inner circle precision + outer square diagonal full speed
  invertZ: false,              // false: RT=+Z(up), LT=-Z(down)
  invertPitch: false,          // false: RS-Y up = ArrowUp (-Wy)
  paddleLbRole: 'precision',   // preset A only: 'precision' | 'wrist_momentary'
  baseSpeedIdx: 3,             // index in GAMEPAD_SPEED_STEPS -> 1.00x
  wristSubMode: 'wrist_horiz', // 'wrist_horiz' | 'wrist_3d'
  rumbleLevel: 'standard',     // 'off' | 'light' | 'standard' | 'strong'
});

const RUMBLE_GAIN = Object.freeze({
  off: 0,
  light: 0.45,
  standard: 1.0,
  strong: 1.45,
});

export const GAMEPAD_PRESETS = Object.freeze({
  paddle_pro: {
    id: 'paddle_pro',
    name: '预设 A · 全模拟六轴（背键专精）',
    shortName: 'A · 全模拟背键',
    summary: '全 6 轴无级模拟：左背键屏息，右背键切 Roll 模拟层，专为双背键 + 驾驶员沉浸模式定制',
    rows: [
      ['左摇杆 LS', '水平平移 X / Y（无级）'],
      ['左/右扳机 LT / RT', '下降 -Z / 上升 +Z（无级差动）'],
      ['右摇杆 RS', 'Yaw (左右) + Pitch (上下)（无级）'],
      ['右背键 RB + RS', '按住时 RS 左右切为无级 Roll 侧滚'],
      ['左背键 LB', '按住瞬态屏息 ×0.25（可改瞬态腕部系）'],
    ],
  },
  twin_stick: {
    id: 'twin_stick',
    name: '预设 B · Twin-Stick 直出六轴',
    shortName: 'B · 直出六轴',
    summary: '源自 myCobot 280 Lab：零切层直出 6 轴，左右背键直接控制 Roll 侧滚',
    rows: [
      ['左摇杆 LS', '水平平移 X / Y（无级）'],
      ['左/右扳机 LT / RT', '下降 -Z / 上升 +Z（无级差动）'],
      ['右摇杆 RS', 'Yaw (左右) + Pitch (上下)（无级）'],
      ['左/右背键 LB / RB', 'Roll 左滚 / 右滚（直出 + 柔启动）'],
      ['按下左摇杆 L3', '屏息降速锁 ×0.25 Toggle'],
    ],
  },
  outer_wilds: {
    id: 'outer_wilds',
    name: '预设 C · 星际拓荒（飞船驾驶舱）',
    shortName: 'C · 星际拓荒',
    summary: '右屏=第一人称飞船驾驶舱（LS上冲向准心、RT/LT上下推力、LB+RS纯翻滚、RB屏息）；左屏自动切回着陆相机',
    rows: [
      ['左摇杆 LS', '右屏：前进/后退 + 左右横移 · 左屏：着陆平面移动'],
      ['左/右扳机 LT / RT', '右屏：画面下/上推力 · 左屏：垂直降/升'],
      ['右摇杆 RS', '镜头四向瞄准（Yaw 左右 + Pitch 俯仰）'],
      ['左背键 LB + RS', '按住进入纯 Roll 模式（绕视线翻滚，锁 Pitch）'],
      ['右背键 RB', '按住瞬态屏息 ×0.25（L3 可锁定）'],
    ],
  },
  drone_mode2: {
    id: 'drone_mode2',
    name: '预设 D · 无人机 Mode 2 增强',
    shortName: 'D · 无人机 M2',
    summary: '兼容 Isaac Lab 美国手习惯，并把 Pitch/Roll 释放到扳机与背键（5 轴全模拟）',
    rows: [
      ['左摇杆 LS', '水平平移 X / Y（无级）'],
      ['右摇杆 RS', '升降 Z (上下) + Yaw (左右)（无级）'],
      ['左/右扳机 LT / RT', 'Pitch 俯 / 仰（无级差动）'],
      ['左/右背键 LB / RB', 'Roll 左滚 / 右滚（直出 + 柔启动）'],
      ['按下左摇杆 L3', '屏息降速锁 ×0.25 Toggle'],
    ],
  },
});

export const GAMEPAD_SHARED_ROWS = Object.freeze([
  ['A / B', '夹爪开合 Toggle / 按住落稳推进物理'],
  ['X / Y', '停表撤回 Undo / 重做 Redo'],
  ['十字键 ← / →', '左屏 AgentView / 右屏腕部随动（再按 → 切 3D 飞行）'],
  ['十字键 ↑ / ↓', '全局基础速度 4 档（0.2 / 0.4 / 0.7 / 1.0×）'],
  ['按下右摇杆 R3', '短按快切左/右屏参考系 · 长按垂直回正夹爪'],
  ['View / 长按 Menu', '切换驾驶员模式 / 长按 1s 重开（LB+Menu 保存回放）'],
]);

export function sanitizeGamepadSettings(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const mappedPreset = src.preset === 'moveit_mirror' ? 'outer_wilds' : src.preset;
  const preset = GAMEPAD_PRESETS[mappedPreset] ? mappedPreset : DEFAULT_GAMEPAD_SETTINGS.preset;
  const deadzone = Number.isFinite(Number(src.deadzone))
    ? Math.max(0.06, Math.min(0.22, Math.round(Number(src.deadzone) * 100) / 100))
    : DEFAULT_GAMEPAD_SETTINGS.deadzone;
  const baseSpeedIdx = Number.isInteger(Number(src.baseSpeedIdx))
    ? Math.max(0, Math.min(GAMEPAD_SPEED_STEPS.length - 1, Number(src.baseSpeedIdx)))
    : DEFAULT_GAMEPAD_SETTINGS.baseSpeedIdx;
  const paddleLbRole = src.paddleLbRole === 'wrist_momentary' ? 'wrist_momentary' : 'precision';
  const wristSubMode = src.wristSubMode === 'wrist_3d' ? 'wrist_3d' : 'wrist_horiz';
  const rumbleLevel = Object.prototype.hasOwnProperty.call(RUMBLE_GAIN, src.rumbleLevel)
    ? src.rumbleLevel
    : DEFAULT_GAMEPAD_SETTINGS.rumbleLevel;

  return {
    enabled: typeof src.enabled === 'boolean' ? src.enabled : DEFAULT_GAMEPAD_SETTINGS.enabled,
    preset,
    deadzone,
    squircle: typeof src.squircle === 'boolean' ? src.squircle : DEFAULT_GAMEPAD_SETTINGS.squircle,
    invertZ: Boolean(src.invertZ),
    invertPitch: Boolean(src.invertPitch),
    paddleLbRole,
    baseSpeedIdx,
    wristSubMode,
    rumbleLevel,
  };
}

export function loadGamepadSettings() {
  try {
    const raw = localStorage.getItem(GAMEPAD_STORAGE_KEY);
    if (!raw) return sanitizeGamepadSettings(null);
    return sanitizeGamepadSettings(JSON.parse(raw));
  } catch {
    return sanitizeGamepadSettings(null);
  }
}

export function saveGamepadSettings(settings) {
  const clean = sanitizeGamepadSettings(settings);
  try {
    localStorage.setItem(GAMEPAD_STORAGE_KEY, JSON.stringify(clean));
  } catch {}
  return clean;
}

function quantize(v) {
  if (Math.abs(v) < 1e-4) return 0;
  return Math.round(v * 1000) / 1000;
}

/**
 * Radial deadzone + hybrid linear/cubic response (0.3u + 0.7u^3) + optional outer squircle stretch
 * so fine inner movements stay isotropic while full diagonal push reaches LIBERO box-bounded [+-1, +-1].
 */
export function shapeStick2D(rawX, rawY, deadzone = 0.12, useSquircle = true) {
  const r = Math.hypot(rawX, rawY);
  if (r <= deadzone) return [0, 0];
  const u = Math.min(1, (r - deadzone) / Math.max(1e-4, 1 - deadzone));
  const mag = 0.3 * u + 0.7 * u * u * u;
  const ux = rawX / r;
  const uy = rawY / r;
  let sx = ux * mag;
  let sy = uy * mag;
  if (useSquircle) {
    const maxComp = Math.max(Math.abs(ux), Math.abs(uy), 1e-6);
    const squareStretch = 1 / maxComp; // [1, sqrt(2)]
    const blend = u * u;               // 0 near center (pure circle), 1 at outer rim (box-bounded)
    const factor = 1 + (squareStretch - 1) * blend;
    sx = Math.max(-1, Math.min(1, sx * factor));
    sy = Math.max(-1, Math.min(1, sy * factor));
  }
  return [quantize(sx), quantize(sy)];
}

export function shapeTrigger1D(rawVal, deadzone = 0.12) {
  const tDz = Math.min(0.08, Math.max(0.02, deadzone * 0.5));
  if (rawVal <= tDz) return 0;
  const u = Math.min(1, (rawVal - tDz) / Math.max(1e-4, 1 - tDz));
  return quantize(0.3 * u + 0.7 * u * u * u);
}

function softRamp(pressed, sinceMs, nowMs) {
  if (!pressed) return 0;
  const dt = Math.max(0, nowMs - sinceMs);
  const t = Math.min(1, dt / 80);
  return quantize(0.35 + 0.65 * t);
}

/**
 * Pure preset mapper from shaped analog inputs + bumper ramps to canonical [pos(3), rot(3)].
 */
export function mapPresetAxes(preset, { lsX, lsY, rsX, rsY, lt, rt, lbHeld, rbHeld, lbRamp, rbRamp, invertZ, invertPitch }) {
  const pos = [lsY, lsX, 0];
  const rot = [0, 0, 0];
  const zSign = invertZ ? -1 : 1;
  const pSign = invertPitch ? -1 : 1;

  if (preset === 'paddle_pro') {
    pos[2] = quantize((rt - lt) * zSign);
    rot[1] = quantize(rsY * pSign);
    if (rbHeld) {
      rot[0] = rsX;
    } else {
      rot[2] = quantize(-rsX);
    }
  } else if (preset === 'twin_stick') {
    pos[2] = quantize((rt - lt) * zSign);
    rot[0] = quantize(rbRamp - lbRamp);
    rot[1] = quantize(rsY * pSign);
    rot[2] = quantize(-rsX);
  } else if (preset === 'outer_wilds') {
    pos[2] = quantize((rt - lt) * zSign);
    if (lbHeld) {
      // Outer Wilds Roll Mode: LB locks Pitch and maps RS-X to pure Roll
      rot[0] = rsX;
    } else {
      rot[1] = quantize(rsY * pSign);
      rot[2] = quantize(-rsX);
    }
  } else if (preset === 'drone_mode2') {
    pos[2] = quantize(-rsY * zSign);
    rot[0] = quantize(rbRamp - lbRamp);
    rot[1] = quantize(-(rt - lt) * pSign);
    rot[2] = quantize(-rsX);
  }

  for (let i = 0; i < 3; i++) {
    pos[i] = Math.max(-1, Math.min(1, pos[i]));
    rot[i] = Math.max(-1, Math.min(1, rot[i]));
  }
  return { pos, rot };
}

class DualRumbleController {
  constructor() {
    this.patternEndMs = 0;
    this.lastContinuousMs = 0;
    this.pendingTimers = [];
  }

  clearTimers() {
    for (const tid of this.pendingTimers) clearTimeout(tid);
    this.pendingTimers = [];
  }

  _play(gp, gain, strong, weak, duration) {
    if (!gp || !(gain > 0) || duration <= 0) return false;
    const act = gp.vibrationActuator;
    if (!act || typeof act.playEffect !== 'function') return false;
    try {
      const p = act.playEffect('dual-rumble', {
        startDelay: 0,
        duration: Math.round(duration),
        strongMagnitude: Math.max(0, Math.min(1, strong * gain)),
        weakMagnitude: Math.max(0, Math.min(1, weak * gain)),
      });
      if (p && typeof p.catch === 'function') p.catch(() => {});
      return true;
    } catch {
      return false;
    }
  }

  stop(gp) {
    this.clearTimers();
    this.patternEndMs = 0;
    const act = gp?.vibrationActuator;
    if (act && typeof act.reset === 'function') {
      try {
        const p = act.reset();
        if (p && typeof p.catch === 'function') p.catch(() => {});
      } catch {}
    }
  }

  playPattern(gp, rumbleLevel, steps) {
    const gain = RUMBLE_GAIN[rumbleLevel] ?? 1.0;
    if (!gp || !(gain > 0) || !steps?.length) return;
    this.clearTimers();
    const now = performance.now();
    let offset = 0;
    for (const step of steps) {
      const delay = offset;
      const dur = step.duration || 40;
      const gap = step.gap || 0;
      if (delay === 0) {
        this._play(gp, gain, step.strong || 0, step.weak || 0, dur);
      } else {
        const tid = setTimeout(() => {
          this._play(gp, gain, step.strong || 0, step.weak || 0, dur);
        }, delay);
        this.pendingTimers.push(tid);
      }
      offset += dur + gap;
    }
    this.patternEndMs = Math.max(this.patternEndMs, now + offset + 25);
  }

  playEvent(gp, rumbleLevel, name) {
    const patterns = {
      gripperCloseStart: [{ strong: 0.34, weak: 0.10, duration: 50 }],
      gripperOpenStart: [{ strong: 0.08, weak: 0.28, duration: 35 }],
      graspSolid: [
        { strong: 0.48, weak: 0.32, duration: 48, gap: 38 },
        { strong: 0.30, weak: 0.42, duration: 38 },
      ],
      graspEmpty: [{ strong: 0.0, weak: 0.20, duration: 28 }],
      goalGained: [
        { strong: 0.16, weak: 0.45, duration: 40, gap: 45 },
        { strong: 0.22, weak: 0.55, duration: 50 },
      ],
      goalLost: [{ strong: 0.68, weak: 0.20, duration: 175 }],
      allGoalsWon: [
        { strong: 0.22, weak: 0.40, duration: 55, gap: 45 },
        { strong: 0.38, weak: 0.55, duration: 65, gap: 45 },
        { strong: 0.62, weak: 0.72, duration: 120 },
      ],
      frameAgentView: [{ strong: 0.12, weak: 0.34, duration: 35 }],
      frameWristHoriz: [
        { strong: 0.10, weak: 0.34, duration: 30, gap: 35 },
        { strong: 0.12, weak: 0.40, duration: 35 },
      ],
      frameWrist3d: [
        { strong: 0.10, weak: 0.32, duration: 25, gap: 30 },
        { strong: 0.12, weak: 0.38, duration: 25, gap: 30 },
        { strong: 0.18, weak: 0.46, duration: 38 },
      ],
      precisionToggle: [{ strong: 0.08, weak: 0.30, duration: 28 }],
      speedStep: [{ strong: 0.06, weak: 0.24, duration: 24 }],
      levelDone: [{ strong: 0.18, weak: 0.38, duration: 42 }],
      settledPause: [{ strong: 0.0, weak: 0.13, duration: 22 }],
      historyTick: [{ strong: 0.16, weak: 0.26, duration: 30 }],
      historyBlocked: [
        { strong: 0.36, weak: 0.10, duration: 42, gap: 35 },
        { strong: 0.36, weak: 0.10, duration: 42 },
      ],
      resetConfirm: [{ strong: 0.58, weak: 0.35, duration: 120 }],
      test: [
        { strong: 0.25, weak: 0.50, duration: 90, gap: 60 },
        { strong: 0.60, weak: 0.20, duration: 130 },
      ],
    };
    const p = patterns[name];
    if (p) this.playPattern(gp, rumbleLevel, p);
  }

  updateResetRamp(gp, rumbleLevel, resetProgress) {
    const gain = RUMBLE_GAIN[rumbleLevel] ?? 1.0;
    if (!gp || !(gain > 0) || !(resetProgress > 0.05)) return;
    const now = performance.now();
    if (now < this.patternEndMs) return;
    if (now - this.lastContinuousMs < 55) return;
    this.lastContinuousMs = now;
    this._play(gp, gain, 0.10 + 0.45 * resetProgress, 0.12 + 0.30 * resetProgress, 85);
  }
}

export class GamepadTeleopManager {
  constructor(callbacks) {
    this.cb = callbacks;
    this.settings = loadGamepadSettings();
    this.rumble = new DualRumbleController();

    this.connected = false;
    this.gamepadIndex = null;
    this.gamepadId = '';
    this.supportsRumble = false;

    this.centerOffsets = [0, 0, 0, 0];
    this.calibrated = false;

    // Runtime cockpit state
    this.controlFrame = 'world'; // 'world' | 'wrist_horiz' | 'wrist_3d'
    this.precisionLocked = false;
    this.precisionMomentary = false;
    this.wristMomentary = false;
    this.rollLayerActive = false;

    // Current computed continuous output
    this.output = {
      pos: [0, 0, 0],
      rot: [0, 0, 0],
      wait: false,
      levelEef: false,
      speedScale: 1.0,
      controlFrame: 'world',
      precisionActive: false,
      hasMotion: false,
    };

    // Live raw/shaped preview for settings modal
    this.preview = {
      ls: [0, 0],
      rs: [0, 0],
      lt: 0,
      rt: 0,
      lb: false,
      rb: false,
      resetProgress: 0,
    };

    // Edge & hold tracking
    this.prevButtons = new Array(17).fill(false);
    this.lbDownMs = 0;
    this.rbDownMs = 0;
    this.r3DownMs = 0;
    this.r3TriggeredHold = false;
    this.r3LevelFinished = false;
    this.menuDownMs = 0;
    this.menuTriggeredReset = false;
    this.lastSendMs = 0;
    this.wasActive = false;

    // Feedback tracking from SSE frames
    this.prevGoalSatisfied = null;
    this.prevAllSuccess = false;
    this.prevTeleopState = 'paused';

    this._onConnected = this._onConnected.bind(this);
    this._onDisconnected = this._onDisconnected.bind(this);
    window.addEventListener('gamepadconnected', this._onConnected);
    window.addEventListener('gamepaddisconnected', this._onDisconnected);
  }

  getActiveGamepad() {
    if (typeof navigator.getGamepads !== 'function') return null;
    const pads = navigator.getGamepads();
    if (!pads) return null;
    if (this.gamepadIndex !== null && pads[this.gamepadIndex]?.connected) {
      return pads[this.gamepadIndex];
    }
    for (const gp of pads) {
      if (gp && gp.connected) {
        this.gamepadIndex = gp.index;
        return gp;
      }
    }
    return null;
  }

  _onConnected(ev) {
    const gp = ev.gamepad;
    if (!gp) return;
    this.gamepadIndex = gp.index;
    this.connected = true;
    this.gamepadId = gp.id || 'Xbox / XInput Controller';
    this.supportsRumble = Boolean(gp.vibrationActuator && typeof gp.vibrationActuator.playEffect === 'function');
    this.calibrated = false;
    this.calibrateCenter(gp);
    this.cb.onConnectionChange?.(true, this.gamepadId);
    this.rumble.playEvent(gp, this.settings.rumbleLevel, 'frameAgentView');
  }

  _onDisconnected(ev) {
    if (this.gamepadIndex !== null && ev.gamepad && ev.gamepad.index !== this.gamepadIndex) return;
    this.rumble.stop(ev.gamepad);
    this.connected = false;
    this.gamepadIndex = null;
    this.gamepadId = '';
    this.supportsRumble = false;
    this.resetMotionState(true);
    this.cb.onConnectionChange?.(false, '');
  }

  calibrateCenter(gp = null) {
    const pad = gp || this.getActiveGamepad();
    if (!pad || !pad.axes || pad.axes.length < 4) return false;
    // Only record small resting drift offsets (< 0.14) so a held stick isn't mistaken for center
    this.centerOffsets = [0, 1, 2, 3].map((i) => {
      const v = Number(pad.axes[i] || 0);
      return Math.abs(v) < 0.14 ? v : 0;
    });
    this.calibrated = true;
    return true;
  }

  updateSettings(patch) {
    const prevPreset = this.settings.preset;
    this.settings = saveGamepadSettings({ ...this.settings, ...patch });
    if (this.settings.preset !== prevPreset) {
      this.rollLayerActive = false;
      this.precisionMomentary = false;
      this.wristMomentary = false;
      if (this.controlFrame !== 'world') {
        this.controlFrame = this.settings.preset === 'outer_wilds' ? 'wrist_cockpit' : this.settings.wristSubMode;
      }
    } else if (this.controlFrame !== 'world' && this.settings.preset !== 'outer_wilds') {
      this.controlFrame = this.settings.wristSubMode;
    }
    if (!this.settings.enabled) {
      this.resetMotionState(true);
    }
    this.cb.onHudUpdate?.();
  }

  resetDefaults() {
    this.settings = saveGamepadSettings(DEFAULT_GAMEPAD_SETTINGS);
    this.controlFrame = 'world';
    this.precisionLocked = false;
    this.cb.onHudUpdate?.();
  }

  setControlFrame(frame, { silent = false } = {}) {
    let target = 'world';
    if (frame === 'wrist_cockpit' || (frame !== 'world' && this.settings.preset === 'outer_wilds')) {
      target = 'wrist_cockpit';
    } else if (frame === 'wrist_horiz' || frame === 'wrist_3d') {
      target = frame;
      this.settings = saveGamepadSettings({ ...this.settings, wristSubMode: target });
    }
    this.controlFrame = target;
    if (!silent) {
      const gp = this.getActiveGamepad();
      const evName = target === 'world'
        ? 'frameAgentView'
        : target === 'wrist_3d'
          ? 'frameWrist3d'
          : 'frameWristHoriz';
      this.rumble.playEvent(gp, this.settings.rumbleLevel, evName);
    }
    this.cb.onHudUpdate?.();
  }

  getEffectiveControlFrame() {
    if (this.wristMomentary) {
      return this.settings.preset === 'outer_wilds' ? 'wrist_cockpit' : (this.settings.wristSubMode || 'wrist_horiz');
    }
    if (this.controlFrame !== 'world' && this.settings.preset === 'outer_wilds') {
      return 'wrist_cockpit';
    }
    return this.controlFrame;
  }

  getBaseSpeed() {
    return GAMEPAD_SPEED_STEPS[this.settings.baseSpeedIdx] ?? 1.0;
  }

  getEffectiveSpeedScale() {
    const base = this.getBaseSpeed();
    const prec = this.precisionLocked || this.precisionMomentary;
    return Math.max(0.05, Math.min(1.0, Math.round(base * (prec ? 0.25 : 1.0) * 1000) / 1000));
  }

  resetMotionState(notify = false) {
    const hadActivity = this.output.hasMotion || this.output.wait || this.output.levelEef;
    this.precisionMomentary = false;
    this.wristMomentary = false;
    this.rollLayerActive = false;
    this.r3DownMs = 0;
    this.r3TriggeredHold = false;
    this.r3LevelFinished = false;
    this.menuDownMs = 0;
    this.menuTriggeredReset = false;
    this.preview.resetProgress = 0;
    this.output = {
      pos: [0, 0, 0],
      rot: [0, 0, 0],
      wait: false,
      levelEef: false,
      speedScale: this.getEffectiveSpeedScale(),
      controlFrame: this.getEffectiveControlFrame(),
      precisionActive: this.precisionLocked,
      hasMotion: false,
    };
    this.wasActive = false;
    this.rumble.stop(this.getActiveGamepad());
    if (notify && hadActivity) {
      this.cb.onMotionUpdate?.(true);
    }
    this.cb.onHudUpdate?.();
  }

  resetSessionFeedback() {
    this.prevGoalSatisfied = null;
    this.prevAllSuccess = false;
    this.prevTeleopState = 'paused';
  }

  testRumble() {
    const gp = this.getActiveGamepad();
    this.rumble.playEvent(gp, this.settings.rumbleLevel === 'off' ? 'standard' : this.settings.rumbleLevel, 'test');
  }

  triggerFeedback(eventName) {
    if (!this.connected) return;
    this.rumble.playEvent(this.getActiveGamepad(), this.settings.rumbleLevel, eventName);
  }

  onServerFrame(frame) {
    if (!frame) return;
    const gp = this.connected ? this.getActiveGamepad() : null;
    const h = frame.haptics || {};
    const tState = frame.teleop_state || 'paused';

    if (h.level_done && this.output.levelEef) {
      this.r3LevelFinished = true;
      this.output.levelEef = false;
      this.cb.onMotionUpdate?.(true);
      if (gp) this.rumble.playEvent(gp, this.settings.rumbleLevel, 'levelDone');
    }

    if (gp && this.settings.enabled) {
      if (h.gripper_finished) {
        if ((h.gripper_cmd ?? -1) > 0) {
          const solid = (h.gripper_width_m ?? 0) > 0.008;
          this.rumble.playEvent(gp, this.settings.rumbleLevel, solid ? 'graspSolid' : 'graspEmpty');
        }
      }

      // Goal transitions
      const gs = frame.goal_status;
      if (gs && Array.isArray(gs.goals)) {
        const curArr = gs.goals.map((g) => Boolean(g.satisfied));
        const curAll = Boolean(gs.success);
        if (this.prevGoalSatisfied && this.prevGoalSatisfied.length === curArr.length) {
          let gained = false;
          let lost = false;
          for (let i = 0; i < curArr.length; i++) {
            if (!this.prevGoalSatisfied[i] && curArr[i]) gained = true;
            if (this.prevGoalSatisfied[i] && !curArr[i]) lost = true;
          }
          if (!this.prevAllSuccess && curAll) {
            this.rumble.playEvent(gp, this.settings.rumbleLevel, 'allGoalsWon');
          } else if (lost) {
            this.rumble.playEvent(gp, this.settings.rumbleLevel, 'goalLost');
          } else if (gained) {
            this.rumble.playEvent(gp, this.settings.rumbleLevel, 'goalGained');
          }
        }
        this.prevGoalSatisfied = curArr;
        this.prevAllSuccess = curAll;
      }

      // Settled -> Paused subtle tick (Undo checkpoint saved)
      if (tState === 'paused' && (this.prevTeleopState === 'settling' || this.prevTeleopState === 'moving' || this.prevTeleopState === 'gripper')) {
        this.rumble.playEvent(gp, this.settings.rumbleLevel, 'settledPause');
      }
    }

    this.prevTeleopState = tState;
  }

  poll(nowMs, { canTeleop, modalOpen }) {
    const gp = this.getActiveGamepad();
    if (!gp) {
      if (this.connected) {
        this.connected = false;
        this.gamepadIndex = null;
        this.gamepadId = '';
        this.supportsRumble = false;
        this.resetMotionState(true);
        this.cb.onConnectionChange?.(false, '');
      }
      return;
    }

    if (!this.connected) {
      this.connected = true;
      this.gamepadId = gp.id || 'Xbox / XInput Controller';
      this.supportsRumble = Boolean(gp.vibrationActuator && typeof gp.vibrationActuator.playEffect === 'function');
      if (!this.calibrated) this.calibrateCenter(gp);
      this.cb.onConnectionChange?.(true, this.gamepadId);
    }

    const axes = gp.axes || [];
    const btns = gp.buttons || [];
    const btnPressed = (i) => Boolean(btns[i]?.pressed || (btns[i]?.value ?? 0) > 0.5);
    const btnValue = (i) => Number(btns[i]?.value ?? (btns[i]?.pressed ? 1 : 0));

    const rawLsX = Number(axes[0] || 0) - this.centerOffsets[0];
    const rawLsY = Number(axes[1] || 0) - this.centerOffsets[1];
    const rawRsX = Number(axes[2] || 0) - this.centerOffsets[2];
    const rawRsY = Number(axes[3] || 0) - this.centerOffsets[3];

    const [lsX, lsY] = shapeStick2D(rawLsX, rawLsY, this.settings.deadzone, this.settings.squircle);
    const [rsX, rsY] = shapeStick2D(rawRsX, rawRsY, this.settings.deadzone, this.settings.squircle);
    const lt = shapeTrigger1D(btnValue(6), this.settings.deadzone);
    const rt = shapeTrigger1D(btnValue(7), this.settings.deadzone);
    const lbHeld = btnPressed(4);
    const rbHeld = btnPressed(5);

    this.preview.ls = [lsX, lsY];
    this.preview.rs = [rsX, rsY];
    this.preview.lt = lt;
    this.preview.rt = rt;
    this.preview.lb = lbHeld;
    this.preview.rb = rbHeld;

    const curButtons = [];
    const rising = [];
    const falling = [];
    for (let i = 0; i < 16; i++) {
      const p = btnPressed(i);
      curButtons[i] = p;
      rising[i] = p && !this.prevButtons[i];
      falling[i] = !p && this.prevButtons[i];
    }
    this.prevButtons = curButtons;

    if (rising[4]) this.lbDownMs = nowMs;
    if (rising[5]) this.rbDownMs = nowMs;

    if (modalOpen) {
      if (this.wasActive) this.resetMotionState(true);
      this.cb.onPreviewUpdate?.(this.preview);
      return;
    }

    if (!this.settings.enabled || !canTeleop) {
      if (this.wasActive) this.resetMotionState(true);
      this.preview.resetProgress = 0;
      return;
    }

    // --- Discrete Actions ---
    // A (0): Gripper Toggle
    if (rising[0]) {
      const closedNow = this.cb.onToggleGripper?.();
      this.rumble.playEvent(gp, this.settings.rumbleLevel, closedNow ? 'gripperCloseStart' : 'gripperOpenStart');
    }

    // X (2): Undo, Y (3): Redo
    if (rising[2]) {
      this.cb.onHistory?.('undo');
    }
    if (rising[3]) {
      this.cb.onHistory?.('redo');
    }

    // View (8): Toggle Driver Mode <-> 3D Viewport
    if (rising[8]) {
      this.cb.onToggleDriverMode?.();
    }

    // D-Pad Left (14): Direct switch -> Left Screen AgentView
    if (rising[14]) {
      this.setControlFrame('world');
    }

    // D-Pad Right (15): Direct switch -> Right Screen Wrist (tap again toggles Wrist-H <-> Wrist-3D except in Outer Wilds)
    if (rising[15]) {
      if (this.settings.preset === 'outer_wilds') {
        this.setControlFrame('wrist_cockpit');
      } else if (this.controlFrame === 'world') {
        this.setControlFrame(this.settings.wristSubMode || 'wrist_horiz');
      } else {
        const nextSub = this.controlFrame === 'wrist_horiz' ? 'wrist_3d' : 'wrist_horiz';
        this.setControlFrame(nextSub);
      }
    }

    // D-Pad Up (12) / Down (13): Base Speed Step
    if (rising[12] && this.settings.baseSpeedIdx < GAMEPAD_SPEED_STEPS.length - 1) {
      this.updateSettings({ baseSpeedIdx: this.settings.baseSpeedIdx + 1 });
      this.rumble.playEvent(gp, this.settings.rumbleLevel, 'speedStep');
    }
    if (rising[13] && this.settings.baseSpeedIdx > 0) {
      this.updateSettings({ baseSpeedIdx: this.settings.baseSpeedIdx - 1 });
      this.rumble.playEvent(gp, this.settings.rumbleLevel, 'speedStep');
    }

    // L3 (10): Precision Lock Toggle
    if (rising[10]) {
      this.precisionLocked = !this.precisionLocked;
      this.rumble.playEvent(gp, this.settings.rumbleLevel, 'precisionToggle');
      this.cb.onHudUpdate?.();
    }

    // R3 (11): Short tap -> toggle AgentView <-> Wrist; Hold >= 350ms -> smooth Level EEF
    if (rising[11]) {
      this.r3DownMs = nowMs;
      this.r3TriggeredHold = false;
      this.r3LevelFinished = false;
    }
    let levelEef = false;
    if (curButtons[11] && this.r3DownMs > 0) {
      if (nowMs - this.r3DownMs >= 350) {
        this.r3TriggeredHold = true;
        levelEef = !this.r3LevelFinished;
      }
    }
    if (falling[11]) {
      if (!this.r3TriggeredHold && this.r3DownMs > 0) {
        const wristTarget = this.settings.preset === 'outer_wilds'
          ? 'wrist_cockpit'
          : (this.settings.wristSubMode || 'wrist_horiz');
        const next = this.controlFrame === 'world' ? wristTarget : 'world';
        this.setControlFrame(next);
      }
      this.r3DownMs = 0;
      this.r3TriggeredHold = false;
      this.r3LevelFinished = false;
      levelEef = false;
    }

    // Menu (9): LB + Menu -> Save Replay; Hold Menu 1.0s -> Reset Episode
    if (rising[9]) {
      if (lbHeld) {
        this.menuDownMs = 0;
        this.menuTriggeredReset = true;
        this.cb.onSaveReplay?.();
      } else {
        this.menuDownMs = nowMs;
        this.menuTriggeredReset = false;
      }
    }
    let resetProgress = 0;
    if (curButtons[9] && this.menuDownMs > 0 && !this.menuTriggeredReset) {
      resetProgress = Math.min(1, (nowMs - this.menuDownMs) / 1000);
      if (resetProgress >= 1) {
        this.menuTriggeredReset = true;
        this.menuDownMs = 0;
        resetProgress = 0;
        this.rumble.playEvent(gp, this.settings.rumbleLevel, 'resetConfirm');
        this.cb.onResetEpisode?.();
      } else if (resetProgress > 0.08) {
        this.rumble.updateResetRamp(gp, this.settings.rumbleLevel, resetProgress);
      }
    }
    if (falling[9]) {
      this.menuDownMs = 0;
      this.menuTriggeredReset = false;
      resetProgress = 0;
    }
    const prevResetProg = this.preview.resetProgress;
    this.preview.resetProgress = resetProgress;
    if (Math.abs(resetProgress - prevResetProg) > 0.02 || (resetProgress === 0 && prevResetProg > 0)) {
      this.cb.onResetProgress?.(resetProgress);
    }

    // --- Continuous 6-DOF Mapping ---
    const isPaddlePro = this.settings.preset === 'paddle_pro';
    const isOuterWilds = this.settings.preset === 'outer_wilds';
    const nextPrecMomentary =
      (isPaddlePro && this.settings.paddleLbRole === 'precision' && lbHeld)
      || (isOuterWilds && rbHeld);
    const nextWristMomentary = isPaddlePro && this.settings.paddleLbRole === 'wrist_momentary' && lbHeld;
    const nextRollLayer = (isPaddlePro && rbHeld) || (isOuterWilds && lbHeld);
    const hudChanged =
      nextPrecMomentary !== this.precisionMomentary
      || nextWristMomentary !== this.wristMomentary
      || nextRollLayer !== this.rollLayerActive;

    this.precisionMomentary = nextPrecMomentary;
    this.wristMomentary = nextWristMomentary;
    this.rollLayerActive = nextRollLayer;

    const lbRamp = softRamp(lbHeld, this.lbDownMs, nowMs);
    const rbRamp = softRamp(rbHeld, this.rbDownMs, nowMs);
    const { pos, rot } = mapPresetAxes(this.settings.preset, {
      lsX,
      lsY,
      rsX,
      rsY,
      lt,
      rt,
      lbHeld,
      rbHeld,
      lbRamp,
      rbRamp,
      invertZ: this.settings.invertZ,
      invertPitch: this.settings.invertPitch,
    });

    const wait = curButtons[1]; // B button
    const hasMotion = pos.some((v) => v !== 0) || rot.some((v) => v !== 0) || levelEef;
    const active = hasMotion || wait;
    const prevWait = this.output.wait;
    const prevLevel = this.output.levelEef;

    this.output = {
      pos,
      rot,
      wait,
      levelEef,
      speedScale: this.getEffectiveSpeedScale(),
      controlFrame: this.getEffectiveControlFrame(),
      precisionActive: this.precisionLocked || this.precisionMomentary,
      hasMotion,
    };

    if (hudChanged) {
      this.cb.onHudUpdate?.();
    }

    // Immediate send on stop (crisp brake!), wait/level edge, or start; throttle continuous updates to ~25Hz
    const edgeStop = this.wasActive && !active;
    const edgeStart = !this.wasActive && active;
    const edgeFlag = wait !== prevWait || levelEef !== prevLevel;
    this.wasActive = active;

    if (edgeStop || edgeStart || edgeFlag) {
      this.lastSendMs = nowMs;
      this.cb.onMotionUpdate?.(true);
    } else if (active && nowMs - this.lastSendMs >= 40) {
      this.lastSendMs = nowMs;
      this.cb.onMotionUpdate?.(false);
    }
  }
}
