# Ogg Opus 录音抢救服务（opus-salvage）

面向口述史工作流：把拷出后**可能损坏的单逻辑流、单声道 Ogg Opus 录音**上传到 FastAPI 服务。
服务会：

1. 逐页解析 Ogg 容器，对**坏魔数、CRC 错误、页号跳号、截断**等缺陷给出**文件字节偏移和原因**；
2. 头部（OpusHead）损坏时**拒收整个上传且不留任何作业状态**，后续上传不受影响；
3. 只保留两侧都能完整定位的音频包；**任何跨缺口的包整包舍弃**，绝不拼接半个包；
4. 以原录音**首个可播放样本为 0**，按 **48 kHz** 采样坐标输出每段的采样起止位置；
5. 每段可单独下载为 **16 位 PCM WAV**，WAV 采样数严格等于清单区间长度；
6. 记录**清单生成耗时、首次取段耗时，以及扣除原件之外的占盘峰值**；
7. 档案员补齐馆藏标签后，可凭作业号提交**重封装替代件**：分页与标签可变，音频包与解码 PCM
   必须逐包、逐样本一致；替换成功后转写组在**原地址**下载到的原件即替代件本身（逐字节相同）。

> 解码与 PCM 量化统一走容器内的 `ffmpeg`。完好录音直接解码原件，其 WAV 的 PCM 与
> `ffmpeg -i 原件.ogg -c:a pcm_s16le` **逐样本完全一致**（实测 maxdiff = 0）。

---

## 目录结构

```
opus-salvage/
├── app/
│   ├── ogg.py          # Ogg 页解析、CRC、包重组、合规 Ogg 流重建
│   ├── opus.py         # OpusHead 校验、TOC 标称时长、OpusTags 构造、结构检查
│   ├── salvage.py      # 抢救引擎：缺陷分类、包取舍、采样锚定、分段、ffmpeg 解码
│   ├── replacement.py  # 替代件规则：完整单流单声道校验、音频包/PCM 逐样本比对
│   ├── remux.py        # 规范重封装：仅改分页/标签/序列号，音频包原样保留
│   ├── storage.py      # 作业落盘、不可变版本库、崩溃对账、WAV 缓存、占盘计量
│   └── main.py         # FastAPI 路由
├── scripts/
│   ├── make_samples.py            # 生成完好样件与“跨页包被坏页切断”样件
│   ├── make_replacement_sample.py # 生成合规重封装替代样样件并核对 PCM
│   └── verify_engine.py           # 引擎端到端核对脚本
├── samples/
│   ├── good/interview_good.ogg
│   ├── corrupted/interview_cross_page_cut.ogg
│   └── replacement/interview_good_remuxed.ogg   # 分页/标签不同、PCM 完全相同
├── tests/            # 52 个 pytest（容器/引擎/HTTP/替代件/崩溃恢复）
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
“扣除原件的占盘峰值/当前值”。版本库里的各版原件不计入。

### 5) 下载现行原件（替代件换入后仍是同一地址）

```bash
curl -OJ http://localhost:8000/jobs/<job_id>/original
```

返回的始终是**当前版本原件**：从未替换时是上传原件；替换成功后是最近一次确认的替代件，
且与提交的替代件**逐字节相同**（响应带 `Content-Disposition` 附件名与清单里的文件名）。

### 6) 提交重封装替代件

```bash
curl -X POST http://localhost:8000/jobs/<job_id>/replacement \
  -F "file=@samples/replacement/interview_good_remuxed.ogg;type=audio/ogg"
