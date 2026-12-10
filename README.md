# LIBERO Scene Studio

基于 `streetartist/uestc-libero-controller:latest` 构建的 **LIBERO 仿真场景可视化编排、实时遥操试玩与私题包导出工具**（独立运行版）。内置三道官方公开练习任务，支持自由搭建场景、物理稳定模拟、关节状态调节、双视角高清预览、20Hz 连续遥操与回放录制，以及 `uestc-libero-scenes` 格式导出与官方代码校验。

---

## 一、核心功能

1. **官方公开场景与原创关卡管理**
   - 内置 `practice-scenes.json` 中的全部三道公开题目（`libero-1`、`libero-2`、`libero-3`），支持切换不同 `init_state_id`（`0~49`）预览初始物理状态。
   - 支持从极简空白、厨房难题、微波炉难题、双目标等起步模板创建原创关卡，并在本地 `projects/` 自动/手动保存（`Ctrl+S`）。
2. **Unity 风格可视化场景编辑**
   - **多工作区（Arena）支持**：标准桌面（Tabletop）、厨房台面（Kitchen）、客厅桌（Living Room）、茶几（Coffee Table）、书桌（Study）、地板（Floor）。
   - **资产库（Catalog，共 38 个资产）**：涵盖可动家具（木质/白色三层抽屉柜、微波炉、炉灶、双层/单层木架、红酒架、桌面四格收纳盒、矮柜）、容器（盘子、篮子、木托盘、碗、煎锅、沥碗架、白色收纳箱等）及常见操作物体，支持资产双视角真实贴图实拍预览。
   - **3D 交互编辑与物理沉降**：支持拖拽平移（`W`）/旋转（`E`）物体与家具、世界/局部坐标系切换、贴合桌面、一键放入容器/家具子区域（Region，且合上抽屉时内部物体自动跟随）、物理步进落稳（Settle）、调节铰接体关节初始开合度，以及编辑撤销/重做（`Ctrl+Z` / `Ctrl+Y`）。
3. **双视角预览、20Hz 实时遥操试玩与回放录制**
   - **真实双机位与高清实拍**：实时查看 `agentview` 与 `robot0_eye_in_hand` 双视角画面（可切换 `128px` 选手视角），并支持 `512`/`640`/`768` 分辨率高清 MuJoCo 实拍预览。
   - **20Hz 实时连续遥操（Play 模式）**：采用闭环虚拟设定点控制与 SSE 实时推送，退出试玩自动还原布局：
     - 键盘控制：`WASD` 水平移动（支持斜向）、`R`/`F` 升降、`Q`/`E` Yaw、`↑↓←→` 腕部姿态（Pitch/Roll）、`Space` 切换夹爪、`C` 按住保持位姿并推进物理落稳、`Shift` 按住屏息降速（`×0.25`）、`Alt` 按住反转 WASD。
     - **Xbox / XInput 手柄控制（Web Gamepad API）**：浏览器原生接入（无需容器直通驱动），内置 **4 套可切换 6-DOF 预设**（`A · 全模拟背键`、`B · Twin-Stick 直出六轴`、`C · 星际拓荒飞船驾驶舱/着陆双态`、`D · 无人机 Mode 2 增强`），支持摇杆径向死区、零点校准、混合曲线与外圈方化、双目参考系切换（左屏 `AgentView` / 右屏 `Wrist-H`、`Wrist-3D` 或星际拓荒 `飞船驾驶舱`）、`R3` 长按垂直回正、双马达触觉震动（夹爪抓实/空夹、目标达成/丢失、切屏与停表反馈），以及独立设置弹窗与 `localStorage` 持久化。
     - **驾驶员模式（禅模式）**：勾选后进入试玩自动隐藏 3D 编辑界面，居中放大 `128×128` 双目选手视窗并展示英文指令与各目标实时判定状态（按 `Esc` 或手柄 `View` 可切换视图）；连接手柄后自动切换为精简驾驶舱状态条与双目控制系高亮边框。
     - **试玩无误差撤回/重做**：停表状态下按 `Z` / `X`（或点击按钮）可无误差回退或重做至上一次停表快照。
   - **试玩回放导出（`replays/`）**：点击「💾 保存回放」可将当前试玩轨迹从初始快照重新确定性渲染，保存带步数水印的 `replay.mp4`、`trajectory-steps.jsonl`、`trajectory.json`（含回放一致性校验与 `scoring v2` 预估分）、`replay-info.json` 与 `init_state.npy`。
