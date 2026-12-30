# ENVI MCP 0.8 栅格工具

适用于本地 Windows、ENVI 5.6 和项目的 Python 3.12 虚拟环境。0.8.0 共 48 个 MCP 工具，含 13 个遥感专用工具。可用 `envi_status` 检查服务版本，桌面状态单独查询。

## 调用约定

- 传本机绝对路径。ENVI 文件传数据文件，保留同名头文件。专用写入工具按后缀选择新建 `.dat` 或 `.tif/.tiff`，父目录应已存在。
- **专用工具波段从 1 开始**。窗口的列、行从 0 开始。通用 ENVI 任务仍按原生定义，例如 SubsetRaster 的 BANDS 从 0 开始。
- 统计和所有写入工具默认同步执行。附加 `idempotency_key` 后转给后台，例如 `"idempotency_key":"area1-date1-ndvi-v1"`。保存 job_id，轮询 `envi_job_status`。等 state 为 succeeded 后再使用结果。复用同键会复用原记录。详见[后台说明](BACKGROUND.md)。
- 查看 `result.backend`、`result.envi_task` 和 `output_validation` 核对计算方式与输出。专用写入工具先在目标目录下独立暂存，回读合格后发布并再次核验，数据文件最后就位。大影像需额外临时空间。若强制终止，可能保留临时目录或伴随文件。
- 按路径读取属性、检查对齐无需启动 ENVI。普通像元处理以分块方式执行。ENVI 负责原生任务，本地 Rasterio/GDAL 与 NumPy 负责精确网格、掩膜、统计、算术以及回读。部分 ENVI 结果经本地格式转换输出 TIFF。

## 工具表

| MCP 工具 | 主要参数 | 行为 |
|---|---|---|
| `envi_describe_raster` | path | 波段名称、数据类型、波长、NoData、CRS、范围、像元大小、仿射矩阵及缩放信息。仅报告源文件可读元数据 |
| `envi_check_alignment` | paths、tolerance_pixels | 首幅为基准，核对 CRS、行列及四角位置，默认允许百万分之一像元差。无 CRS 时报告未证实 |
| `envi_raster_statistics` | input_path、bands、histogram_bins | 忽略无效值，逐波段统计原始值，标准差按总体计算。直方图设为 2–1024 箱时执行第二次扫描 |
| `envi_clip_raster` | input_path、output_path，另选 bounds、window、mask_path 之一 | ENVI SubsetRaster 裁矩形。bounds 用源 CRS 的左下右上，向外取整后与原图求交。window 为列、行、宽、高。SHP 或 GeoJSON 按像元中心裁面，面外填 NoData |
| `envi_resample` | resolution 或 reference_path、method | 固定正方形像元大小并保留左上角，边界不足时向外取整。指定参考时复制其完整网格。分类需 nearest，连续值可用 bilinear、cubic |
| `envi_reproject` | epsg 或 reference_path、method | 仅给 EPSG 用 ENVI ReprojectRaster，指定 EPSG 与 resolution 或单给参考影像使用 GDAL 重投影 |
| `envi_layer_stack` | input_paths、output_path | 按输入顺序执行 ENVI BuildBandStack。先核对网格、NoData 和像元类型，不隐式重采样 |
| `envi_mosaic` | input_paths、output_path、nodata | ENVI BuildMosaicRaster，相同像元格网与波段数，输出并集范围，核对尺寸和原点 |
| `envi_band_math` | expression、nodata | B1、B2 等波段、实数、括号与四则运算。使用受限语法树，除零、非有限或无效输入填 NoData。输出 float32 |
| `envi_spectral_index` | index、bands、scale、offset | 有波长元数据时可省略 bands，调用 ENVI SpectralIndex。显式映射按下表计算，不猜测传感器波段 |
| `envi_cloud_mask` | method、excluded_classes、reference_path、apply_to_reference | classes 输出 0 保留、1 排除、255 无效，可把分类图最近邻对齐后直接应用到参考栅格。fmask 需已校正至大气顶反射率的多光谱影像。product 需 ENVI 可识别的传感器产品，后两种保留原生掩膜编码 |
| `envi_export_raster` | input_path、output_path | ENVI ExportRasterToTIFF 或 ExportRasterToENVI。核对数据类型、空间网格、波段数与 NoData。不同格式间非标准标签可能丢失 |
| `envi_colorize_raster` | input_path、output_path、minimum、maximum、band、palette | 分块生成 RGB 渲染副本，支持 vegetation、water、terrain、thermal、gray。用于展示，定量计算继续读原图 |

