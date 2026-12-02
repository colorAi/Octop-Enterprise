"""Company-authoritative services for the desktop Octop execution runtime."""

PROTOCOL_VERSION = 1
MODEL_STREAM_READ_TIMEOUT_SECONDS = 600
MODEL_RESUME_WINDOW_SECONDS = 600

DESKTOP_TOOL_NAMES = frozenset(
    {
        "execute",
        "ls",
        "read_file",
        "write_file",
        "edit_file",
        "glob",
        "grep",
        "write_todos",
        "current_time",
        "memory_search",
        "memory_get",
        "remember",
        "search_knowledge",
        "company_generate_image",
        "company_generate_video",
        "company_synthesize_speech",
        "company_transcribe_audio",
        "company_web_search",
        "send_local_file",
        "load_company_skill",
    }
)
