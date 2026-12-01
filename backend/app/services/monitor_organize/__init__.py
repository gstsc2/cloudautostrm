"""监控整理模块：云盘目录监控 → 识别 → 分类 → 重命名 → 移动入库 → 刷库。

子模块分工：
- scanner   扫描目录树，按指纹比对出「新增 / 有变化」的文件
- identify  识别（规则阶 → TMDB 阶 → AI 阶）
- classify  按分类规则表决定落到哪个分类目录
- naming    套命名模板 + 词表替换
- ai_provider  OpenAI 兼容的 AI 客户端（未配置/不可用时静默降级）
- applier   出计划表 / 执行移动改名
- runner    把上面几步串起来并落库
"""

from __future__ import annotations

__all__ = ["scanner", "identify", "classify", "naming", "applier", "runner", "ai_provider"]
