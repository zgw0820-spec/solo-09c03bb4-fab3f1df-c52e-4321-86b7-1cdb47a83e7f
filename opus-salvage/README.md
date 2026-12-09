# Ogg Opus 录音抢救服务（opus-salvage）

面向口述史工作流：把拷出后**可能损坏的单逻辑流、单声道 Ogg Opus 录音**上传到 FastAPI 服务。
服务会：

1. 逐页解析 Ogg 容器，对**坏魔数、CRC 错误、页号跳号、截断**等缺陷给出**文件字节偏移和原因**；
2. 头部（OpusHead）损坏时**拒收整个上传且不留任何作业状态**，后续上传不受影响；
3. 只保留两侧都能完整定位的音频包；**任何跨缺口的包整包舍弃**，绝不拼接半个包；
4. 以原录音**首个可播放样本为 0**，按 **48 kHz** 采样坐标输出每段的采样起止位置；
5. 每段可单独下载为 **16 位 PCM WAV**，WAV 采样数严格等于清单区间长度；
6. 记录**清单生成耗时、首次取段耗时，以及扣除原件之外的占盘峰值**。

> 解码与 PCM 量化统一走容器内的 `ffmpeg`。完好录音直接解码原件，其 WAV 的 PCM 与
> `ffmpeg -i 原件.ogg -c:a pcm_s16le` **逐样本完全一致**（实测 maxdiff = 0）。

---

## 目录结构

```
opus-salvage/
├── app/
│   ├── ogg.py        # Ogg 页解析、CRC、包重组、合规 Ogg 流重建
│   ├── opus.py       # OpusHead 校验、TOC 标称时长、结构检查
│   ├── salvage.py    # 抢救引擎：缺陷分类、包取舍、采样锚定、分段、ffmpeg 解码
│   ├── storage.py    # 作业落盘、WAV 缓存、占盘峰值计量
│   └── main.py       # FastAPI 路由
├── scripts/
│   ├── make_samples.py   # 生成完好样件与“跨页包被坏页切断”样件
│   └── verify_engine.py  # 引擎端到端核对脚本
├── samples/
│   ├── good/interview_good.ogg
│   └── corrupted/interview_cross_page_cut.ogg
├── tests/            # 31 个 pytest（容器/引擎/HTTP）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── requirements-dev.txt
```

---

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ，交互式文档在 /docs
```

数据写入命名卷 `salvage_data`（容器内 `/data`），原件、清单、缓存 WAV 都在其中。
停止并保留数据：`docker compose stop`；清空：`docker compose down -v`。

可用环境变量：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `SALVAGE_DATA_DIR` | `/data` | 作业根目录 |
| `SALVAGE_FFMPEG` | `ffmpeg` | ffmpeg 可执行文件 |
| `SALVAGE_MAX_BYTES` | `209715200` | 上传大小上限（200 MB） |

---

## API 示例

### 1) 上传录音，拿到清单

```bash
curl -X POST http://localhost:8000/upload \
  -F "file=@samples/corrupted/interview_cross_page_cut.ogg;type=audio/ogg"
```

返回（节选）：

```json
{
  "accepted": true,
  "job_id": "6249996f454b47108146bdc56e7b7d52",
  "manifest": "/jobs/6249996f454b47108146bdc56e7b7d52/manifest",
  "report": {
    "discarded_packet_count": 1,
    "segments": [
      {"index": 0, "start_sample": 0,    "end_sample": 1920,  "sample_count": 1920,  "packet_count": 2},
      {"index": 1, "start_sample": 2568, "end_sample": 144168,"sample_count": 141600,"packet_count": 148}
    ],
    "defects": [
      {"type": "bad_crc", "offset": 1426,
       "reason": "stored CRC 0x9214093c does not match computed CRC 0x74fe3459; page payload is corrupt",
       "page_sequence": 3}
    ]
  },
  "metrics": {
    "manifest_generation_ms": 26.938,
    "first_segment_fetch_ms": null,
    "extra_disk_peak_bytes": 0,
    "extra_disk_current_bytes": 0
  }
}
```

坐标约定写在清单的 `coordinate_origin` 字段：**样本 0 = 原录音首个可播放样本**
（编码器 pre-skip 已扣除），所有位置都是 48 kHz PCM 采样下标。

### 2) 查看完整清单

```bash
curl http://localhost:8000/jobs/<job_id>/manifest
```

### 3) 下载某一段为 16 位 PCM WAV

```bash
curl -OJ http://localhost:8000/jobs/<job_id>/segments/0/wav
# 单声道、48 kHz、16-bit；data 区字节数 == sample_count * 2
```

首次下载会渲染并缓存，耗时记入 `first_segment_fetch_ms`；之后命中缓存。

### 4) 查看指标

```bash
curl http://localhost:8000/jobs/<job_id>/metrics
```

```json
{"metrics": {
  "manifest_generation_ms": 26.938,
  "first_segment_fetch_ms": 29.842,
  "extra_disk_peak_bytes": 290565,
  "extra_disk_current_bytes": 290565
}}
```

`extra_disk_*` 只统计**原件 `source.ogg` 之外**的文件（清单、各段 WAV），即题目要求的
“扣除原件的占盘峰值/当前值”。

### 5) 头部损坏 → 拒收（422），且不留作业

```bash
curl -X POST http://localhost:8000/upload -F "file=@bad_head.ogg;type=audio/ogg"
# HTTP 422
# {"accepted": false, "reason": "Opus identification header is damaged (...)", "defects": [...]}

