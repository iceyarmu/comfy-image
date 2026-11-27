---
name: comfy-image
description: 通过 ComfyUI API 使用 MiniMax H3 Image 或千问 Qwen Image 2.1 文生图、根据有序参考图编辑或合成图片，并将 PNG 下载到本地。适用于用户指定 ComfyUI 或这两种工作流的图片生成请求。
---

# ComfyUI 生图

使用本技能目录里的 `scripts/generate_image.py`，从用户的工作目录运行。需要 Python 3.8+、`requests` 和环境变量 `COMFYUI_API_URL`。服务端需具备对应工作流 JSON 中列出的节点和权重。

## 调用

以下示例用技能目录的绝对路径调用脚本。移动技能后，将命令中的路径替换为实际安装路径。

```powershell
python D:/Projects/comfy-image/scripts/generate_image.py --prompt "雨后的杭州西湖，远山隐在薄雾中" --filename west-lake.png
python D:/Projects/comfy-image/scripts/generate_image.py --reference_image cup.png --prompt "保留 <Picture 1> 中茶杯的形状，把釉色改为浅青色" --filename celadon.png
python D:/Projects/comfy-image/scripts/generate_image.py --model qwen --reference_image person.png coat.png --prompt "让 <image1> 中的人穿上 <image2> 中的外套" --ratio 3:4 --resolution 1K --filename portrait.png
```

| 参数 | 用法 |
|---|---|
| `--prompt`、`--filename` | 必填。每次生成一张图，写入指定的 PNG 路径。相对路径从调用者的当前目录解析。 |
| `--model` | 默认 `h3-image`，也可选 `qwen`。 |
| `--reference_image` | 省略即文生图。传入 1–16 个本地图片路径，按顺序对应 H3 的 `<Picture 1>`、`<Picture 2>` 或千问的 `<image1>`、`<image2>`。 |
| `--ratio` | 默认 `16:9`。还支持 `1:1`、`2:3`、`3:2`、`3:4`、`4:3`、`9:16`、`21:9`。 |
| `--resolution` | `0.5K`、`1K`、`2K`（默认）、`4K`。按比例从基准面积计算宽高，各对齐到最近的 32 像素。 |
| `--seed` | 可选整数。省略时随机生成，日志会打印实际种子。 |

## 结果与恢复

运行脚本直至结束。标准错误输出种子、提交标识和远端任务 ID，标准输出给出已下载 PNG 的绝对路径。将该文件交付给用户。

脚本每 10 秒查询一次历史，每次提交最多等待 30 分钟。若已取得 `prompt_id` 后超时或下载失败，查询 `GET /history/{prompt_id}`。从 `outputs` 中取 H3 的 `output` 或千问的 `485` 节点，将 `images[0]` 的 `filename`、`subfolder`、`type` 作为查询参数交给 `GET /view` 下载。如果提交响应丢失，用日志中的 `client_id` 核对队列和历史，避免重复提交。

2K、4K 任务遇到已确认的显存或采样尺寸执行错误时，脚本沿用种子和参考图，以 1K 重新采样一次，并通过服务端的 `RTXVideoSuperResolution` 节点放大到请求尺寸。两次任务各自的 ID 都会保留在日志中。