4. **私题包导出与官方校验**
   - 一键生成标准 `uestc-libero-scenes` 包（`bddl/`、`states/*.npy`、`manifest.json`、`custom-scenes.json`），支持追加多组初始物理状态与「⚡ 填入实测」一键回填试玩实测 `reference_steps`。
   - 导出后自动调用 `evaluation_adapters` 执行 `validate_scenarios`、`load_scene_asset`、`create_environment` 与 `native_goals` 校验。
   - 所有导出与项目文件严格限定在当前项目目录内（如 `./custom-scene-pack/`），**不会写入父级目录**。

---

## 二、目录结构

```text
SceneStudio/
├── server.py                        # HTTP/SSE 后端、20Hz 遥操引擎、回放导出与 MuJoCo/LIBERO 封装
├── bddl_builder.py                  # BDDL 生成器、私题包导出与校验入口
├── catalog.py                       # Arena、资产目录与子区域（Region）定义
├── practice-scenes.json             # 官方三道公开题目配置（libero-1 ~ libero-3）
├── start-studio.ps1                 # Windows PowerShell 一键启动脚本
├── stop-studio.ps1                  # Windows PowerShell 一键停止脚本
├── static/                          # 前端 UI 与手柄引擎（index.html / app.js / gamepad.js / style.css）
├── projects/                        # 本地自定义场景工程保存目录（默认仅含 .gitkeep，*.json 已忽略）
├── replays/                         # 试玩回放与轨迹导出目录（按时间戳生成，已由 .gitignore 忽略）
├── evaluation_adapters/             # 官方评测校验器独立副本（移除目标数与 2000 步硬上限）
└── patches/                         # 官方容器镜像补丁 Dockerfile
    ├── patch_solref/Dockerfile      # 调整刚体接触约束参数（防高频弹跳/穿模）
    ├── patch_max_steps/Dockerfile   # 移除容器内 libero_runner.py 的 max_steps <= 2000 上限
    └── patch_site_in_box/Dockerfile # 修复 SiteObject/TargetZone.in_box 旋转 OBB 与 under 坐标变换
```

---

## 三、环境准备与镜像补丁

### 1. 前置要求
- 已安装 **Docker Desktop**（Windows 需开启 WSL2 或支持 `--platform linux/amd64` 容器运行）。
- 已安装 PowerShell（Windows 自带 `powershell` 或 `pwsh`）。

### 2. 拉取官方基础镜像并按顺序打三个补丁

从 Docker Hub 新拉取 `streetartist/uestc-libero-controller:latest` 后，建议按顺序应用 `patches/` 下的三个补丁：

- **`patches/patch_solref/Dockerfile`**：将 `/opt/LIBERO/libero/libero/assets` 下 XML 中的 `solref="0.001 1"` 替换为 `solref="0.01 1"`，改善软件渲染与接触刚度下的物体稳定性。
- **`patches/patch_max_steps/Dockerfile`**：移除镜像内 `/runner/evaluation_adapters/libero_runner.py` 中 `max_steps <= 2000` 的硬上限（改为 `scene["max_steps"] < 1`），与本项目内 `evaluation_adapters/` 保持一致。
- **`patches/patch_site_in_box/Dockerfile`**：修复 `/opt/LIBERO/libero/libero/envs/objects/site_object.py` 与 `target_zones.py` 中 `in_box` 的轴对齐近似包围盒问题（改为站点局部坐标系下的精确有向包围盒 OBB 判定，保留 `-0.01m` 世界 Z 轴下界容差），并修复 `SiteObject.under` 的局部坐标矩阵转置（`this_mat.T`），解决旋转家具/容器后 `In` / `Under` 谓词判定偏移的问题。

在项目根目录（`SceneStudio/`）打开终端执行：