```

成功返回（节选）：

```json
{
  "accepted": true,
  "status": "replaced",
  "version": 2,
  "size": 23328,
  "sha256": "450523201c8c…771d6",
  "manifest": "/jobs/<job_id>/manifest",
  "original": "/jobs/<job_id>/original",
  "audio_packet_count": 151,
  "pcm_sample_count": 144000,
  "pagination_changed": true,
  "tags_changed": true
}
```

随后 `GET /jobs/<job_id>/original` 下载到的字节与提交的替代件完全一致；
`GET /jobs/<job_id>/segments/0/wav` 的**地址不变、WAV 字节不变**（PCM 没有变化，缓存按新版重渲染）。

清单中新增两个字段：`current_source`（现行版本号、文件名、大小、SHA-256、提交时间）与
`source_history`（每一版原件的同样信息，`v1` 为首次上传，旧版永久保留、不可变）。

#### 替代件必须同时满足的规则

现行原件与候选替代件**各自**都必须是**完整的单逻辑流、单声道 Ogg Opus**：

- 页魔数、版本、CRC、页号连续性全部合规，无坏页、无重同步缺口；
- 有且仅有一个逻辑流序列号，首页带 BOS、末页带 EOS（**缺尾拒收**）；
- OpusHead 完好且声明 1 个声道；全部音频包通过 Opus 结构检查且可被 ffmpeg 完整解码。

在此基础上，替代件与现行原件之间：

- **音频包的内容与顺序必须逐字节相同**（数量一致、逐包 `bytes` 相等）；
- 分页（页边界、每页包数、序列号）与 OpusTags 标签**允许改变**；
- 两边解码出的 48 kHz PCM **长度相同且逐样本一致**（`np.array_equal`，不允许任何样本差异）。

任何一条不满足都返回 **HTTP 422**，`reason` 为稳定的机器可读码，`detail` 为人话解释，
容器缺陷另附带字节偏移的 `defects`；**旧原件与清单原样保留**，作业仍停留在替换前的版本。

| `reason` | 触发情形 |
| --- | --- |
| `container_defect` | 坏页/CRC/跳号/截断等 Ogg 容器缺陷（含缺尾的截断页） |
| `missing_end_of_stream` | 末页没有 EOS 标志，录音尾部缺失 |
| `multiple_logical_streams` | 文件含多个逻辑流序列号 |
| `not_mono` | OpusHead 声明的声道数不是 1 |
| `not_ogg_opus` / `invalid_opus_head` | 找不到或无法解析 OpusHead |
| `invalid_opus_packet` / `undecodable_stream` | 音频包结构非法或 ffmpeg 无法解码 |
| `audio_changed` | 音频包数量/顺序/任一字节发生变化（含丢包、调序、改音频字节） |
| `pcm_mismatch` | 音频包表面一致但解码 PCM 存在样本差异 |

> 注：当前原件本身有未修复缺陷的作业不能替换（规则要求两边都是完整单流），
> 接口同样返回 422 并保留受损原件与原清单。

### 7) 强停与重启的一致性

落盘采用**清单先行（manifest-first）的原子提交**，作业目录布局：

```
jobs/<job_id>/
├── source.ogg            指向 versions/vN.ogg 的符号链接（现行原件）
├── manifest.json         清单（含 current_source 与 source_history）
├── versions/v1.ogg …     每一版已确认原件，只增不改
└── segments/<i>.wav      按需渲染的 WAV 缓存
```

一次替换的顺序是：① 新版写入不可变的 `versions/vN.ogg` → ② 原子改写清单指向 vN
（`os.replace`，任何时刻读到的清单都是完整 JSON）→ ③ 交换 `source.ogg` 符号链接并清 WAV 缓存。
服务启动时（以及每次读作业前）执行对账 `reconcile_job`：

- 强停发生在 ① 之后、② 之前：清单仍指向旧版，重启后继续服务旧版，暂存文件不影响任何状态；
- 强停发生在 ② 之后、③ 之前：清单已确认新版，重启后对账把符号链接补到新版，
  **已确认的替换仍可读到**；
- 旧版作业（早期的普通文件 `source.ogg`）首次对账时自动迁入版本库，字节不变。

因此重启后**原件与清单必属同一版本**，不会出现“清单说 v2、下载到 v1”的错配。

### 8) 头部损坏 → 拒收（422），且不留作业

```bash
curl -X POST http://localhost:8000/upload -F "file=@bad_head.ogg;type=audio/ogg"
# HTTP 422
# {"accepted": false, "reason": "Opus identification header is damaged (...)", "defects": [...]}

curl http://localhost:8000/jobs        # 拒收不会产生任何 job，下一次上传照常工作
```

其它端点：`GET /health`、`GET /jobs`、`GET /jobs/<job_id>/original`、
`POST /jobs/<job_id>/replacement`。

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
python scripts/make_replacement_sample.py   # 合规替代样样件（PCM 与完好件逐样本一致）
```

`samples/replacement/interview_good_remuxed.ogg` 由 `app/remux.py` 生成：音频包逐字节原样保留、
顺序不变，而 Ogg 序列号、分页（每页包数上限改小，页数 6 → 7）与 OpusTags 全部重写，
末页 granule 沿用原件以保持精确解码长度；脚本用 ffmpeg 双向解码断言 PCM 完全相同后才落盘。

---

## 本地开发与测试（不使用 Docker）

需要本机有 `ffmpeg`。

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
# 让样件/测试能找到 ffmpeg（按实际路径）
export SALVAGE_FFMPEG=/usr/bin/ffmpeg

python scripts/make_samples.py
python scripts/make_replacement_sample.py
pytest -q                      # 52 passed
python scripts/verify_engine.py
```

---

## 设计边界（余项）

- 仅接收**单逻辑流、单声道** Ogg Opus；多声道在 OpusHead 校验阶段拒收（422）。
- 替代件比对基于“音频包逐字节一致 + 解码 PCM 逐样本一致”双重保证；允许容器层面的分页、
  序列号、OpusTags 变化，但 OpusHead（含 pre-skip）与全部音频包不得改变。
- 损坏录音中某段最后一个 Opus 帧若为非标称短帧、且其精确长度无法从相邻好页 granule
  隔离时，区间长度以 ffmpeg 实际解码输出为准（WAV 仍保证采样数 == 区间长度）。
- 占盘峰值是进程内对作业目录的高水位采样；服务重启后从当前文件重新建立基线，
  版本库（各版原件）始终不计入“额外占盘”。
- 历史版本只增不改、不做垃圾回收：每次替换保留全部旧版原件，以满足“保留旧原件和清单”。
