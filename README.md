# ENVI 5.6 MCP

通过 MCP 客户端在 Windows 上调用 ENVI 5.6。支持后台处理多景影像、计算遥感指数、检查结果并加载到原生 ENVI 窗口。

**v0.8.0** · Python 3.12 · stdio · 48 个工具

[多景与断点恢复](WORKFLOWS.md) · [栅格工具](RASTER_TOOLS.md) · [桌面与 ROI](GUI.md) · [后台作业](BACKGROUND.md) · [版本记录](CHANGELOG.md)

## 能做什么

| 场景 | 入口与结果 |
|---|---|
| 查询本机任务 | `envi_status`、`envi_list_tasks`、`envi_task_info`。默认启动仅注册工具，查询可复用磁盘缓存 |
| 处理多景影像 | `envi_plan_workflow` 预检，`envi_submit_workflow` 后台执行。逐景 NDVI、掩膜、跨景镶嵌和统计都能放在一次提交中 |
| 恢复中断 | `envi_list_workflows` 找回批次，查看失败步骤、核验已有结果，`envi_resume_workflow` 继续执行 |
| 处理单张影像 | 对齐检查、重采样、重投影、裁剪、波段合成、指数、运算、掩膜、配色和导出。工具会返回实际使用的处理引擎 |
| 操作 ENVI 窗口 | 查看会话、加载作业结果、调整图层与拉伸、设置矢量样式、创建和保存 ROI、导出当前视图 |

处理任务根据操作选用 ENVI Task Engine 或本地 GDAL / NumPy。桌面控制使用 ENVI + IDL 桥。服务启动与只读状态检查不会自动打开 ENVI。

## 安装

使用本地 Windows、Python 3.12 x64、具备有效授权的 ENVI 5.6。窗口功能还需要 IDL 8.8 及交互式 Windows 会话。项目不包含 ENVI、许可证、运行环境或影像。

在解压或克隆得到的项目根目录执行下列 PowerShell 命令。

```powershell
.\Setup.ps1
```

安装脚本创建 `.venv` 并按 `requirements.lock.txt` 安装依赖。若本机有多个 Python，可用 `.\Setup.ps1 -Python 'C:\Python312\python.exe'` 指定。移动目录后请重建虚拟环境。

### 接入客户端

按真实安装位置修改 [Codex 配置示例](codex.config.example.toml) 中的三个绝对路径，把对应的 MCP 服务段合并到现有配置。其他 stdio 客户端可直接使用同一 Python 命令、参数和环境变量。服务本身无需模型 API 密钥。

```toml
[mcp_servers.my_envi56]
command = 'D:\tools\envi56_mcp\.venv\Scripts\python.exe'
args = ['-u', 'D:\tools\envi56_mcp\server.py']
startup_timeout_sec = 30
tool_timeout_sec = 3660

[mcp_servers.my_envi56.env]
ENVI_TASKENGINE = 'D:\ENVI\ENVI56\IDL88\bin\bin.x86_64\taskengine.exe'
PYTHONIOENCODING = 'utf-8'
PYTHONUTF8 = '1'
```

重新连接 `my_envi56` 后依次检查以下项目。

1. `envi_status()` 返回 `version=0.8.0` 和 `engine_exists=true`。默认快速模式的 connected 为空。
2. `envi_status(live=true)` 实际调用引擎，检查 connected、引擎版本和本机任务数。首次建立目录缓存需要等待。
3. `envi_list_tasks(keyword="Subset")` 和 `envi_task_info(task_name="SubsetRaster")` 查看可用任务及必填参数。
4. 需要窗口时先执行 `envi_gui_status()`。未启动时调用 `envi_launch(wait_seconds=60)`，再用 `envi_view_state` 确认视图。0.8.0 沿用 0.7.0 的 IDL 桥。

如果手动运行 `.\Start.ps1`，进程会等待客户端输入。通常由客户端直接启动服务。

## 第一个工作流

可以向已经连接服务的助手提出下面的要求，先替换成实际文件路径和已有输出目录。

> 对 D:/data/west.tif 和 D:/data/east.tif 分别计算 NDVI。两幅影像第 1 波段是红光，第 2 波段是近红外。检查格网，预检流程，再按东西顺序镶嵌，统计有效像元和均值。输出到 D:/data/run_01，保留中间结果。完成后把镶嵌图加载到 ENVI 并回读图层状态。

可直接使用 [工作流 JSON 示例](WORKFLOWS.md) 或 [Sentinel-2 模板](examples/sentinel2.json)。先按产品元数据确定波段顺序、比例因子、偏移和云掩膜规则。彩色渲染副本仅供显示。

## 运行约定

- 输入和持久输出使用本机绝对路径。专用栅格写入使用新的 `.tif` 或 `.dat`。单项工具传 `idempotency_key` 后转后台，计算完成和图层显示分别核验。
- 服务以当前用户权限执行。请仅连接可信客户端。通用 `envi_run_task` 和 `envi_submit_task` 可运行已安装的 ENVI 任务，部分任务可能写文件或访问网络。
- 默认运行目录为项目下的 `runtime`，可用 `ENVI_MCP_RUNTIME` 更改。作业数据库、日志、路径和任务参数保存在本机。不要公开运行目录。跨版本继续任务前请备份该目录。
- `ENVI_MCP_CACHE_TTL_SEC` 默认 86400。只读查询可在过期后 7 天内返回带 stale 标记的同引擎旧目录，同时后台刷新。可用 `ENVI_MCP_STALE_GRACE_SEC=0` 关闭。安装新任务后使用 `envi_list_tasks(refresh=true)`。

## 验证

```powershell
.\.venv\Scripts\python.exe -m unittest discover
.\Verify.ps1
.\.venv\Scripts\python.exe verify_workflows.py
```

单元测试不需要启动 ENVI。后两条使用已安装引擎，输出位于 `validation`。多景集成测试覆盖断开重连、停止恢复、冲突文件保护、输入和中间结果变更、原生镶嵌及逐像元对照。公开数据复测和可选桌面测试见 [WORKFLOWS.md](WORKFLOWS.md) 与 [GUI.md](GUI.md)。

本机验证环境为 Windows、ENVI 5.6、IDL 8.8 和 Python 3.12。样例覆盖小栅格和 Sentinel-2 局部窗口。大场景持续吞吐量、其他传感器产品和不同版本的兼容性仍需分别验证。

## 源码入口

- `server.py` 注册工具并维护任务目录，`worker.py` 隔离引擎调用。
- `workflow_plan.py` 展开引用和依赖，`workflows.py` 管理断点，`workflow_tools.py` 暴露 6 个流程工具。
- `jobs.py`、`output_guard.py` 管理队列和文件核验。`raster_tools.py` 注册 13 个栅格工具。
- `gui.py`、`gui/envi_mcp_bridge_start.pro` 负责桥接，`desktop_tools.py` 和 `desktop_jobs.py` 负责窗口操作与结果回读。

[开发计划](PLAN.md) · [MCP Python SDK](https://py.sdk.modelcontextprotocol.io/v2/) · [ENVI Py Engine](https://envi-py-engine.readthedocs.io/en/latest/envipyengine_api.html)
