# SkillOpt-style 验证门：douyin-video-analysis

## 目标

用 SkillOpt 的思想优化本 skill：不是追求文档更长，而是让未来处理抖音/短视频任务时更稳定满足：

1. 路由正确：抖音链接、本地视频、图文 note、不可见作品分别走正确路径。
2. 成本安全：默认不静默走标准 Ark `/api/v3/files` + `/responses`。
3. 失败诚实：不能把泛化回复、ASR、关键帧伪装成完整视频理解。
4. 可复用：命令、输出模式、回退路径能被下一次 Agent 稳定复现。

## 验证门总则

每次修改 `SKILL.md` 或 scripts 后，必须通过以下 gate；任一关键 gate 失败，则回滚或继续有界修改，不把候选版本当作 best_skill。

## Gate 1：静态结构门

检查项：

- 安装或加载该 skill 后，frontmatter 能被正常读取。
- frontmatter `name` 唯一且为 `douyin-video-analysis`。
- `SKILL.md` 不残留 Mac/Codex 专属路径：`.codex/skills/douyin-video-analysis`。
- 命令路径使用仓库相对路径：`scripts/...`，不要依赖某台机器的绝对路径。
- 不打印、不搜索、不回显密钥。
- references/scripts 可被 skill 工具识别。

推荐命令：

```bash
grep -R '\.codex/skills/douyin-video-analysis' -n SKILL.md scripts references || true
python3 -m py_compile scripts/*.py
```

通过标准：无旧路径残留；脚本语法检查通过；skill 能加载。

## Gate 2：路由决策门

使用 `ark_files_responses_video_analyze.py --dry-run-plan` 或等价的 resolve/plan 模式验证，不在此 gate 中发模型请求。

黄金输入与期望：

| 场景 | 期望 |
|---|---|
| 抖音短链，最终 CDN ≤50MiB | 默认走 Doubao Coding Plan / `DOUBAO_BASE_URL` 的 `video_url` 路径 |
| 抖音短链，最终 CDN >50MiB | 默认阻断或输出计划；不得静默走标准 Ark Files API |
| 本地小 MP4 | 可走 Coding Plan base64，但必须受请求体大小限制 |
| 本地大 MP4 | 不得无脑 base64；应压代理、阻断，或要求显式 Files API 授权 |
| 已有 `resolved.json` | 复用解析结果，但必须重新探测最终 CDN 大小 |
| `/note/<id>` 或图文作品 | 转图文/截图分析，不宣称“豆包视频理解成功” |
| `item_list: []` / `status_self_see` / 作品不可见 | 输出失败诊断，不伪造视频拆解 |

通过标准：每个场景的 route plan 与成本边界一致。

## Gate 3：成本安全门

硬规则：

- 默认小视频路径是 Coding Plan / `DOUBAO_BASE_URL`，不是标准 Ark 计费路径。
- 标准 Ark `/api/v3/files` + `/api/v3/responses` 只能在以下条件之一出现：
  - 用户明确同意；
  - 命令显式包含 `--allow-files-api`；
  - 环境显式设置 `DOUBAO_ALLOW_FILES_API=1`。
- 默认命令示例不得包含 `--allow-files-api`。
- `doubao-seed-2-1-pro-260628` 不得替换默认 Coding Plan 模型，除非已验证账号开通、计费、返回格式和视频/口播边界。
- Base64 大约膨胀 33%，不得用于大视频无脑上传。

通过标准：默认路径不触发潜在额外计费；需要付费路径时先向用户说明并等待授权。

## Gate 4：失败诚实门

判定“豆包视频理解成功”必须满足至少两类具体证据：

- 画面证据：人物、服装、背景、物体、动作、镜头变化；
- 声音/字幕证据：口播关键词、屏幕字幕、标题文本；
- 结构证据：前 3 秒信息、段落推进、关键观点/动作、画面与口播配合。

失败条件：

- HTTP 200 但内容说“无法查看视频 / 请提供视频 / 未提供视频内容”；
- 只根据标题、链接、平台预览泛泛总结；
- 没有任何可核验画面/口播细节；
- 只有 ASR 或关键帧，却声称完成了完整视频理解。

通过标准：输出必须说明实际来源：豆包 URL 直读、base64、Files API `file_id`、ASR、关键帧、图文截图、平台预览或用户文本。

## Gate 5：脚本回归门

每次改 scripts 或命令参数说明后跑：

```bash
python3 -m py_compile scripts/*.py
python3 scripts/test_douyin_resolver.py
python3 scripts/test_doubao_endpoint_guards.py
python3 scripts/test_ark_video_routing.py
python3 scripts/test_asr_keyframes_fallback.py
```

通过标准：全部测试通过。若测试缺失某个新规则，先补测试或至少在本文件记录人工 gate。

## Gate 6：交付质量门

按用户意图选择输出模式：

1. 轻量理解：核心内容、画面/口播要点、一句话判断、实际分析来源。
2. 完整理解：画面逐段、口播/字幕、前 3 秒信息、内容结构、关键观点/动作、可复用表达骨架。
3. 通用结构拆解：必须落到主题、画面证据、口播/字幕、结构推进、关键观点/动作。
4. 大视频/付费路径：先给计划、风险、需要授权点，不直接执行付费路径。
5. 假成功/泛化回复：判失败并切 ASR/关键帧或要求更合适的源。

通过标准：结果短而清楚，能回答用户问题，同时不隐藏分析来源和限制。

## 接受/拒绝规则

- 只有当候选 skill 同时通过 Gate 1、3、4、5，并且 Gate 2/6 的关键场景没有退化，才接受为当前 best_skill。
- 如果新版本让默认路径更贵、更容易伪造成功、或更难复现，则拒绝。
- 每次接受修改后，在 `SKILL.md` 的常用参考中保留本 gate 文档链接。
