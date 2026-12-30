# 后台作业与结果核验（0.5 起）

用 `envi_submit_task` 提交 ENVI 任务，参数为 task_name、parameters、idempotency_key 和 timeout_sec（默认 600 秒，范围 1 到 3600）。同键同参返回同一作业，同键改参拒绝。幂等键在同一 runtime 的 SQLite 中持续有效。提交新数据请使用新键和新路径。

- `envi_job_status(job_id)` 返回状态、排队和执行耗时、心跳年龄、结果、日志目录以及输出核验。排队时 queue_position 含前面正在运行的后台任务。引擎不提供可靠进度时 progress 为 null。
- `envi_list_jobs(offset=0, limit=20)` 倒序分页，最多 100 项。列表与详情均标记超时未更新的心跳。
- `envi_cancel_job(job_id)` 发出取消请求，继续查到终态。正常断开客户端后任务仍可执行。执行超时不含排队时间。
- 状态从 queued 到 running，终态为 succeeded、failed、cancelled、timed_out 或 interrupted。运行结果保存在 runtime/background 中。同一 runtime 下后台按入库顺序串行运行，同步调用和目录刷新共用同一引擎锁，不计入后台顺序。多 runtime 之间不共享锁。

## 多景处理（0.8 起）

[工作流](WORKFLOWS.md) 的每一步进入同一个后台队列。可按 job_id 获取结果或预约显示。停止整个流程时用 envi_cancel_workflow，恢复时用 envi_resume_workflow。单独重试子作业会建立独立任务，不会自动更新工作流的依赖。

## 预约显示（0.7 起）

提交后用 `envi_open_job_output(job_id, session_id, view_id)` 关联已启动的 ENVI 目标视图，排队或执行中可预约，计算完成后也可直接显示。默认取 outputs 第一个文件。显示结果在 `envi_job_status` 的 display 字段里，需核实 state 为 shown 和 verified 为 true。已失效会话、被替换的视图、没有核验记录或已修改的文件都会导致显示失败。取消显示使用 `envi_cancel_job_display`，只取消尚未执行的预约。计算结果独立保留。详见 [桌面控制](GUI.md)。

## 异常恢复

1. 非终态任务超过 60 秒无心跳时，execution_unverified 为 true。早先未决的作业会阻塞后续后台作业。先调用 `envi_recover_job(job_id)`，查看 blockers 及已产生的文件。
2. 确认已停止且 can_resolve 为 true 时，可用 `resolve=true` 将作业标记为 interrupted。仍有进程、任务刚更新等情况会拒绝操作。工具不会按旧 PID 杀进程，不推定部分结果有效。
3. 对失败、中断、取消或超时的作业使用 `envi_retry_job`。新幂等键创建独立作业，retry_of 关联原记录，可指定新的 timeout_sec。已有部分输出必须换路径，例如 `output_overrides={"OUTPUT_RASTER_URI":"D:/results/retry_02.dat"}`。保留原记录与部分结果。重试粒度为单作业，没有自动重跑整个工作流。

## 输出保护范围

同步与后台运行在执行前都检查顶层显式 OUTPUT_*_URI（含 URI 数组）和 OUTPUT_DIRECTORY。要求本机绝对路径，父目录已存在，目标文件和常用伴随文件未被占用。目录必须新建或为空。执行前再次核查。避免多个外部进程写同一路径。

持久输出按文件非空、目录内容、可识别栅格格式和元数据核验。栅格回读角点数据块，ENVI Standard 裸数据还核对头文件与最小字节数。匹配预期的字段见 output_validation 中的 checked_fields。没有约束的属性只报告读数。这里没有逐像元科学验收。虚拟、临时或隐式输出无持久性保证，未指定持久文件时 validation_scope 为 no_explicit_files。通用任务按本地用户权限运行，无法约束嵌套 RunTask、原地写入、外部程序和所有厂商专用格式。

可运行 `.venv\Scripts\python.exe -m unittest test_safety`、`verify.py` 和 `verify_background.py`。集成测试仅用新建测试目录和合成数据。
