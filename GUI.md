# ENVI 5.6 桌面控制 · MCP 0.8 / 桥接 0.7

服务共有 48 个 MCP 工具，其中 19 个与桌面有关。桌面操作使用已登录 Windows 会话中的 ENVI 5.6 + IDL 8.8。后台处理可以单独使用。服务启动不会自动打开软件。

## 连接与定位

1. 调用 `envi_gui_status` 查看 sessions。没有窗口时按需调用 `envi_launch(wait_seconds=60)`，启动尚未完成时再次检查状态。连接成功后应看到 bridge_version 为 0.7.0。
2. 调用 `envi_view_state(session_id)`，取得目标 view_id 及 layers 列表。图层按从上到下排列，栅格的 rois 字段是其 ROI 子图层。不要用图层名称代替 ID。
3. 新工具要求明确的 session_id、view_id。ENVI 关闭或重启后必须重新查询 ID。视图被替换时拒绝写入。旧版可继续调用原有 6 个接口。仅更新 Python 服务不能更新已运行的 IDL 桥。
4. 已有普通 ENVI 运行时不支持直接装入 IDL 程序。若已有未桥接的 ENVI + IDL 会话，启动工具可能返回 attach_command，需在相应控制台使用。手动附加旧会话尚未验收。若自行切换会话应先保存原有工作。

## 先算完再显示

用 `envi_submit_task` 或带 idempotency_key 的栅格工具取得 job_id。对已完成或排队中的作业都可调用 `envi_open_job_output`。下列 ID 用真实返回值替换。

```json
{
  "job_id": "<job_id>",
  "session_id": "<session_id>",
  "view_id": "<view_id>",
  "output_index": 0,
  "zoom": true
}
```

- output_index 对应作业 outputs 的 0 基下标。仅接受显式、验证通过的本机栅格输出。无文件、文件夹、缺少栅格核验的历史任务无法自动显示。
- 作业未完成时登记单个目标，重复预约相同目标复用请求。由独立后台进程执行，断开 MCP 后预约仍有效。需要更改目标时先用 `envi_cancel_job_display(job_id)` 取消 pending 预约，原计算继续。
- 作业完成后先复查路径、字节数、修改时间、ENVI 头文件和空间网格。文件改动检测没有对整幅大影像做哈希。通过后在指定视图复用或打开图层，必要时恢复可见、缩放，再核对图层 ID、来源和显隐。
- 用 `envi_job_status` 同时看 state 和 display。state 为 succeeded 只表示计算成功。仅 display.state 为 shown 且 verified 为 true 表示图层已在目标视图回读为可见，不保证未被其他图层遮挡。其他显示状态包括 pending、opening、failed、skipped、cancelled。
- 显示失败不会重跑计算，也不改变计算状态。检查 display.error 和实际视图，重新给出正确目标即可。若客户端意外中断导致 opening 超过 180 秒，可在核实实际图层后显式重试。不会静默切到其他窗口。

## 图层控制

| 工具 | 参数与作用 |
|---|---|
| envi_open_raster | path 传本机数据文件。可传 view_id、view_index 校验目标。重复打开同一文件复用图层 |
| envi_set_raster_display | bands 为 1 基序号列表，灰度一个，RGB 三个。stretch、brightness、contrast、transparency 按需给出 |
| envi_set_layer_visibility | 传 session_id、layer_id 和 visible。支持栅格、矢量、ROI 子图层 |
| envi_zoom_to_layer | 缩放到目标图层的完整范围，栅格返回像元范围 |
| envi_rename_layer | 修改栅格或矢量显示名，源文件名保持不变 |
| envi_move_layer | direction 取 top、bottom、up、down，回读当前图层顺序 |
| envi_remove_layer | 仅从当前视图移除图层。带 ROI 的栅格需先单独处理子图层。无自动保存，移除前请保存需要保留的 ROI |
| envi_open_vector | 打开 .shp 文件，需保留配套文件。已加载时复用并显示 |
| envi_set_vector_style | color 和 fill_color 用 [R,G,B]，每个通道 0..255。面可设 fill，线宽 thickness 1..10，透明度 0..100 |
| envi_export_view | 指定 output_path 导出当前显示内容到新 .png 或 .tif。用 ENVI ChipToFile 获得 TIFF，PNG 由本地 GDAL 转换。输出是当前视图渲染，不保留原栅格科学数值 |

