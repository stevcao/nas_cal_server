# NAS 媒体计算服务

计算节点从 NAS 领取按文件版本绑定的任务，将原件通过 HTTP Range 下载至本地 SSD，分析后分段上传派生文件并提交结构化结果。Worker 离线期间，NAS 保留任务。单个 Worker 依次处理任务；可用多个 Worker，各自使用独立缓存。

| 任务配置 | 输出 |
| --- | --- |
| `basic-v1` | 图片尺寸、视频编码与时长、缩略图或带时间戳的关键帧 |
| `similarity-v1` | 基础结果、感知哈希、视频高光候选 |
| `vision-v1` | 相似度配置的输出、OpenCLIP 向量与自动标签；可选目标检测、人脸特征、OCR |
| `proxy-v1` | 基础结果及 H.264/AAC MP4 代理视频，最长 60 分钟，分辨率上限 1280×720 |

视频抽帧结果按时间区间缓存，可跨任务和重启复用。每条结果绑定 NAS 文件版本、任务配置和修订号；模型权重的 SHA-256 会记录在视觉结果里。高光候选使用画面清晰度和运动评分。NAS 管理员可用 `compare` 比较两条任务结果，得到精确重复、图片近重复／语义分数或视频匹配时间段。

## 启动

先启动 [NAS 端计算接口](../nas_store_server/README.md#启动计算接口)。然后在计算节点配置：

```bash
cp .env.example .env
# 编辑 .env：设置 NAS_COMPUTE_URL、NAS_COMPUTE_TOKEN 和 SSD 缓存大小。
docker compose up -d --build
docker compose logs -f worker
```

不用 Docker 时可在 Linux 或 macOS 安装 Python 3.11+、FFmpeg 和 ffprobe，运行 `python -m pip install -r requirements.txt`，把相同配置导出为环境变量后运行 `python worker.py`。调试时可用 `--once` 只领取一个任务。本地缓存默认为 64 GiB，缓存目录需由 Worker 独占；原件和处理中间产物必须能放进缓存。

### RTX 4070 和可选模型

Linux 主机需安装 NVIDIA 驱动和 NVIDIA Container Toolkit，Compose 需支持 `gpus`。在 `.env` 里设置 `NAS_MODEL_DIR` 与 `NAS_NVDEC=1`，用 `docker compose -f compose.yaml -f compose.gpu.yaml up -d --build` 启动。NVDEC 解码失败时会使用软件解码。

需要 `vision-v1` 时，再设置 `NAS_BUILD_VISION=1`、`NAS_CLIP_WEIGHTS=/models/已下载的权重文件`。可用 `NAS_CLIP_MODEL` 指定相匹配的架构，默认为 ViT-B-32；`NAS_CLIP_LABELS` 接收逗号分隔的分类词汇。可继续设置 `NAS_YOLO_WEIGHTS` 启用目标检测，`NAS_FACE_DETECTOR` 和 `NAS_FACE_RECOGNIZER` 启用 YuNet/SFace 人脸检测、特征提取与同一文件内的候选人物分组，`NAS_OCR_LANGUAGES=eng+chi_sim` 启用 Tesseract OCR。模型文件需自行放入模型目录。人脸特征在 NAS 管理员侧保存，跨文件人员库和命名界面留待接入存储资产系统。

## 回归验证

在工作区根目录安装两个仓库的基础依赖。设置 `NAS_TEST_DSN` 指向允许创建 schema 的测试 PostgreSQL，再运行：

```bash
python -m unittest discover -s nas_cal_server/tests -v
```

测试使用独立 schema、临时文件目录和本地 HTTP 端口，覆盖图片、视频、代理转码、传输中断、任务接管与幂等写回。