```powershell
# 1. 拉取最新的官方基础镜像
docker pull streetartist/uestc-libero-controller:latest

# 2.（可选）保留一份原始未打补丁的备份标签，方便日后对比或回滚
docker tag streetartist/uestc-libero-controller:latest streetartist/uestc-libero-controller:orig-backup

# 3. 应用补丁一：solref 接触参数补丁
docker build --platform linux/amd64 -t streetartist/uestc-libero-controller:latest patches/patch_solref

# 4. 应用补丁二：移除 max_steps <= 2000 上限补丁
docker build --platform linux/amd64 -t streetartist/uestc-libero-controller:latest patches/patch_max_steps

# 5. 应用补丁三：修复 SiteObject / TargetZone 的 OBB 判定与 under 变换
docker build --platform linux/amd64 -t streetartist/uestc-libero-controller:latest patches/patch_site_in_box
```

#### 验证补丁是否生效

```powershell
# 验证 patch_solref（未替换前 0.001 1 通常 >0，打完补丁应输出 0.001: 0 0.01: 94）
docker run --rm --platform linux/amd64 --entrypoint python streetartist/uestc-libero-controller:latest `
  -c 'from pathlib import Path; print("0.001:", sum("0.001 1" in p.read_text(errors="ignore") for p in Path("/opt/LIBERO/libero/libero/assets").rglob("*.xml")), "0.01:", sum("0.01 1" in p.read_text(errors="ignore") for p in Path("/opt/LIBERO/libero/libero/assets").rglob("*.xml")))'

# 验证 patch_max_steps（应输出 max_steps_ok: True）
docker run --rm --platform linux/amd64 --entrypoint python streetartist/uestc-libero-controller:latest `
  -c 'from pathlib import Path; print("max_steps_ok:", "scene[\"max_steps\"] < 1" in Path("/runner/evaluation_adapters/libero_runner.py").read_text())'

# 验证 patch_site_in_box（应输出 site_in_box_ok: True）
docker run --rm --platform linux/amd64 --entrypoint python streetartist/uestc-libero-controller:latest `
  -c 'from pathlib import Path; s = Path("/opt/LIBERO/libero/libero/envs/objects/site_object.py").read_text(); t = Path("/opt/LIBERO/libero/libero/envs/objects/target_zones.py").read_text(); print("site_in_box_ok:", "local_pos = this_mat.T @ (other_position - this_position)" in s and "delta_position = this_mat.T @ (other_position - this_position)" in s and "local_pos = this_mat.T @ (other_position - this_position)" in t)'
```

> 若官方后续更新了 `streetartist/uestc-libero-controller:latest`，重新执行上述第 1、3、4、5 步即可在新镜像上重新打好补丁。

---

## 四、启停项目

### 启动 Scene Studio

在项目根目录运行：

```powershell
.\start-studio.ps1
```

默认监听 `http://127.0.0.1:8765`，服务就绪后会自动在默认浏览器中打开页面。

常用启动参数：

```powershell
# 指定端口并禁止自动弹浏览器
.\start-studio.ps1 -Port 8766 -NoBrowser
```

### 停止 Scene Studio

以下任一方式均可彻底停止并清理容器（容器以 `--rm` 运行，停止即自动销毁）：

1. **在前台终端中**：直接按 `Ctrl + C`。
2. **在任意终端中运行停止脚本**：
   ```powershell
   .\stop-studio.ps1
   ```
3. **手动使用 Docker 命令**：
   ```powershell
   docker rm -f wujie-libero-scene-studio
   ```

---

## 五、使用说明与注意事项

- **工程与回放存储路径**：在网页端新建或保存的自定义题目 JSON 存储在 `projects/` 下；试玩导出的视频与轨迹存储在 `replays/` 下（均已通过 `.gitignore` 忽略）。
- **私题包导出路径**：在「导出并校验官方私题包」弹窗中，**导出目录（相对工作区）** 默认填写 `custom-scene-pack`，最终会生成在当前项目下的 `./custom-scene-pack/`（已通过 `.gitignore` 忽略），禁止也不会逃逸到父级目录。
- **目标、步数与补丁一致性说明**：本项目已移除 `evaluation_adapters/libero/scoring.py` 中“目标数必须为 1～2 个”以及 `libero_runner.py` 中 `max_steps <= 2000` 的限制，并通过 `patch_site_in_box` 修复了旋转容器/站点的 `in`/`under` 判定；若需将导出的 3+ 目标、>2000 步或包含旋转容器目标的私题用于正式评测服务器，请确保正式评测端容器也同步了对应修改与补丁。
