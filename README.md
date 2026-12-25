# Douyin Video Analysis Skill

通用短视频/本地视频理解 Skill。适用于抖音分享链接、公开视频 URL、本地 MP4/MOV，以及抖音图文 note 的安全分析链路。

这个版本按 **SkillOpt-style** 思路重构：先定义验证门，再接受 Skill 改动。目标不是把文档写长，而是让 Agent 在真实任务里更稳定地做到：路由正确、成本安全、失败诚实、输出可复用。

## 能做什么

- 解析抖音分享链接，尽量找到真实可访问的视频地址。
- 根据视频大小和来源选择分析路径：`video_url`、Coding Plan base64、标准 Ark Files API + Responses、代理视频、ASR + 关键帧。
- 默认保护成本：标准 Ark `/api/v3/files` + `/responses` 必须显式授权才使用。
- 识别“假成功”：HTTP 200 但模型没有真正看到视频时，判为失败并降级。
- 按用户意图输出：轻量理解或完整理解。
- 明确说明实际依据：公开视频地址、base64、Files API `file_id`、代理视频、ASR、关键帧、截图/图文，或失败元数据。

## 目录结构

```text
.
├── SKILL.md
├── references/
│   ├── api-paths.md
│   ├── asr-and-frames.md
│   ├── note-image-fallback.md
│   ├── output-templates.md
│   ├── skillopt-validation-gate.md
│   └── troubleshooting.md
└── scripts/
    ├── ark_files_responses_video_analyze.py
    ├── asr_keyframes_fallback.py
    ├── doubao_video_analyze.py
    ├── douyin_resolver.py
    ├── douyin_url_doubao_analyze.py
    ├── test_ark_video_routing.py
    ├── test_asr_keyframes_fallback.py
    ├── test_doubao_endpoint_guards.py
    └── test_douyin_resolver.py
```

## 环境准备

本地需要：

- Python 3.10+
- Python 包：`requests`
- `ffmpeg` 和 `ffprobe`
- Ark/Doubao API key：`DOUBAO_API_KEY` 或 `ARK_API_KEY`
- 可选 ASR 兜底：`SILI_FLOW_API_KEY`

不要把 key 写进代码，也不要提交 `.env`。

`DOUBAO_BASE_URL`、`ARK_BASE_URL` 和 `--asr-endpoint` 指向的服务会收到对应 API key。只使用你信任的 HTTPS 服务，不要复制陌生人提供的中转地址。

## 安装

```bash
git clone https://github.com/zzc01478-cmyk/douyin-video-analysis.git
cd douyin-video-analysis
python3 -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .venv\Scripts\Activate.ps1
python3 -m pip install -r requirements.txt
```

作为 Codex Skill 使用时，把完整仓库目录放到 Codex 的 skills 目录，并保持 `SKILL.md`、`scripts/` 和 `references/` 的相对结构不变。

## 常用命令

统一入口默认保持 Markdown 输出：

```bash
python3 scripts/analyze_video.py "<抖音链接或本地视频路径>" \
  --out-dir /tmp/douyin-video-run
```

产品集成可改用 `--output-format json`；入口会使用内置结构化提示词并严格校验结果，也可用 `--prompt` 覆盖提示词。媒体请求和重定向会拒绝内网、回环及其他非公网地址。

先看路由计划，不发模型请求：

```bash
python3 scripts/ark_files_responses_video_analyze.py "<抖音链接或本地视频路径>" \
  --out-dir /tmp/douyin-video-plan \
  --dry-run-plan
```

默认安全分析：

```bash
python3 scripts/ark_files_responses_video_analyze.py "<抖音链接或本地视频路径>" \
  --out-dir /tmp/douyin-video-run \
  --fps 0.3 --response-timeout 300
```

确认接受标准 Ark 计费后，才显式开启 Files API：

```bash
python3 scripts/ark_files_responses_video_analyze.py "<抖音链接或本地视频路径>" \
  --out-dir /tmp/douyin-video-ark \
  --allow-files-api --fps 0.3 --response-timeout 300
```

豆包失败后的 ASR + 关键帧兜底：

```bash
python3 scripts/asr_keyframes_fallback.py /path/to/video.mp4 \
  --out-dir /tmp/douyin-video-asr-keyframes
```

## 验证门

每次改 Skill 或脚本后至少跑：

```bash
python3 -m py_compile scripts/*.py
python3 scripts/test_douyin_resolver.py
python3 scripts/test_doubao_endpoint_guards.py
python3 scripts/test_ark_video_routing.py
python3 scripts/test_asr_keyframes_fallback.py
```

更多验收规则见 `references/skillopt-validation-gate.md`。

## 隐私与打包边界

输出目录可能包含真实视频地址、模型响应、上传文件 ID、下载视频、代理视频、转写文本和关键帧。脚本会把顶层输出目录设为仅当前用户可访问；仍然不要把这些目录提交到 GitHub，也不要直接发给别人，任务结束后应及时删除。

公开仓库只保留通用视频理解链路，不包含个人案例、账号策略、内部路径、历史运行产物或密钥。

这些脚本是本地 CLI/Agent 工具，不是可直接暴露到公网的多租户后端。若用于网页服务，还必须在服务层增加登录鉴权、私网/本机 URL 阻断、下载大小限制、任务隔离、速率限制和自动清理；不要把用户提交的任意 URL 原样交给本仓库脚本。

## 许可证

MIT
