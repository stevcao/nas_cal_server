# NAS 媒体计算服务

`nas_cal_server` 是本地 AI 媒体管理平台的计算端仓库，计划部署在配有 NVIDIA GPU 的台式机上，按需运行图片和视频分析任务。

## 规划职责

- 图片分析：使用 CLIP 提取图像向量，支持以图搜图；使用 YOLO、InsightFace 和 PaddleOCR 识别物体、人脸和文字。
- 视频分析：使用 FFmpeg + NVDEC 硬件解码和抽帧，再对关键帧进行识别并汇总视频标签。语音转写作为可选能力。
- 多模态描述：通过 Ollama / Qwen2.5-VL 为图片和视频关键帧生成描述和中文标签。

## 与 NAS 协作

计算节点从 [NAS 存储服务](https://github.com/stevcao/nas_store_server) 的队列领取任务，通过 SMB/NFS 挂载读取媒体原件，并将分析结果写回 NAS。台式机开机后继续处理积压任务。

## 部署与进度

计划在支持 NVIDIA 容器运行时的台式机上使用 Docker Compose 部署，目标硬件为 RTX 4070。运行环境需要能访问 NAS 的媒体共享和任务队列。当前为仓库初始化阶段，Worker 代码和部署配置待实现。

完整方案见工作区的 `doc/AI媒体平台_自研与发布部署方案.md`。
