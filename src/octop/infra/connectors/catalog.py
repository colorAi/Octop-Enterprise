"""Static connector catalog — bundled presets for HTTP MCP services."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from octop.i18n import tr

AuthKind = Literal[
    "personal_token",
    "oauth2",
    "auth_code",
    "api_key",
    "imap_app_password",
    "session_cookie",
    "api_credentials",
    "custom_fields",
]

CredentialFieldType = Literal["text", "password", "url", "tags"]
RemoteTransport = Literal["raw_http", "streamable_http", "sse"]
McpMode = Literal["remote", "gateway", "internal"]
ConnectorCategory = Literal[
    "office",
    "knowledge",
    "travel",
    "productivity",
    "media",
    "professional",
    "self_hosted",
]


@dataclass(frozen=True)
class ConnectorCredentialField:
    key: str
    label: str
    field_type: CredentialFieldType = "text"
    required: bool = True
    placeholder: str | None = None
    help: str | None = None
    secret: bool = False


@dataclass(frozen=True)
class ConnectorCatalogEntry:
    kind: str
    name: str
    description: str
    auth_kind: AuthKind
    doc_url: str
    icon: str
    color: str
    phase: Literal["available", "coming_soon"]
    # remote: harness talks to the vendor URL.
    # gateway: in-process Python adapter; harness config is a name-only placeholder.
    # internal: Octop-hosted HTTP MCP at /api/internal/mcp; harness loads via HTTP.
    mcp_mode: McpMode
    category: ConnectorCategory
    quick_auth_url: str | None = None
    login_url: str | None = None
    guide_url: str | None = None
    manual_url: str | None = None
    auth_hint: str | None = None
    # Optional allowlist of tool names exposed to the LLM.
    # None means no restriction (all tools from the MCP server are available).
    allowed_tools: tuple[str, ...] | None = None
    # Catalog-driven remote MCP OAuth (Notion / Ardot / Linear…):
    # when auth_kind=oauth2 + mcp_mode=remote/internal and issuer + mcp_url are set,
    # Octop uses DCR + PKCE against oauth_issuer and talks to mcp_url.
    oauth_issuer: str | None = None
    mcp_url: str | None = None
    oauth_resource: str | None = None
    oauth_scopes: str | None = None
    mcp_user_agent: str | None = None
    credential_fields: tuple[ConnectorCredentialField, ...] = ()
    remote_transport: RemoteTransport = "raw_http"


def is_inprocess_gateway(entry: ConnectorCatalogEntry) -> bool:
    """Harness injects Python adapter tools; config is a name-only placeholder."""
    return entry.mcp_mode == "gateway"


def uses_internal_http_mcp(entry: ConnectorCatalogEntry) -> bool:
    """Harness loads Octop-hosted HTTP MCP at ``/api/internal/mcp``."""
    return entry.mcp_mode == "internal"


def is_mcp_oauth_remote(entry: ConnectorCatalogEntry) -> bool:
    """True when this catalog entry is a dynamic-OAuth MCP connector (remote or internal HTTP)."""
    return (
        entry.auth_kind == "oauth2"
        and entry.mcp_mode in {"remote", "internal"}
        and bool(entry.oauth_issuer)
        and bool(entry.mcp_url)
    )


def mcp_oauth_remote_kinds() -> frozenset[str]:
    return frozenset(e.kind for e in _CATALOG if is_mcp_oauth_remote(e))


def get_mcp_oauth_remote(kind: str) -> ConnectorCatalogEntry | None:
    entry = get_catalog_entry(kind)
    if entry is None or not is_mcp_oauth_remote(entry):
        return None
    return entry


_CATALOG: tuple[ConnectorCatalogEntry, ...] = (
    ConnectorCatalogEntry(
        kind="tencent-docs",
        name="腾讯文档",
        description="读写腾讯文档、智能表格与空间文件",
        auth_kind="personal_token",
        doc_url="https://developer.cloud.tencent.com/mcp/server/11803",
        icon="tencent-docs",
        color="#0052d9",
        phase="available",
        mcp_mode="remote",
        category="office",
        quick_auth_url="https://docs.qq.com/open/auth/mcp.html",
        guide_url="https://developer.cloud.tencent.com/mcp/server/11803",
        manual_url="https://docs.qq.com/open/auth/mcp.html",
        auth_hint="打开 MCP 授权页登录，复制页面上的 Token 并粘贴到下方",
        allowed_tools=(
            "create_smartcanvas_by_mdx",
            "smartcanvas.read",
            "smartcanvas.edit",
            "smartcanvas.find",
            "manage.create_file",
            "scrape_url",
            "manage.export_file",
            "manage.search_file",
            "manage.set_privilege",
            "manage.folder_list",
            "create_excel_by_markdown",
            "batch_update_sheet_range",
            "smartsheet.list_tables",
            "smartsheet.add_fields",
            "smartsheet.list_records",
            "smartsheet.add_records",
            "smartsheet.update_records",
        ),
    ),
    ConnectorCatalogEntry(
        kind="tencent-meeting",
        name="腾讯会议",
        description="会议管理、查询、录制与智能纪要",
        auth_kind="personal_token",
        doc_url="https://meeting.tencent.com/ai-skill.html",
        icon="tencent-meeting",
        color="#006eff",
        phase="available",
        mcp_mode="remote",
        category="office",
        quick_auth_url="https://meeting.tencent.com/ai-skill.html",
        guide_url="https://meeting.tencent.com/ai-skill.html",
        manual_url="https://meeting.tencent.com/ai-skill.html",
        auth_hint="打开授权页登录腾讯会议，复制页面上的 Token 并粘贴到下方",
    ),
    ConnectorCatalogEntry(
        kind="tencent-lexiang",
        name="腾讯乐享",
        description="知识库检索、阅读、创建与文档管理",
        auth_kind="api_key",
        doc_url="https://qclaw.qq.com/docs/211858629271314432",
        icon="tencent-lexiang",
        color="#00c1de",
        phase="available",
        mcp_mode="remote",
        category="office",
        quick_auth_url="https://lexiangla.com/ai/claw",
        guide_url="https://qclaw.qq.com/docs/211858629271314432",
        manual_url="https://lexiangla.com/mcp",
        auth_hint="打开乐享凭证页登录，复制企业标识（company_from）与访问令牌，分别填入下方",
    ),
    ConnectorCatalogEntry(
        kind="qq-mail",
        name="个人邮箱",
        description="通过 IMAP/SMTP 连接 QQ 邮箱、网易邮箱、Gmail 等",
        auth_kind="imap_app_password",
        doc_url="https://mail.qq.com/",
        icon="qq-mail",
        color="#12b7f5",
        phase="available",
        mcp_mode="gateway",
        category="productivity",
        manual_url="https://mail.qq.com/",
        auth_hint="选择邮箱服务商，在邮箱设置中开启 IMAP/SMTP 并生成授权码后填入下方",
    ),
    ConnectorCatalogEntry(
        kind="yuandian",
        name="元典",
        description="法律法规、案例文书、企业信息与法律幻觉检测",
        auth_kind="api_key",
        doc_url="https://open.chineselaw.com/profile",
        icon="yuandian",
        color="#1a56db",
        phase="available",
        mcp_mode="gateway",
        category="professional",
        quick_auth_url="https://open.chineselaw.com/profile",
        guide_url="https://open.chineselaw.com/llms.txt",
        manual_url="https://open.chineselaw.com/profile",
        auth_hint="登录元典开放平台获取 sk_ 开头的 API Key 并粘贴到下方",
    ),
    ConnectorCatalogEntry(
        kind="qcc",
        name="企查查",
        description="一键 OAuth 或粘贴 API Key，接入企业、风险、知识产权、经营及董监高五类数据",
        auth_kind="oauth2",
        doc_url="https://agent.qcc.com/",
        icon="qcc",
        color="#008CFF",
        phase="available",
        mcp_mode="internal",
        category="professional",
        quick_auth_url="https://agent.qcc.com/",
        guide_url="https://agent.qcc.com/guide",
        manual_url="https://agent.qcc.com/",
        auth_hint="有公网 HTTPS 或本机 localhost 时可用一键 OAuth；否则打开授权页获取 API Key 后粘贴。查询范围以账户权限为准。",
        oauth_issuer="https://agent.qcc.com",
        mcp_url="https://agent.qcc.com/mcp/company/stream",
        oauth_resource="https://agent.qcc.com/mcp/company/stream",
        oauth_scopes="mcp:tools",
        remote_transport="streamable_http",
    ),
    ConnectorCatalogEntry(
        kind="tencent-ardot",
        name="腾讯设计 Ardot",
        description="腾讯设计平台官方 MCP：设计稿读写、设计系统与导出",
        auth_kind="oauth2",
        doc_url="https://docs.ardot.tencent.com/ardot-mcp/introduction.html",
        icon="tencent-ardot",
        color="#8b5cf6",
        phase="available",
        mcp_mode="remote",
        category="office",
        guide_url="https://docs.ardot.tencent.com/ardot-mcp.html",
        auth_hint="点击「一键授权」完成 Ardot 登录（成功后自动保存），或按文档手动粘贴 Token",
        oauth_issuer="https://ardot.tencent.com",
        mcp_url="https://ardot.tencent.com/mcp",
        oauth_resource="https://ardot.tencent.com/mcp",
    ),
    ConnectorCatalogEntry(
        kind="notion",
        name="Notion",
        description="官方 MCP：搜索、读写页面与数据库",
        auth_kind="oauth2",
        doc_url="https://developers.notion.com/docs/mcp",
        icon="notion",
        color="#000000",
        phase="available",
        mcp_mode="remote",
        category="knowledge",
        guide_url="https://developers.notion.com/guides/mcp/get-started-with-mcp",
        auth_hint="点击「一键授权」完成 Notion 登录（成功后自动保存），或按官方文档手动获取 Token",
        oauth_issuer="https://mcp.notion.com",
        mcp_url="https://mcp.notion.com/mcp",
        mcp_user_agent="octop-connector/0.1",
    ),
    ConnectorCatalogEntry(
        kind="feishu-cli",
        name="飞书 CLI",
        description="通过官方 lark-cli 操作文档、多维表格、日历与消息（需主机安装 CLI）",
        auth_kind="api_key",
        doc_url="https://github.com/larksuite/cli",
        icon="feishu-cli",
        color="#3370ff",
        phase="available",
        mcp_mode="gateway",
        category="office",
        guide_url="https://open.feishu.cn/document/mcp_open_tools/feishu-cli/set-up-lark-cli-for-ai-agents-in-openclaw_hermes.md",
        manual_url="https://open.feishu.cn/app",
        auth_hint="填写飞书应用 App ID 与 App Secret；文档搜索需再点「登录授权」",
    ),
    ConnectorCatalogEntry(
        kind="wecom-cli",
        name="企业微信 CLI",
        description="通过官方 wecom-cli 操作文档、日程与消息（需主机安装 CLI）",
        auth_kind="api_key",
        doc_url="https://github.com/WecomTeam/wecom-cli",
        icon="wecom-cli",
        color="#2f7bf6",
        phase="available",
        mcp_mode="gateway",
        category="office",
        guide_url="https://open.work.weixin.qq.com/help2/pc/21676",
        manual_url="https://open.work.weixin.qq.com/help2/pc/cat?doc_id=21677",
        auth_hint="填写长连接智能机器人 Bot ID 与 Secret；主机需已安装 @wecom/cli（wecom-cli）",
    ),
    ConnectorCatalogEntry(
        kind="agently-cli",
        name="Agent Mail",
        description="通过官方 Agent Mail CLI 使用独立 Agent 邮箱（需主机安装 CLI）",
        auth_kind="custom_fields",
        doc_url="https://github.com/Tencent/AgentlyMail",
        icon="agently-cli",
        color="#0052d9",
        phase="available",
        mcp_mode="gateway",
        category="office",
        guide_url="https://help.agent.qq.com/detail/0/1092",
        manual_url="https://agent.qq.com/",
        auth_hint="先保存连接器，再完成设备码授权；每个实例独立绑定邮箱",
    ),
    ConnectorCatalogEntry(
        kind="weknora",
        name="WeKnora",
        description="连接 WeKnora 私有知识库，提供只读检索与文档阅读",
        auth_kind="custom_fields",
        doc_url="https://github.com/Tencent/WeKnora",
        icon="weknora",
        color="#0052d9",
        phase="available",
        mcp_mode="gateway",
        category="knowledge",
        guide_url="https://github.com/Tencent/WeKnora/blob/main/docs/api/README.md",
        auth_hint="填写 WeKnora 服务地址；API Key 与 Tenant ID 按部署的鉴权设置填写。",
        credential_fields=(
            ConnectorCredentialField(
                key="base_url",
                label="服务地址",
                field_type="url",
                placeholder="http://127.0.0.1:8080 或 https://weknora.example.com",
                help="未包含 /api/v1 时会自动补齐",
            ),
            ConnectorCredentialField(
                key="api_key",
                label="API Key",
                field_type="password",
                required=False,
                placeholder="sk-...（无鉴权部署可留空）",
                secret=True,
            ),
            ConnectorCredentialField(
                key="tenant_id",
                label="Tenant ID",
                required=False,
                help="平台级 API Key 需要指定工作空间时填写",
            ),
            ConnectorCredentialField(
                key="knowledge_base_ids",
                label="默认知识库 ID",
                field_type="tags",
                required=False,
                placeholder="kb-123, kb-456",
                help="留空时检索当前凭证可见的全部知识库",
            ),
        ),
    ),
    ConnectorCatalogEntry(
        kind="dify",
        name="Dify",
        description="连接 Dify 已发布应用或工作流的 MCP 服务",
        auth_kind="custom_fields",
        doc_url="https://docs.dify.ai/",
        icon="dify",
        color="#1c64f2",
        phase="available",
        mcp_mode="remote",
        category="self_hosted",
        auth_hint="在 Dify 应用的访问点中启用 MCP，然后粘贴完整的 MCP Server URL。",
        credential_fields=(
            ConnectorCredentialField(
                key="mcp_url",
                label="MCP Server URL",
                field_type="url",
                placeholder="https://dify.example.com/mcp/server/<server_code>/mcp",
                help="完整 URL 含访问标识，将按密钥加密保存",
                secret=True,
            ),
        ),
        remote_transport="streamable_http",
    ),
)


def list_catalog() -> list[ConnectorCatalogEntry]:
    return list(_CATALOG)


def get_catalog_entry(kind: str) -> ConnectorCatalogEntry | None:
    for entry in _CATALOG:
        if entry.kind == kind:
            return entry
    return None


def catalog_entry_to_dict(
    entry: ConnectorCatalogEntry, *, oauth_ready: bool = False, locale: str = "en"
) -> dict[str, object]:
    from octop.infra.connectors.oauth import oauth_mode_for_kind  # noqa: PLC0415

    oauth_mode = oauth_mode_for_kind(entry.kind)
    return {
        "kind": entry.kind,
        "name": entry.name,
        "description": tr("connector.agently.description", locale)
        if entry.kind == "agently-cli"
        else entry.description,
        "auth_kind": entry.auth_kind,
        "doc_url": entry.doc_url,
        "icon": entry.icon,
        "color": entry.color,
        "phase": entry.phase,
        "mcp_mode": entry.mcp_mode,
        "category": entry.category,
        "quick_auth_url": entry.quick_auth_url,
        "login_url": entry.login_url,
        "guide_url": entry.guide_url or entry.doc_url,
        "manual_url": entry.manual_url or entry.guide_url or entry.doc_url,
        "auth_hint": tr("connector.agently.auth_hint", locale)
        if entry.kind == "agently-cli"
        else entry.auth_hint,
        "oauth_mode": oauth_mode,
        "oauth_ready": oauth_ready,
        "credential_fields": [
            {
                "key": field.key,
                "label": field.label,
                "field_type": field.field_type,
                "required": field.required,
                "placeholder": field.placeholder,
                "help": field.help,
                "secret": field.secret,
            }
            for field in entry.credential_fields
        ],
        "supports_quick_auth": entry.phase == "available" and entry.auth_kind != "api_credentials",
    }
