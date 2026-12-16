"""示例：接收视频/音频等二进制输入文件并返回结构化结果与输出文件。"""
import asyncio
import hashlib
import os

from external_mcp import Worker

worker = Worker(
    os.environ["MCP_PLATFORM_URL"],
    os.environ["MCP_REGISTRATION_TOKEN"],
    description="外部 MCP 音视频/文件处理示例",
)


@worker.tool(
    "inspect_media",
    "接收上传的视频或音频文件，计算摘要并生成 Markdown 报告",
    {
        "type": "object",
        "properties": {
            "language": {"type": "string", "description": "输出语言，默认 zh"},
        },
        "additionalProperties": False,
    },
    input_files=[
        {
            "field": "media",
            "description": "待处理的视频或音频文件（如 MP4 / MP3 / WAV）",
            "required": True,
            "accept": ["video/*", "audio/*"],
        }
    ],
    example={"language": "zh"},
    returns="返回文件元信息、SHA-256 及 Markdown 报告下载链接。",
    timeout_seconds=120,
    side_effects=False,
)
async def inspect_media(language: str = "zh") -> dict:
    media = worker.input_file("media")
    assert media is not None
    await worker.report_progress(0.1, total=1.0, message="正在下载输入文件")
    # 流式下载到临时文件（函数结束后自动清理；若用于异步长任务，可传 dest="path/to/save" 保留文件）
    local_path = await worker.download_input(media)
    await worker.report_progress(0.6, total=1.0, message="正在分析媒体内容")
    digest = hashlib.sha256()
    with local_path.open("rb") as stream:
        while chunk := stream.read(64 * 1024):
            digest.update(chunk)
    sha256 = digest.hexdigest()
    report = (
        f"# 媒体分析报告 ({language})\n\n"
        f"- 文件名：`{media.filename}`\n"
        f"- 类型：`{media.content_type}`\n"
        f"- 大小：`{media.size_bytes}` bytes\n"
        f"- SHA-256：`{sha256}`\n"
    ).encode()
    await worker.upload_bytes(report, filename="report.md", content_type="text/markdown")
    await worker.report_progress(1.0, total=1.0, message="处理完成")
    return {
        "language": language,
        "filename": media.filename,
        "content_type": media.content_type,
        "size_bytes": media.size_bytes,
        "sha256": sha256,
    }


if __name__ == "__main__":
    asyncio.run(worker.run())
