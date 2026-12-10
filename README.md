# LIBERO Scene Studio

基于 `streetartist/uestc-libero-controller:latest` 构建的 **LIBERO 仿真场景可视化编排与私题包导出工具**（独立运行版）。内置三道官方公开练习任务，支持自由搭建场景、物理稳定模拟、关节状态调节、双视角高清预览以及 `uestc-libero-scenes` 格式导出与官方代码校验。

---

## 一、核心功能

1. **官方公开场景加载与检视**
   - 内置 `practice-scenes.json` 中的全部三道公开题目（`libero-1`、`libero-2`、`libero-3`），支持切换不同 `init_state_id` 预览初始物理状态。
2. **Unity 风格可视化场景编辑**
   - **多工作区（Arena）支持**：标准桌面（Tabletop）、厨房台面（Kitchen）、客厅桌（Living Room）、茶几（Coffee Table）、书桌（Study）、地板（Floor）。
   - **资产库（Catalog）**：涵盖可动家具（三层抽屉柜、微波炉、炉灶、双层木架、红酒架、桌面四格收纳盒等）、容器（盘子、篮子、木托盘、碗、煎锅、沥碗架等）及常见操作物体。
   - **3D 交互编辑与物理沉降**：支持拖拽平移/旋转物体与家具、一键放置到容器/家具子区域（Region）、物理步进沉降（Settle）、调节铰接体关节初始开合度（如抽屉开度 `joint_overrides`），并支持撤销/重做与工程保存（保存在本地 `projects/`）。
3. **相机预览与交互试玩**
   - 实时查看 `agentview` 与 `robot0_eye_in_hand` 双视角画面、高清渲染预览，以及交互控制机械臂步进试玩与目标谓词实时检查（Play 模式）。
4. **私题包导出与官方校验**
   - 一键生成标准 `uestc-libero-scenes` 包（`bddl/`、`states/*.npy`、`manifest.json`、`custom-scenes.json`），支持追加多组初始物理状态，并自动调用 `evaluation_adapters` 执行 `validate_scenarios`、`load_scene_asset`、`create_environment` 与 `native_goals` 校验。
   - 所有导出与项目文件严格限定在当前项目目录内（如 `./custom-scene-pack/`），**不会写入父级目录**。

---

## 二、目录结构

```text
SceneStudio/
├── server.py                     # HTTP 后端与 MuJoCo/LIBERO 仿真引擎封装
├── bddl_builder.py               # BDDL 生成器、私题包导出与校验入口
├── catalog.py                    # Arena、资产目录与子区域（Region）定义
├── practice-scenes.json          # 官方三道公开题目配置（libero-1 ~ libero-3）
├── start-studio.ps1              # Windows PowerShell 一键启动脚本
├── stop-studio.ps1               # Windows PowerShell 一键停止脚本
├── static/                       # 前端 UI（index.html / app.js / style.css）
├── projects/                     # 本地自定义场景工程保存目录（默认空）
├── evaluation_adapters/          # 官方评测校验器独立副本（无目标数/步数硬上限）
└── patches/                      # 官方容器镜像补丁 Dockerfile
    ├── patch_solref/Dockerfile   # 调整刚体接触约束参数（防高频弹跳/穿模）
    └── patch_max_steps/Dockerfile# 移除容器内 libero_runner.py 的 max_steps <= 2000 上限
```

---

## 三、环境准备与镜像补丁

### 1. 前置要求
- 已安装 **Docker Desktop**（Windows 需开启 WSL2 或支持 `--platform linux/amd64` 容器运行）。
- 已安装 PowerShell（Windows 自带 `powershell` 或 `pwsh`）。

### 2. 拉取官方基础镜像并打两个补丁

从 Docker Hub 新拉取 `streetartist/uestc-libero-controller:latest` 后，建议按顺序应用 `patches/` 下的两个补丁：

- **`patches/patch_solref/Dockerfile`**：将 `/opt/LIBERO/libero/libero/assets` 下 XML 中的 `solref="0.001 1"` 替换为 `solref="0.01 1"`，改善软件渲染与接触刚度下的物体稳定性。
- **`patches/patch_max_steps/Dockerfile`**：移除镜像内 `/runner/evaluation_adapters/libero_runner.py` 中 `max_steps <= 2000` 的硬上限（改为 `max_steps >= 1`），与本项目内 `evaluation_adapters/` 保持一致。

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
```

#### 验证补丁是否生效

```powershell
# 验证 patch_max_steps（应输出 scene["max_steps"] < 1）
docker run --rm --platform linux/amd64 --entrypoint python streetartist/uestc-libero-controller:latest `
  -c "print(open('/runner/evaluation_adapters/libero_runner.py').read().splitlines()[47])"

# 验证 patch_solref（未替换前通常 >0，打完补丁应输出 0）
docker run --rm --platform linux/amd64 --entrypoint python streetartist/uestc-libero-controller:latest `
  -c "from pathlib import Path; print(sum('solref=\"0.001 1\"' in p.read_text(errors='ignore') for p in Path('/opt/LIBERO/libero/libero/assets').rglob('*.xml')))"
```

> 若官方后续更新了 `streetartist/uestc-libero-controller:latest`，重新执行上述第 1、3、4 步即可在新镜像上重新打好补丁。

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

- **工程保存路径**：在网页端新建或保存的自定义题目 JSON 存储在当前目录的 `projects/` 下（已通过 `.gitignore` 忽略）。
- **私题包导出路径**：在「导出并校验官方私题包」弹窗中，**导出目录（相对工作区）** 默认填写 `custom-scene-pack`，最终会生成在当前项目下的 `./custom-scene-pack/`，禁止也不会逃逸到父级目录。
- **目标与步数说明**：本项目已移除 `evaluation_adapters/libero/scoring.py` 中“目标数必须为 1～2 个”以及 `libero_runner.py` 中 `max_steps <= 2000` 的限制；若需将导出的 3+ 目标或 >2000 步的私题用于正式评测服务器，请确保正式评测端容器也同步了对应修改。