### RGB、拉伸、透明度

[ENVIRasterLayer 的 BANDS 属性](https://www.nv5geospatialsoftware.com/docs/enviRasterLayer.html)只读。更改波段组合时用 [CreateLayer](https://www.nv5geospatialsoftware.com/docs/enviview__createlayer.html) 新建图层并保留原图层及其 ROI，原图层隐藏。**后续操作使用返回的 layer.layer_id**。仅修改拉伸或透明度时沿用现有图层。原图层处于隐藏状态时新图层也保持隐藏，可再显式设为可见。

例如，假定输入顺序为蓝、绿、红、近红外，下列参数显示近红外假彩色。

```json
{
  "session_id": "<session_id>",
  "view_id": "<view_id>",
  "layer_id": "<layer_id>",
  "bands": [4, 3, 2],
  "stretch": "linear 2%",
  "transparency": 0
}
```

透明度 0 为不透明，100 为完全透明。亮度和对比度范围均为 0–100。拉伸可选 linear、linear 1%、linear 2%、linear 5%、equalization、gaussian、logarithmic、no stretch、optimized linear 和 square root。

本机测试的 ENVI 5.6 不接受 CreateLayer 的 COLORMAP 关键字。使用 `envi_colorize_raster` 指定输入、输出、minimum、maximum 和 palette，写单独的三波段 RGB 显示副本。支持 vegetation、water、terrain、thermal 和 gray。超出端点时采用端点颜色，掩膜像元为 [0,0,0]。用 envi_open_job_output 显示这类任务时会设置 1、2、3 波段和 no stretch。统计与科研计算仍使用原始浮点影像。

## ROI

| 工具 | 用法 |
|---|---|
| envi_create_roi | 传父栅格 layer_id、name、points、coordinates、geometry，可指定 RGB color。返回 ROI 自己的 layer_id 和目标栅格像元数 |
| envi_list_rois | 传父栅格 ID，按需设置 include_counts=false 跳过像元计数 |
| envi_save_roi | 传 ROI 子图层 ID 和全新的 .xml 路径。完成后解析 XML，核查 Region |
| envi_open_roi | 传父栅格 ID 和 .xml 或 .roi 路径，roi_index 从 0 开始，默认导入第一个，返回文件中的名称列表 |

points 为 [[x,y], ...]。coordinates 为 pixel 时使用 0 基列、行，为 map 时使用目标栅格 CRS 下的坐标。polygon 多边形自动闭合，需要可用空间参考。pixels 离散像元使用整数像元坐标。复杂图形建议通过 XML 或 SHP 加载，单条桥接请求上限 64 KiB。

原生参考：[添加几何](https://www.nv5geospatialsoftware.com/docs/enviroi__addgeometry.html)、[保存 ROI](https://www.nv5geospatialsoftware.com/docs/enviroi__save.html)、[矢量样式](https://www.nv5geospatialsoftware.com/docs/ENVIVectorLayer.html)、[导出视图](https://www.nv5geospatialsoftware.com/docs/enviview__chiptofile.html)。

## 限制与验收

桥接只接受固定 ENVI 操作。用户路径和名称需要兼容本机 Windows ANSI 代码页。CP936 常用中文已验收，ENVI 数据集识别仍可能拒绝个别生僻文件名。ENVI 打开栅格或矢量时可能在原目录生成 .enp、.qtr 等显示缓存文件。

`verify_gui.py --chinese-path` 检查基本窗口与中文路径并保留测试图层。`verify_desktop.py` 检查新增桌面能力，写入独立测试目录，最后移除本轮测试图层。测试会实际缩放和改变当前视图，使用空白测试会话以免改变工作视图。
