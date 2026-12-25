---
name: douyin-video-analysis
description: "抖音链接或本地短视频分析链路：优先解析最终 CDN 并走 Doubao Coding Plan video_url；标准 Ark Files API 只在显式允许后使用；失败或成本优先时走 SiliconFlow ASR + 关键帧。"
---

# General Short Video Understanding

用于把抖音分享链接、本地 MP4/MOV、聊天平台等视频来源转成可交付的通用视频理解结果。主文件只保留入口规则；历史实测、案例和旧链路细节见 `references/`。默认不要套用任何垂直业务框架，除非用户明确要求某个行业、账号或场景迁移。

## 适用场景

- 通用短视频/本地视频分析：内容理解、画面/口播/字幕提取、结构拆解、摘要与复盘。
- 需要同时看画面、字幕、口播、节奏，而不是只要文字稿。
- 输入可以是抖音分享链接、本地视频文件，或可公网访问的视频 URL。

## 默认分流

### 抖音链接

1. 解析分享页 SSR，拿 `aweme.snssdk.com/.../playwm`，再本地跟随到最终 `douyinvod` CDN。
2. 探测最终 CDN `Content-Length`，不要信旧缓存大小直接放行。
3. `≤50MiB`：默认走 Doubao Coding Plan `video_url`。
4. `>50MiB`：默认阻断或输出计划；可压代理走 Coding Plan base64，或在用户确认后显式走 Files API。
5. 豆包失败、输出不可信、只要口播、或批量成本优先时，切 SiliconFlow ASR + 关键帧。

### 本地或其他远程视频

1. 有公网 URL 时先探测大小，`≤50MiB` 走 Coding Plan `video_url`。
2. 本地小视频可走 Coding Plan base64；大文件先压代理，超过安全请求体上限时阻断。
3. 标准 Ark Files API + Responses 只在显式 `--allow-files-api` 或 `DOUBAO_ALLOW_FILES_API=1` 后使用。
4. 文件可能残缺时，先核对本地字节数、远端大小、`ffprobe` 时长/分辨率，再分析。

### 图文 note 或不可观看作品

- `/note/<id>` 或页面只有图片时，不要宣称“豆包视频理解”；改成图文/截图分析，并说明依据。
- SSR 返回 `status_self_see`、`作品不见了`、`item_list: []` 时，不要伪造完整拆解。交付失败解析：原链接、视频 ID、尝试链路、失败原因、是否拿到播放地址/MP4/豆包结果、下一步需要什么。
- `playwm` 返回 404 但页面可播放时，可用浏览器读取 `video.currentSrc` 或 performance 里的真实视频 CDN，再进入主链路。

## 核心命令

统一入口默认输出 Markdown；产品集成需要稳定契约时显式使用 JSON：

```bash
python3 scripts/analyze_video.py "抖音链接或本地视频" \
  --out-dir /tmp/douyin-analysis-<视频ID> \
  --output-format json --retain-media
```

`--output-format json` 使用内置提示词、校验证据引用并输出 `schema_version=1.0` 信封；`--retain-media` 用 `ffprobe` 验真后只保留不超过 200MiB 的来源副本。普通 Skill 调用继续使用默认 Markdown。

抖音 URL 直读分析：

```bash
python3 scripts/douyin_url_doubao_analyze.py \
  "抖音链接" \
  --out-dir /tmp/douyin-analysis-<视频ID>/doubao-url \
  --timeout 180 --fps 0.5
```

统一路由脚本，自动做大小分流和计费保护：

```bash
python3 scripts/ark_files_responses_video_analyze.py \
  "抖音链接或本地MP4" \
  --out-dir /tmp/douyin-analysis-<视频ID>/ark-video \
  --fps 0.3 --response-timeout 300
```

只看计划，不发模型请求：

```bash
python3 scripts/ark_files_responses_video_analyze.py \
  "抖音链接或本地MP4" \
  --out-dir /tmp/douyin-analysis-<视频ID>/ark-video \
  --dry-run-plan
```

复用已有 `resolved.json`，避免重复拉抖音 SSR；脚本仍会重新探测 CDN 大小：

```bash
python3 scripts/ark_files_responses_video_analyze.py \
  "占位输入" \
  --resolved-json /tmp/douyin-analysis-<视频ID>/ark-video/resolved.json \
  --out-dir /tmp/douyin-analysis-<视频ID>/ark-video-rerun \
  --dry-run-plan
```

确认可以接受标准 Ark 计费后，才显式开启 Files API：

```bash
python3 scripts/ark_files_responses_video_analyze.py \
  "抖音链接或本地MP4" \
  --out-dir /tmp/douyin-analysis-<视频ID>/ark-video \
  --allow-files-api --fps 0.3 --response-timeout 300
```

