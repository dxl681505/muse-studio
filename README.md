# Muse Studio — 本地「1 主 N 从」多模态视频导演台

用可控的 **本地主控编排器（Master Orchestrator）+ 混合多 API 路由 + FFmpeg 合成引擎**，替代高封号风险、不可控的 Meta Muse 多账号互联玩法。

## 核心能力

- **4 阶段流水线 + 3 道人工审批卡点（HITL）**
  1. **脚本拆镜（LLM Worker）**：生成全局画风圣经（Style Bible）、角色一致性锚点与 N 镜分镜脚本，支持手动编辑后再放行。
  2. **风格生图（Image Worker）**：并发绘制首帧，自动注入画风圣经，支持 **Failover 故障切换**、**Race 并发赛跑（A/B 候选选优）** 与 **单镜重抽**。
  3. **并行图生视频（Video Worker）**：基于已批准首帧并发生成动态片段，限流/额度耗尽时自动切备用渠道。
  4. **FFmpeg 成片合成（Composer Worker）**：自动归一化分辨率与帧率、计算 `xfade` 淡入淡出转场、混音 TTS + 环境 BGM、烧录 UTF-8 中文字幕，输出 `final.mp4` 与 `subtitles.srt`。
- **零 API Key 可开箱运行**：未配置任何真实 API Key 时自动启用内置 Mock 引擎（Pillow CJK 分镜帧 + FFmpeg `zoompan` 真运镜视频 + 轻音轨/BGM + 真字幕烧录）。
- **混合多渠道自由切换**：在 `.env` 填入国内（DeepSeek / 火山方舟豆包·Seedream·Seedance / 阿里万相 / 可灵）或海外（OpenAI / Gemini Imagen / Fal.ai）任一 Key 后，系统自动优先调度真实 API，失败或 429 自动降级切换。

## 快速启动

```powershell
cd C:\Users\Administrator\.gemini\antigravity\scratch\muse-studio
.\start.ps1
```

打开浏览器访问：<http://127.0.0.1:8765>

## 接入真实模型 API

1. 复制 `.env.example` 为 `.env`
2. 填入任意你想启用的 API Key（例如 `DEEPSEEK_API_KEY`、`ARK_API_KEY`、`DASHSCOPE_API_KEY`、`KLING_API_KEY`、`OPENAI_API_KEY`、`GEMINI_API_KEY`、`FAL_API_KEY`）
3. 如需调整优先级、并发上限或轮询超时，编辑 `config/providers.yaml`
4. 重启服务后，左侧「渠道路由状态」面板会显示已激活的真实 API 数量。

## Windows 安装包使用（推荐，免环境配置）

双击运行打包好的安装程序：`release\MuseStudio-Setup-0.1.0-win64.exe`（已内置 Python 运行时与 FFmpeg/FFprobe）。

- 安装目录：默认 `%LOCALAPPDATA%\Programs\Muse Studio\`（无需管理员权限）
- 用户数据与成片目录：`%LOCALAPPDATA%\MuseStudio\`
- 桌面或开始菜单启动 **Muse Studio** 后会自动在系统托盘常驻并打开浏览器控制台 `http://127.0.0.1:8765`
- 右键系统托盘图标可快速打开控制台、成片目录、`.env` 配置文件或退出程序
- 支持在网页左下角点击 **「⚙ 配置 API 密钥」** 直接填入密钥并实时热生效

### 从源码重新构建 Windows 安装包

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
winget install --id JRSoftware.InnoSetup
.\build\build_installer.ps1
```

## 运行自动化测试

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
