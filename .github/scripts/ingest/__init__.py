"""ingest — upload 投递摄取管道脚本包。

子模块：
    _llm       LLM 网关助手（文本、视觉 image_url、联网检索、STT），复用 LLM_API_* 环境变量
    ocr        图片 → 文字（视觉模型）
    proofread  歌词草稿文字校对（LLM）
    stt        音频 → 词级时间戳（网关 whisper-1）
    organize   汇总 OCR/STT/校对结果 + manifest → res/<专辑>/ 结构
    pipeline   单入口编排：扫描投递目录，依次跑上述步骤
"""