单栅格处理使用 input_path，合成与镶嵌使用 input_paths，所有写入工具均需 output_path。精确网格处理和面裁剪需要有 CRS 的北向上影像。分辨率使用坐标系单位。面 SHP 需要 .prj，GeoJSON 未指定 CRS 时按 EPSG:4326。若要填背景而源图没有 NoData，请显式给出数据类型范围内不会与有效值冲突的 nodata。

## 显式波段映射

| 指数 | 角色名，需传对应的波段序号 |
|---|---|
| NDVI | nir、red |
| GNDVI | nir、green |
| NDWI | green、nir |
| MNDWI | green、swir1 |
| NDMI | nir、swir1 |
| NDBI | swir1、nir |
| NBR | nir、swir2 |
| EVI | nir、red、blue |
| SAVI | nir、red |

前七项按表中顺序用差除以和。显式 EVI 采用 2.5 × (近红外 − 红) / (近红外 + 6 × 红 − 7.5 × 蓝 + 1)，SAVI 取 L=0.5。反射率按原值乘 scale 再加 offset。EVI 和 SAVI 必须给 scale，已是反射率时填 1。比例及偏移需根据当前产品元数据填写。

## 真实 Sentinel-2 小样区示例

先用 `envi_check_alignment` 确认 B04、B08 网格一致。用 `envi_layer_stack` 按 B04、B08 顺序输出双波段影像。调用 `envi_spectral_index` 时按合成后的顺序指定波段。

```json
{
  "input_path": "D:/results/B04_B08.dat",
  "output_path": "D:/results/ndvi.tif",
  "index": "NDVI",
  "bands": {"red": 1, "nir": 2},
  "scale": 0.0001
}
```

调用 `envi_cloud_mask` 时可直接传入分辨率不同的 SCL 分类图。示例选用 [SCL 类别表](https://custom-scripts.sentinel-hub.com/custom-scripts/sentinel-2/scene-classification/)中的 3、8、9、10。其他类别是否剔除取决于研究目标。

```json
{
  "method": "classes",
  "input_path": "D:/results/SCL.tif",
  "reference_path": "D:/results/ndvi.tif",
  "apply_to_reference": true,
  "excluded_classes": [3, 8, 9, 10],
  "output_path": "D:/results/ndvi_masked.tif"
}
```

最后用 `envi_raster_statistics` 核对有效像元数与指数范围。测试使用 [公开 Sentinel-2 COG](https://registry.opendata.aws/sentinel-2-l2a-cogs/) 的 S2A_50RNU_20210928_0_L2A 小窗口，包含修改后的 2021 年 Copernicus Sentinel 数据。该测试验证掩膜应用和数值一致性，不衡量云识别精度。

## 本机复测

在项目目录依次运行。每次生成独立报告，保存在 validation 或 connection 下。

```powershell
.\.venv\Scripts\python.exe -m unittest -v test_safety test_desktop_jobs
.\.venv\Scripts\python.exe verify.py
.\.venv\Scripts\python.exe verify_background.py
.\.venv\Scripts\python.exe verify_rasters.py --quickbird
.\.venv\Scripts\python.exe verify_sentinel.py --download
.\.venv\Scripts\python.exe verify_catalog.py
.\.venv\Scripts\python.exe connect_with_codex.py
```

其中 --quickbird 需要本机 ENVI 自带的 QuickBird 示例并只处理其副本。去掉后只测合成数据。--download 在首次运行时按窗口读取公开数据，已有缓存可省略。Codex 客户端测试使用独立临时上下文。这里没有重启桌面客户端、覆盖用户影像或重新验证 GUI。
