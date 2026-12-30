# 批量影像处理与断点恢复

适用于 ENVI MCP 0.8.0。先用一个小样区验证参数、掩膜和输出坐标，再扩展到多景。

## 两块相邻影像计算 NDVI 并镶嵌

准备两块同一坐标系、同一分辨率、格网对齐的影像。这里假定第 1 波段为红光，第 2 波段为近红外，使用同一乘数且无额外偏移。把示例路径换成真实文件，并创建一个空的输出目录。

将以下参数传给 `envi_plan_workflow`。它检查引用、参数类型、路径、重复名称和文件冲突，返回展开的步骤。不会启动 ENVI 或写输出文件。栅格内的波段、投影、数值和算法约束在任务执行时检查。

```json
{
  "output_dir": "D:/data/run_01",
  "integrity": "sha256",
  "scenes": [
    {"id": "west", "inputs": {"image": "D:/data/west.tif"}},
    {"id": "east", "inputs": {"image": "D:/data/east.tif"}}
  ],
  "steps": [
    {"id": "ndvi", "tool": "envi_spectral_index",
     "args": {"input_path": "$input.image", "index": "NDVI", "bands": {"red": 1, "nir": 2}}},
    {"id": "join", "scope": "batch", "tool": "envi_mosaic",
     "args": {"input_paths": "$all.ndvi", "nodata": -9999}},
    {"id": "stats", "scope": "batch", "tool": "envi_raster_statistics",
     "args": {"input_path": "$step.join", "histogram_bins": 16}}
  ]
}
```

1. 确认计划后，给同一对象增加字段 `"idempotency_key": "west-east-ndvi-01"`，传给 `envi_submit_workflow`。保存返回的 `workflow_id`。同键同参重发返回原记录，同键改参会报错。
2. `envi_workflow_status(workflow_id)` 返回 `run`、`state`、`counts` 和 `nodes`。这里共 4 步，结果为 `west__ndvi.tif`、`east__ndvi.tif`、`@batch__join.tif` 和一份统计值。`completed_steps` 只计成功步骤。
3. 读取 `@batch.stats` 节点的 `job_id`，用 `envi_job_status(job_id)` 查看 `result.statistics`。用 `@batch.join` 节点的 `job_id` 调用 [envi_open_job_output](GUI.md)，可把镶嵌图加载到指定 ENVI 视图。
4. 客户端重连后用 `envi_list_workflows()` 找回 ID。列表与详情支持 `offset` 和 `limit`，默认显示 20 项，单页最多 100 项，`next_offset` 为空表示已结束。

## 怎样写步骤

| 引用 | 含义 |
|---|---|
| `$input.red` | 在当前景 inputs 中查找 red 文件 |
| `$step.ndvi` | 引用同一范围内已定义并生成栅格的 ndvi 步骤 |
| `$all.ndvi` | 按 scenes 顺序收集每一景的 ndvi 结果，用于汇总步骤的 input_paths |

- 先逐景执行 `scope=scene` 的步骤，再执行末尾的 `scope=batch` 步骤。每景按数组顺序执行。前向引用、环、引用统计结果作为文件都会被拒绝。
- 每个文件参数都要用引用。合成同一景的多个波段时使用 `"input_paths": ["$input.red", "$input.nir"]`。引用需占据整个值。普通字符串参数按原值传入。
- 可用 [栅格工具](RASTER_TOOLS.md) 中的波段合成、裁剪、重采样、投影转换、光谱指数、波段运算、云掩膜、镶嵌、导出、配色、统计共 11 种操作。工作流不执行自定义脚本、任意 ENVI 任务或桌面指令。
- `args` 沿用单项工具参数。省略 output_path、idempotency_key 和 timeout_sec。可在单个步骤的外层指定 `"format":"dat"` 或 `"format":"tif"`，默认 tif。统计步骤没有文件。`timeout_sec` 每步默认 600 秒，范围 1 到 3600 秒。
- ID 支持中文、字母、数字、下划线与短横线，最长 48 位，组内不区分大小写判重。单次最多 128 景、32 步模板、512 个展开步骤。不同工作流请使用不同输出目录。
- [Sentinel-2 参数模板](examples/sentinel2.json) 以 2021 年示例窗口为例。合成 B04/B08 后计算 NDVI，按 SCL 排除 3、8、9、10 类，统计有效像元并生成可视化副本。根据实际产品元数据核对比例与偏移量。0.15 到 0.83 仅控制显示范围，分析请用 masked 浮点输出。

## 中断、重试与文件保护

`envi_cancel_workflow(workflow_id)` 默认让当前步骤完成后停止。设置 `finish_current=false` 会向当前作业也发出取消请求，可能留有部分文件。持续查询直至终态。全部计算已经结束时仍会显示 succeeded。

独立分支可以继续，失败步骤记作 failed 或具体作业终态，依赖它的步骤记作 blocked。检查节点 error 和对应作业。文件冲突时先确认文件归属，另存需要保留的文件。服务不会自动删除或覆盖。更改参数、文件或输出目录时使用新流程和新键。

对 failed、cancelled、interrupted 状态，用最新的 run 作为 expected_run 恢复。例如当前 run 为 1 时，可向 `envi_resume_workflow` 传入以下对象。

```json
{"workflow_id": "<从状态中复制>", "expected_run": 1, "timeout_sec": 1200}
```

恢复在后台校验。重复提交旧轮次会被拒绝。单步超时覆盖值只适用于本次恢复。成功步骤保留 job_id，失败或未执行步骤重新进入队列。发生意外退出时，还会检查原监督进程及未完成作业。原作业心跳距今不足 60 秒或有活动进程时不能接管。可用 `envi_recover_job(job_id)` 核对阻塞原因。

默认 metadata 校验文件大小、修改时间、常见伴随文件和已成功栅格的元数据。sha256 模式在首次后台执行时和每个输出完成时记录摘要，恢复时会重读这些文件。大文件会增加读盘时间。运行期间保持输入目录稳定。数据集间接引用的外部文件、特殊传感器的整套辅助目录不在完整性保证内。

工作流与作业共用 `runtime/background/jobs.sqlite`。同一个运行目录内逐个执行，每一步完成后释放执行锁。保留运行目录和原始文件路径才能恢复。更换 ENVI 版本、移动数据或修改算法后建议重新预检并新建工作流。

## 本机复测

```powershell
.\.venv\Scripts\python.exe -m unittest test_workflows
.\.venv\Scripts\python.exe verify_workflows.py
.\.venv\Scripts\python.exe verify_sentinel.py --download --workflow
```

最后一条命令首次运行会联网读取公开小窗口。已有缓存可省略 `--download`。加 `--display` 会使用现有的单个桥接会话，在空白视图中加载 RGB 示例并导出 PNG，保留图层。其余两条不会操作 ENVI 窗口。