curl http://localhost:8000/jobs        # 拒收不会产生任何 job，下一次上传照常工作
```

其它端点：`GET /health`、`GET /jobs`。

---

## 缺陷如何判定与处置

| 缺陷类型 `type` | 触发条件 | 处置 |
| --- | --- | --- |
| `bad_magic` | 页边界不是 `OggS` | 报偏移，向后搜索下一个魔数重新同步 |
| `bad_crc` | 按 RFC 3533 重算 CRC 与页内不符 | 报偏移；该页及它触碰的包全部染污 |
| `sequence_gap` | 页序号不连续 | 报偏移；缺口期间打开的包染污 |
| `truncation` | 页头/段表/载荷在 EOF 处不完整 | 报偏移；未终止的末包整包舍弃 |
| `bad_version` | Ogg 结构版本非 0 | 报偏移，页判坏 |
| `stranded_continuation` | 续页找不到来源包 | 来源不可信，相关包染污 |
| `foreign_logical_stream` | 页 serial 与 OpusHead 不同 | 忽略该逻辑流 |
| `invalid_opus_packet` | 保留包未过 Opus 结构检查 | 整包舍弃 |

**跨缺口包整包舍弃**的实现要点：重组器先把每页拆成物理片段并按“跨页打开”关系聚合成包，
再把任何触碰坏页/缺口/EOF 的包标记为 `tainted`；只有 `complete` 且未染污的包才进入分段。
这样坏页两侧那些自身完整、可独立定位的包都能保留，而被坏页切断的那个包不会被拼回去。

分段采样位置用 Ogg 页 granule position（pre-skip 调整后）锚定；每段重建成一个
pre-skip 为 0 的合规单流 Ogg 再交 ffmpeg，因此解码输出的第一个样本就是该段起点，
长度与区间一致。

---

## 样件说明

两个样件由 `scripts/make_samples.py` 用 numpy 合成 3 秒 48 kHz 单声道信号后编码生成：

- `samples/good/interview_good.ogg`：完好件。引擎导出**恰好一段**，其 PCM 与
  ffmpeg 直接解码原件逐样本一致。
- `samples/corrupted/interview_cross_page_cut.ogg`：把中间一页的**一个 Opus 包切成跨页**，
  再翻转其续页的一个载荷字节使 CRC 失败。结果**恰好 1 个跨页包被整包舍弃**，
  两侧完整包分别成为两段。坐标基于原录音 granule，因此两段之间保留被丢弃包造成的真实空档
  （实测第一段 `[0, 1920)`、第二段 `[2568, 144168)`，中间缺 648 个样本；两段各自的 WAV
  采样数分别为 1920 与 141600）。

重新生成：

```bash
python scripts/make_samples.py
```

---

## 本地开发与测试（不使用 Docker）

需要本机有 `ffmpeg`。

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
# 让样件/测试能找到 ffmpeg（按实际路径）
export SALVAGE_FFMPEG=/usr/bin/ffmpeg

python scripts/make_samples.py
pytest -q                      # 31 passed
python scripts/verify_engine.py
```

---

## 设计边界（余项）

- 仅接收**单逻辑流、单声道** Ogg Opus；多声道在 OpusHead 校验阶段拒收（422）。
- 损坏录音中某段最后一个 Opus 帧若为非标称短帧、且其精确长度无法从相邻好页 granule
  隔离时，区间长度以 ffmpeg 实际解码输出为准（WAV 仍保证采样数 == 区间长度）。
- 占盘峰值是进程内对作业目录的高水位采样；服务重启后从当前文件重新建立基线。
