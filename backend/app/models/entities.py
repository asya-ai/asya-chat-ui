from datetime import datetime
from enum import Enum
from typing import Any, List, Optional
from uuid import UUID, uuid4

from sqlalchemy import Column, Index, JSON, String, UniqueConstraint, event, inspect, update
from sqlmodel import Field, Relationship, SQLModel, Session


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    email: str = Field(index=True, sa_column_kwargs={"unique": True})
    username: Optional[str] = Field(default=None, index=True, sa_column_kwargs={"unique": True})
    display_name: Optional[str] = Field(default=None)
    hashed_password: str
    auth_provider: str = Field(default="local", index=True)
    token_version: int = Field(default=0, nullable=False)
    is_active: bool = Field(default=True)
    is_super_admin: bool = Field(default=False)
    memory_enabled: bool = Field(default=False)
    locale: Optional[str] = Field(default=None)
    cost_ceiling_usd: Optional[float] = Field(default=None, nullable=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    memberships: List["OrgMembership"] = Relationship(back_populates="user")
    chats: List["Chat"] = Relationship(back_populates="user")
    usage_events: List["UsageEvent"] = Relationship(back_populates="user")
    api_keys: List["ApiKey"] = Relationship(back_populates="user")
    memories: List["UserMemory"] = Relationship(back_populates="user")


class Org(SQLModel, table=True):
    __tablename__ = "orgs"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    name: str = Field(index=True, sa_column_kwargs={"unique": True})
    slug: Optional[str] = Field(default=None, index=True, sa_column_kwargs={"unique": True})
    is_active: bool = Field(default=True)
    is_frozen: bool = Field(default=False)
    web_tools_enabled: bool = Field(default=False)
    web_search_enabled: bool = Field(default=True)
    web_scrape_enabled: bool = Field(default=True)
    web_grounding_openai: bool = Field(default=False)
    exec_network_enabled: bool = Field(default=False)
    exec_policy: str = Field(default="always")
    file_retention_days: Optional[int] = Field(default=30, nullable=True)
    chat_retention_days: Optional[int] = Field(default=90, nullable=True)
    cost_ceiling_usd: Optional[float] = Field(default=None, nullable=True)
    oidc_enabled: bool = Field(default=False)
    oidc_issuer: Optional[str] = Field(default=None)
    oidc_client_id: Optional[str] = Field(default=None)
    oidc_client_secret: Optional[str] = Field(default=None)
    oidc_scopes: str = Field(default="openid email profile")
    oidc_email_claim: str = Field(default="email")
    oidc_username_claim: Optional[str] = Field(default="preferred_username")
    oidc_groups_claim: Optional[str] = Field(default=None)
    oidc_auto_create_users: bool = Field(default=True)
    login_domains: Optional[List[str]] = Field(default=None, sa_column=Column(JSON))
    oidc_known_groups: Optional[List[str]] = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    memberships: List["OrgMembership"] = Relationship(back_populates="org")
    roles: List["Role"] = Relationship(back_populates="org")
    invites: List["Invite"] = Relationship(back_populates="org")
    teams: List["Team"] = Relationship(back_populates="org")
    chats: List["Chat"] = Relationship(back_populates="org")
    usage_events: List["UsageEvent"] = Relationship(back_populates="org")
    api_keys: List["ApiKey"] = Relationship(back_populates="org")


class ApiKey(SQLModel, table=True):
    __tablename__ = "api_keys"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    name: str
    prefix: str = Field(index=True, sa_column_kwargs={"unique": True})
    key_hash: str = Field(index=True, sa_column_kwargs={"unique": True})
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    last_used_at: Optional[datetime] = Field(default=None, nullable=True)
    revoked_at: Optional[datetime] = Field(default=None, nullable=True)

    user: "User" = Relationship(back_populates="api_keys")
    org: "Org" = Relationship(back_populates="api_keys")


class Role(SQLModel, table=True):
    __tablename__ = "roles"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    name: str
    is_default: bool = Field(default=False)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    org: Org = Relationship(back_populates="roles")
    memberships: List["OrgMembership"] = Relationship(back_populates="role")
    permissions: List["RolePermission"] = Relationship(back_populates="role")


class RolePermission(SQLModel, table=True):
    __tablename__ = "role_permissions"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    role_id: UUID = Field(foreign_key="roles.id", index=True)
    permission: str = Field(index=True)

    role: Role = Relationship(back_populates="permissions")


class OrgMembership(SQLModel, table=True):
    __tablename__ = "org_memberships"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    role_id: UUID = Field(foreign_key="roles.id", index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    org: Org = Relationship(back_populates="memberships")
    user: User = Relationship(back_populates="memberships")
    role: Role = Relationship(back_populates="memberships")


class Invite(SQLModel, table=True):
    __tablename__ = "invites"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    email: str = Field(index=True)
    token: str = Field(index=True, sa_column_kwargs={"unique": True})
    role: str = Field(default="member")
    expires_at: datetime
    accepted_at: Optional[datetime] = Field(default=None, nullable=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    created_by_user_id: Optional[UUID] = Field(
        default=None, foreign_key="users.id", nullable=True
    )

    org: Org = Relationship(back_populates="invites")


class PasswordReset(SQLModel, table=True):
    __tablename__ = "password_resets"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    token: str = Field(index=True, sa_column_kwargs={"unique": True})
    expires_at: datetime
    used_at: Optional[datetime] = Field(default=None, nullable=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    user: User = Relationship()


class OidcSession(SQLModel, table=True):
    __tablename__ = "oidc_sessions"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    access_token: Optional[str] = Field(default=None)
    refresh_token: Optional[str] = Field(default=None)
    access_expires_at: datetime
    refresh_expires_at: Optional[datetime] = Field(default=None, nullable=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    user: User = Relationship()
    org: Org = Relationship()


class ChatModel(SQLModel, table=True):
    __tablename__ = "chat_models"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    provider: str = Field(index=True)
    model_name: str
    display_name: str
    is_active: bool = Field(default=True)
    display_order: int = Field(default=0, index=True)
    context_length: Optional[int] = Field(default=None)
    supports_image_input: Optional[bool] = Field(default=None)
    supports_image_output: Optional[bool] = Field(default=None)
    # True once an admin set image capabilities by hand; auto-detection then leaves them alone.
    capabilities_overridden: bool = Field(default=False)
    # OpenAI: True => use /v1/responses instead of /v1/chat/completions.
    # Learned automatically when chat.completions rejects the model.
    uses_responses_api: Optional[bool] = Field(default=None)
    reasoning_effort: Optional[str] = Field(default=None)
    # OpenRouter provider routing tag, e.g. "google-vertex/eu".
    openrouter_endpoint: Optional[str] = Field(default=None)
    # Admin override for €–€€€€ UI tier; None = derive from live pricing.
    cost_tier_override: Optional[int] = Field(default=None)

    chats: List["Chat"] = Relationship(back_populates="model")
    usage_events: List["UsageEvent"] = Relationship(back_populates="model")
    org_links: List["OrgModel"] = Relationship(back_populates="model")


class OrgModel(SQLModel, table=True):
    __tablename__ = "org_models"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    model_id: UUID = Field(foreign_key="chat_models.id", index=True)
    is_enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    org: Org = Relationship()
    model: ChatModel = Relationship(back_populates="org_links")


class Team(SQLModel, table=True):
    __tablename__ = "teams"
    __table_args__ = (
        UniqueConstraint("org_id", "oidc_group", name="uq_teams_org_oidc_group"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    name: str
    is_default: bool = Field(default=False, index=True)
    oidc_group: Optional[str] = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    org: Org = Relationship(back_populates="teams")
    memberships: List["TeamMembership"] = Relationship(back_populates="team")
    model_links: List["TeamModel"] = Relationship(back_populates="team")


class TeamMembership(SQLModel, table=True):
    __tablename__ = "team_memberships"
    __table_args__ = (
        UniqueConstraint("team_id", "user_id", name="uq_team_memberships_team_user"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    team_id: UUID = Field(foreign_key="teams.id", index=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    source: str = Field(default="manual", index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    team: Team = Relationship(back_populates="memberships")
    user: User = Relationship()


class TeamModel(SQLModel, table=True):
    __tablename__ = "team_models"
    __table_args__ = (
        UniqueConstraint("team_id", "model_id", name="uq_team_models_team_model"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    team_id: UUID = Field(foreign_key="teams.id", index=True)
    model_id: UUID = Field(foreign_key="chat_models.id", index=True)
    is_enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    team: Team = Relationship(back_populates="model_links")
    model: ChatModel = Relationship()


class OrgProviderConfig(SQLModel, table=True):
    __tablename__ = "org_provider_configs"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    provider: str = Field(index=True)
    is_enabled: bool = Field(default=True)
    api_key_override: Optional[str] = Field(default=None)
    base_url_override: Optional[str] = Field(default=None)
    endpoint_override: Optional[str] = Field(default=None)
    config_json: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    org: Org = Relationship()


class InstanceProviderConfig(SQLModel, table=True):
    __tablename__ = "instance_provider_configs"
    __table_args__ = (UniqueConstraint("provider", name="uq_instance_provider_configs_provider"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    provider: str = Field(index=True)
    display_name: Optional[str] = Field(default=None)
    provider_type: str = Field(default="builtin", index=True)
    is_enabled: bool = Field(default=True)
    api_key: Optional[str] = Field(default=None)
    base_url: Optional[str] = Field(default=None)
    endpoint: Optional[str] = Field(default=None)
    config_json: Optional[str] = Field(default=None)
    migrated_from_env: bool = Field(default=False)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class InstanceProviderEnvSuppression(SQLModel, table=True):
    __tablename__ = "instance_provider_env_suppressions"

    provider: str = Field(primary_key=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class McpSettings(SQLModel, table=True):
    __tablename__ = "mcp_settings"

    id: int = Field(default=1, primary_key=True)
    allow_org_servers: bool = Field(default=False)
    allow_user_servers: bool = Field(default=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class WhitelabelSettings(SQLModel, table=True):
    __tablename__ = "whitelabel_settings"

    id: int = Field(default=1, primary_key=True)
    app_title: Optional[str] = Field(default=None)
    logo_path: Optional[str] = Field(default=None)
    logo_content_type: Optional[str] = Field(default=None)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class InstanceTtsSettings(SQLModel, table=True):
    __tablename__ = "instance_tts_settings"

    id: int = Field(default=1, primary_key=True)
    provider: str = Field(default="asya", index=True)
    is_enabled: bool = Field(default=False)
    api_key: Optional[str] = Field(default=None)
    base_url: Optional[str] = Field(default=None)
    voice_id: Optional[str] = Field(default=None)
    voice_label: Optional[str] = Field(default=None)
    config_json: Optional[str] = Field(default=None)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class McpServer(SQLModel, table=True):
    __tablename__ = "mcp_servers"
    __table_args__ = (UniqueConstraint("slug", name="uq_mcp_servers_slug"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    slug: str = Field(index=True)
    name: str
    description: Optional[str] = Field(default=None)
    scope: str = Field(index=True)
    org_id: Optional[UUID] = Field(default=None, foreign_key="orgs.id", index=True)
    user_id: Optional[UUID] = Field(default=None, foreign_key="users.id", index=True)
    transport: str = Field(default="http")
    url: Optional[str] = Field(default=None)
    command: Optional[str] = Field(default=None)
    args: Optional[List[str]] = Field(default=None, sa_column=Column(JSON))
    stdio_env: Optional[dict[str, str]] = Field(default=None, sa_column=Column(JSON))
    include_tools: bool = Field(default=True)
    include_resources: bool = Field(default=True)
    include_prompts: bool = Field(default=True)
    tool_allowlist: Optional[List[str]] = Field(default=None, sa_column=Column(JSON))
    tool_blocklist: Optional[List[str]] = Field(default=None, sa_column=Column(JSON))
    auth_type: str = Field(default="none")
    auth_config: Optional[str] = Field(default=None)
    origin: str = Field(default="custom", index=True)
    catalog_id: Optional[str] = Field(default=None, index=True)
    is_enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class IntegrationAdminConfig(SQLModel, table=True):
    """Instance or org admin settings for a catalog app or OAuth provider."""

    __tablename__ = "integration_admin_configs"
    __table_args__ = (
        UniqueConstraint(
            "target_kind",
            "target_id",
            "scope",
            "org_id",
            name="uq_integration_admin_configs_target_scope_org",
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    target_kind: str = Field(index=True)  # catalog | oauth_provider
    target_id: str = Field(index=True)
    scope: str = Field(index=True)  # instance | org
    org_id: Optional[UUID] = Field(default=None, foreign_key="orgs.id", index=True)
    is_enabled: bool = Field(default=True)
    config: Optional[str] = Field(default=None)  # encrypted JSON
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class IntegrationCatalogEnablement(SQLModel, table=True):
    __tablename__ = "integration_catalog_enablements"
    __table_args__ = (
        UniqueConstraint(
            "catalog_id",
            "scope",
            "org_id",
            name="uq_integration_catalog_enablements_scope_org",
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    catalog_id: str = Field(index=True)
    scope: str = Field(index=True)  # instance | org
    org_id: Optional[UUID] = Field(default=None, foreign_key="orgs.id", index=True)
    is_enabled: bool = Field(default=True)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class IntegrationUserInstall(SQLModel, table=True):
    __tablename__ = "integration_user_installs"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "org_id",
            "catalog_id",
            name="uq_integration_user_installs_user_org_catalog",
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    catalog_id: str = Field(index=True)
    credentials: str  # encrypted JSON
    credential_fingerprint: Optional[str] = Field(default=None, index=True)
    status: str = Field(default="connected", index=True)
    expires_at: Optional[datetime] = Field(default=None, nullable=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class IntegrationWritePreference(SQLModel, table=True):
    """Per-user always-allow for external Google/Microsoft writes."""

    __tablename__ = "integration_write_preferences"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "org_id",
            "provider_id",
            name="uq_integration_write_preferences_user_org_provider",
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    provider_id: str = Field(index=True)  # google | microsoft
    always_allow: bool = Field(default=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class McpOrgSettings(SQLModel, table=True):
    __tablename__ = "mcp_org_settings"

    org_id: UUID = Field(foreign_key="orgs.id", primary_key=True)
    allow_user_servers: bool = Field(default=True)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class McpOrgBinding(SQLModel, table=True):
    __tablename__ = "mcp_org_bindings"
    __table_args__ = (
        UniqueConstraint("org_id", "instance_server_id", name="uq_mcp_org_bindings_org_server"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    instance_server_id: UUID = Field(foreign_key="mcp_servers.id", index=True)
    mode: str = Field(default="inherit")
    auth_type: Optional[str] = Field(default=None)
    auth_config: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class McpUserConnection(SQLModel, table=True):
    __tablename__ = "mcp_user_connections"
    __table_args__ = (
        UniqueConstraint("user_id", "server_id", name="uq_mcp_user_connections_user_server"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    server_id: UUID = Field(foreign_key="mcp_servers.id", index=True)
    auth_config: str
    status: str = Field(default="connected", index=True)
    expires_at: Optional[datetime] = Field(default=None, nullable=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class Chat(SQLModel, table=True):
    __tablename__ = "chats"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    model_id: Optional[UUID] = Field(default=None, foreign_key="chat_models.id")
    agent_id: Optional[UUID] = Field(default=None, foreign_key="agents.id", index=True)
    parent_chat_id: Optional[UUID] = Field(
        default=None, foreign_key="chats.id", index=True
    )
    title: Optional[str] = Field(default=None)
    share_token: Optional[str] = Field(default=None, index=True, unique=True)
    is_deleted: bool = Field(default=False, index=True)
    is_incognito: bool = Field(default=False, index=True)
    is_subagent: bool = Field(default=False, index=True)
    is_pinned: bool = Field(default=False, index=True)
    is_hidden_from_others: bool = Field(default=False, index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    last_activity_at: datetime = Field(
        default_factory=datetime.utcnow, nullable=False, index=True
    )

    org: Org = Relationship(back_populates="chats")
    user: User = Relationship(back_populates="chats")
    model: Optional[ChatModel] = Relationship(back_populates="chats")
    messages: List["ChatMessage"] = Relationship(back_populates="chat")


class ChatMessage(SQLModel, table=True):
    __tablename__ = "chat_messages"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    chat_id: UUID = Field(foreign_key="chats.id", index=True)
    user_id: Optional[UUID] = Field(default=None, foreign_key="users.id", index=True)
    model_id: Optional[UUID] = Field(default=None, foreign_key="chat_models.id")
    parent_id: Optional[UUID] = Field(
        default=None, foreign_key="chat_messages.id", index=True
    )
    branch_id: Optional[UUID] = Field(default=None, index=True)
    is_current: bool = Field(default=True, index=True)
    role: str = Field(index=True)
    content: str
    sources: Optional[List[dict]] = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    page_context: Optional[Any] = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    status: str = Field(default="done", index=True)
    started_at: Optional[datetime] = Field(default=None, nullable=True)
    completed_at: Optional[datetime] = Field(default=None, nullable=True)
    error_message: Optional[str] = Field(default=None, nullable=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    chat: Chat = Relationship(back_populates="messages")
    user: Optional[User] = Relationship()


class ChatMessageAttachment(SQLModel, table=True):
    __tablename__ = "chat_message_attachments"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    message_id: UUID = Field(foreign_key="chat_messages.id", index=True)
    file_name: str
    content_type: str
    file_path: Optional[str] = Field(default=None)
    data_base64: Optional[str] = Field(default=None)
    # Base64 Gemini thought signature for model-generated images (replayed in history).
    thought_signature: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class ChatUpload(SQLModel, table=True):
    __tablename__ = "chat_uploads"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    chat_id: UUID = Field(foreign_key="chats.id", index=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    file_name: str
    content_type: str
    file_path: Optional[str] = Field(default=None)
    data_base64: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class CoworkFormat(str, Enum):
    markdown = "markdown"
    code = "code"
    text = "text"
    json = "json"
    csv = "csv"
    presentation = "presentation"


class ChatCoworkDocument(SQLModel, table=True):
    __tablename__ = "chat_cowork_documents"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    chat_id: UUID = Field(foreign_key="chats.id", index=True)
    title: str = Field(default="Untitled")
    file_name: str = Field(default="document.txt")
    format: CoworkFormat = Field(
        default=CoworkFormat.text,
        sa_column=Column(String(32), nullable=False),
    )
    language: Optional[str] = Field(default=None)
    content: str = Field(default="")
    version: int = Field(default=1, nullable=False)
    is_active: bool = Field(default=True, index=True)
    last_assistant_version: int = Field(default=1, nullable=False)
    content_at_assistant_version: str = Field(default="")
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class ChatViewEvent(SQLModel, table=True):
    __tablename__ = "chat_view_events"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    chat_id: UUID = Field(foreign_key="chats.id", index=True)
    viewer_user_id: Optional[UUID] = Field(default=None, foreign_key="users.id", index=True)
    viewer_label: str
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class GenerationStatus(str, Enum):
    queued = "queued"
    running = "running"
    streaming = "streaming"
    awaiting_approval = "awaiting_approval"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class ChatGenerationTask(SQLModel, table=True):
    __tablename__ = "chat_generation_tasks"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    chat_id: UUID = Field(foreign_key="chats.id", index=True)
    user_message_id: UUID = Field(foreign_key="chat_messages.id", index=True)
    assistant_message_id: UUID = Field(foreign_key="chat_messages.id", index=True)
    status: GenerationStatus = Field(index=True)
    error: Optional[str] = Field(default=None)
    metadata_json: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    started_at: Optional[datetime] = Field(default=None, nullable=True)
    completed_at: Optional[datetime] = Field(default=None, nullable=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class ChatGenerationEvent(SQLModel, table=True):
    __tablename__ = "chat_generation_events"
    __table_args__ = (
        Index("ix_chat_generation_events_task_id_sequence", "task_id", "sequence"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    task_id: UUID = Field(foreign_key="chat_generation_tasks.id", index=True)
    event_type: str = Field(index=True)
    payload_json: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    sequence: int = Field(default=0, index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class UsageEvent(SQLModel, table=True):
    __tablename__ = "usage_events"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: Optional[UUID] = Field(default=None, foreign_key="orgs.id", index=True)
    user_id: Optional[UUID] = Field(default=None, foreign_key="users.id", index=True)
    org_name_snapshot: str
    user_name_snapshot: str
    chat_id: Optional[UUID] = Field(default=None, foreign_key="chats.id", index=True)
    message_id: Optional[UUID] = Field(
        default=None, foreign_key="chat_messages.id", index=True
    )
    model_id: Optional[UUID] = Field(
        default=None, foreign_key="chat_models.id", index=True
    )
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cached_tokens: int = Field(default=0)
    thinking_tokens: int = Field(default=0)
    image_width: Optional[int] = Field(default=None)
    image_height: Optional[int] = Field(default=None)
    image_count: Optional[int] = Field(default=None)
    image_format: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    org: Optional[Org] = Relationship(back_populates="usage_events")
    user: Optional[User] = Relationship(back_populates="usage_events")
    model: Optional[ChatModel] = Relationship(back_populates="usage_events")


class FeatureEvent(SQLModel, table=True):
    """Forward-looking tool/feature usage for analytics (not cost)."""

    __tablename__ = "feature_events"
    __table_args__ = (
        Index("ix_feature_events_org_created", "org_id", "created_at"),
        Index("ix_feature_events_feature_created", "feature", "created_at"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    chat_id: Optional[UUID] = Field(default=None, foreign_key="chats.id", index=True)
    feature: str = Field(index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class UserMemory(SQLModel, table=True):
    __tablename__ = "user_memories"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    content: str
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    user: User = Relationship(back_populates="memories")


class AgentVisibility(str, Enum):
    private = "private"
    shared = "shared"


class AgentAccessRole(str, Enum):
    owner = "owner"
    editor = "editor"
    viewer = "viewer"


class AgentSourceKind(str, Enum):
    text = "text"
    file = "file"
    url = "url"
    chat = "chat"
    cloud = "cloud"


class AgentSourceStatus(str, Enum):
    queued = "queued"
    indexing = "indexing"
    ready = "ready"
    failed = "failed"


class Agent(SQLModel, table=True):
    __tablename__ = "agents"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    owner_user_id: UUID = Field(foreign_key="users.id", index=True)
    name: str = Field(index=True)
    description: Optional[str] = Field(default=None)
    preferred_model_id: Optional[UUID] = Field(default=None, foreign_key="chat_models.id")
    master_prompt: str
    visibility: AgentVisibility = Field(
        default=AgentVisibility.private,
        sa_column=Column(String(32), nullable=False),
    )
    org_access_role: Optional[AgentAccessRole] = Field(
        default=None,
        sa_column=Column(String(32), nullable=True),
    )
    config_json: Optional[dict[str, Any]] = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class AgentAccess(SQLModel, table=True):
    __tablename__ = "agent_access"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    agent_id: UUID = Field(foreign_key="agents.id", index=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    role: AgentAccessRole = Field(sa_column=Column(String(32), nullable=False))
    granted_by_user_id: Optional[UUID] = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class AgentUserOrder(SQLModel, table=True):
    __tablename__ = "agent_user_orders"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "org_id", "agent_id", name="uq_agent_user_orders_user_org_agent"
        ),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    agent_id: UUID = Field(foreign_key="agents.id", index=True)
    display_order: int = Field(default=0, index=True)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class AgentTeamAccess(SQLModel, table=True):
    __tablename__ = "agent_team_access"
    __table_args__ = (
        UniqueConstraint("agent_id", "team_id", name="uq_agent_team_access_agent_team"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    agent_id: UUID = Field(foreign_key="agents.id", index=True)
    team_id: UUID = Field(foreign_key="teams.id", index=True)
    role: AgentAccessRole = Field(sa_column=Column(String(32), nullable=False))
    granted_by_user_id: Optional[UUID] = Field(default=None, foreign_key="users.id")
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class AgentSource(SQLModel, table=True):
    __tablename__ = "agent_sources"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    agent_id: UUID = Field(foreign_key="agents.id", index=True)
    parent_source_id: Optional[UUID] = Field(
        default=None, foreign_key="agent_sources.id", index=True
    )
    kind: AgentSourceKind = Field(sa_column=Column(String(32), nullable=False))
    title: str
    url: Optional[str] = Field(default=None)
    file_name: Optional[str] = Field(default=None)
    content_type: Optional[str] = Field(default=None)
    content_text: str
    file_path: Optional[str] = Field(default=None)
    status: AgentSourceStatus = Field(
        default=AgentSourceStatus.queued,
        sa_column=Column(String(32), nullable=False),
    )
    error_message: Optional[str] = Field(default=None)
    metadata_json: Optional[dict[str, Any]] = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class AgentChunk(SQLModel, table=True):
    __tablename__ = "agent_chunks"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    agent_id: UUID = Field(foreign_key="agents.id", index=True)
    source_id: UUID = Field(foreign_key="agent_sources.id", index=True)
    chunk_index: int = Field(index=True)
    content: str
    token_count_estimate: Optional[int] = Field(default=None)
    metadata_json: Optional[dict[str, Any]] = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class AgentEmbedding(SQLModel, table=True):
    __tablename__ = "agent_embeddings"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    chunk_id: UUID = Field(foreign_key="agent_chunks.id", index=True)
    model_name: Optional[str] = Field(default=None)
    embedding: Optional[list[float]] = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)


class PromptVisibility(str, Enum):
    private = "private"
    team = "team"
    users = "users"
    project = "project"
    org = "org"


class Prompt(SQLModel, table=True):
    __tablename__ = "prompts"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    org_id: UUID = Field(foreign_key="orgs.id", index=True)
    owner_user_id: UUID = Field(foreign_key="users.id", index=True)
    agent_id: Optional[UUID] = Field(default=None, foreign_key="agents.id", index=True)
    name: str = Field(index=True)
    description: Optional[str] = Field(default=None)
    body: str
    visibility: PromptVisibility = Field(
        default=PromptVisibility.private,
        sa_column=Column(String(32), nullable=False),
    )
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)
    updated_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    team_shares: List["PromptTeamShare"] = Relationship(back_populates="prompt")
    user_shares: List["PromptUserShare"] = Relationship(back_populates="prompt")


class PromptTeamShare(SQLModel, table=True):
    __tablename__ = "prompt_team_shares"
    __table_args__ = (
        UniqueConstraint("prompt_id", "team_id", name="uq_prompt_team_shares_prompt_team"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    prompt_id: UUID = Field(foreign_key="prompts.id", index=True)
    team_id: UUID = Field(foreign_key="teams.id", index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    prompt: Prompt = Relationship(back_populates="team_shares")
    team: Team = Relationship()


class PromptUserShare(SQLModel, table=True):
    __tablename__ = "prompt_user_shares"
    __table_args__ = (
        UniqueConstraint("prompt_id", "user_id", name="uq_prompt_user_shares_prompt_user"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    prompt_id: UUID = Field(foreign_key="prompts.id", index=True)
    user_id: UUID = Field(foreign_key="users.id", index=True)
    created_at: datetime = Field(default_factory=datetime.utcnow, nullable=False)

    prompt: Prompt = Relationship(back_populates="user_shares")
    user: User = Relationship()


@event.listens_for(Session, "before_flush")
def refresh_chat_activity(session: Session, _flush_context: Any, _instances: Any) -> None:
    chat_ids: set[UUID] = set()
    for instance in session.new | session.dirty:
        if isinstance(instance, (ChatMessage, ChatUpload)):
            if instance.chat_id:
                chat_ids.add(instance.chat_id)
        elif isinstance(instance, Chat):
            state = inspect(instance)
            if (
                instance.id
                and not state.pending
                and state.attrs.title.history.has_changes()
            ):
                chat_ids.add(instance.id)
        elif isinstance(instance, UsageEvent) and (
            not instance.org_name_snapshot or not instance.user_name_snapshot
        ):
            if not instance.org_id or not instance.user_id:
                raise ValueError("Usage events require an existing user and organization")
            org = session.get(Org, instance.org_id)
            user = session.get(User, instance.user_id)
            if not org or not user:
                raise ValueError("Usage events require an existing user and organization")
            instance.org_name_snapshot = org.name
            instance.user_name_snapshot = (
                user.display_name or user.username or user.email
            )
    if chat_ids:
        session.execute(
            update(Chat)
            .where(Chat.id.in_(chat_ids))
            .values(last_activity_at=datetime.utcnow())
        )