豆包失败后的本地 ASR + 关键帧兜底：

```bash
python3 scripts/asr_keyframes_fallback.py \
  /tmp/douyin-analysis-<视频ID>/download/<视频ID>.mp4 \
  --out-dir /tmp/douyin-analysis-<视频ID>/asr-keyframes
```

## 计费与安全边界

- 默认小视频接口是 `https://ark.cn-beijing.volces.com/api/coding/v3/chat/completions`。
- 当前默认视频理解模型保持 `doubao-seed-2-0-pro-260215`，可用 `DOUBAO_VIDEO_MODEL` 临时覆盖做灰度。
- 2026-06-23 实测：`doubao-seed-2-1-pro-260628` 是 Seed 2.1 Pro 正式模型 ID，但当前账号未开通标准 Ark 调用；且它不支持 Coding Plan `/api/coding/v3/chat/completions`。不要把 Coding Plan 默认模型直接替换为 Seed 2.1。
- Seed 2.1 Pro 只作为灰度候选：先开通模型，再用标准 Ark `/api/v3/responses` 的 `input_video`/`video_url` 路径测试；确认计费、返回格式、视频/口播覆盖边界后再考虑默认迁移。
- 标准 Ark `/api/v3/files` + `/api/v3/responses` 不是订阅安全默认路径，不能静默切换。
- `≤50MiB` 优先公网 CDN / 平台临时 URL 的 `video_url`；`>50MiB` 默认阻断、压代理或转 ASR。
- `>512MB` 且已确认走 Files API 时，先压到 512MB 内。
- Base64 会膨胀约 33%；大视频不要无脑转 Base64。
- 只读取当前环境变量，不搜索、不打印密钥。常用变量：`DOUBAO_API_KEY`、`DOUBAO_BASE_URL`、`ARK_API_KEY`、`SILI_FLOW_API_KEY`。
- `SILI_FLOW_API_KEY` 缺失时阻断，不带空 Bearer 调用 SiliconFlow。

## 失败降级

出现以下情况，切 ASR + 关键帧或重新取源：

- 豆包接口报错、超时、无响应文件，或 `video_url` 处理失败。
- `curl` 指标显示请求体没上传完，例如 `SIZE_UPLOAD` 明显小于请求体，或 `TIME_STARTTRANSFER=0` 且 `SIZE_DOWNLOAD=0`。
- 豆包 HTTP 200 但正文泛化，例如“无法查看视频”“请提供视频”“未提供视频内容”。这类结果视为 `content_untrusted=true`。
- Files API 上传、预处理、Responses `file_id` 理解失败。
- 任务只需要口播/字幕文本，或批量处理需要压低成本。

兜底结果要说明缺失边界：ASR 可以支撑口播和结构判断；关键帧只做画面核对，不能伪装成完整视频理解。

## 输出模式

轻量模式：用户只问“看看”“讲了什么”“大概说什么”时，只输出核心内容、画面/口播要点、一句话判断、实际分析来源。

完整理解：用户要求完整分析、拆解、复盘或提取结构时，输出画面逐段、口播/字幕、前 3 秒信息、内容结构、关键观点/动作、可复用表达骨架；豆包失败时说明 ASR/关键帧缺了哪些画面信息。

每次都要说明实际观看渠道：

- 已走豆包：说明是公网 URL 直读、代理视频 base64、Files API `file_id`，还是其他路径。
- 未走豆包：说明依据是 ASR 转写、关键帧/截图、平台预览、用户文本，或普通推断。
- 关键帧只是复核时，要写清“主分析来源是豆包，关键帧只是二次校验”。

## 通用理解原则

- 先理解原视频本身：主题、画面、口播/字幕、结构、关键转折、结论或行动建议。
- 不自动套入任何垂直业务框架；只有用户明确要求某个行业、账号或场景迁移时，才做对应迁移。
- 课程/方法类视频：优先拆中心思想、最有价值部分、内容结构和误读边界。
- 用户要求和其他 Agent 讨论时，先完成解析/下载/转写，再发“视频主题 + 转写要点 + 初步判断 + 问题”，不要把完整转写原文塞过去。

## 常用参考

- `references/skillopt-validation-gate.md`：SkillOpt-style 验证门，定义路由、成本、失败诚实和交付质量验收。
- `references/api-paths.md`：API 端点、请求结构和大小分流。
- `references/asr-and-frames.md`：SiliconFlow ASR 与关键帧兜底。
- `references/note-image-fallback.md`：抖音图文作品处理边界。
- `references/output-templates.md`：轻量、完整、图文和失败输出模板。
- `references/troubleshooting.md`：链接失效、假成功、上传失败和隐私处理。
