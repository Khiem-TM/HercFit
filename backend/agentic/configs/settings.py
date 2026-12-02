"""Cấu hình của service agent; nguồn .env chuẩn hoá bí danh URL gateway JEV mà không đổi thứ tự ưu tiên."""

from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import DotEnvSettingsSource, SettingsConfigDict

from agentic.agents.roster import AGENTS
from agentic.configs.openrouter import AGENTIC_ROOT, BACKEND_ROOT, OpenRouterSettings
from agentic.services.providers.openrouter_policy import AGENT_MODELS, DEFAULT_MODEL

# --------------------------------------------------------------------------------------------------
# Giải quyết bí danh URL gateway mà không đổi thứ tự ưu tiên của các nguồn settings.
# --------------------------------------------------------------------------------------------------

def canonical_jev_url(values, *, case_sensitive=True):
    values = dict(values)
    base, gateway = ("JEV_BASE_URL", "JEV_GATEWAY_URL")
    if not case_sensitive:
        base, gateway = base.lower(), gateway.lower()
    if gateway in values:
        values.setdefault(base, values.pop(gateway))
    return values


class JevDotEnvSettingsSource(DotEnvSettingsSource):
    def _read_env_file(self, file_path):
        # Chuẩn hoá từng file trước khi gộp: .env của agent phải ghi đè .env dùng chung
        # kể cả khi hai bên đặt tên khác nhau cho cùng một thiết lập.
        return canonical_jev_url(
            super()._read_env_file(file_path), case_sensitive=self.case_sensitive
        )


def canonical_source(source):
    def read():
        return canonical_jev_url(source())

    return read


JEV_READ_MODEL = "typesafe/jev-1.14-20261014"
JEV_READ_DEADLINE_SECONDS = 1.25
# Cổng chọn chế độ chạy trước mọi tin nhắn ở chế độ thường: quá hạn thì đi đường thường, không chờ thêm.
JEV_MODE_DEADLINE_SECONDS = 1.25
JevPhase = Literal["routing", "local", "final", "mode"]


class AgentSettings(OpenRouterSettings):
    # Giá trị riêng của agent ghi đè giá trị mặc định dùng chung, khớp với cả hai file Compose.
    # Biến môi trường tường minh của tiến trình vẫn có độ ưu tiên cao nhất.
    model_config = SettingsConfigDict(
        env_file=(str(BACKEND_ROOT / ".env"), str(AGENTIC_ROOT / ".env")),
        extra="ignore",
        env_ignore_empty=True,
    )
    # Bắt buộc ("dev" hoặc "prod"), không có mặc định: thiếu thì khởi động báo lỗi thay vì lặng lẽ chạy như dev.
    MODE: str
    AGENT_PORT: int = 8081
    BACKEND_BASE_URL: str = "http://localhost:8080"
    BACKEND_TIMEOUT_SECONDS: float = 15
    DEFAULT_PROVIDER: Literal["openrouter", "openai", "openai_compatible"] = "openrouter"
    DEFAULT_MODEL: str = DEFAULT_MODEL
    DECISION_MODEL: str | None = None
    RESPONSE_MODEL: str | None = None
    TOOL_MODEL: str | None = None
    RESEARCH_MODEL: str | None = None
    MODEL_API_KEY: SecretStr | None = None
    OPENAI_API_KEY: SecretStr | None = None
    MODEL_BASE_URL: str = "https://api.openai.com/v1"
    MODEL_TIMEOUT_SECONDS: float = 30
    ROUTING_TIMEOUT_SECONDS: float = Field(default=30, gt=0)
    # Tool có thể dựng payload nhiều món trong 29–45 s; timeout ngắn gây thử lại lệnh đã duyệt.
    TOOL_TIMEOUT_SECONDS: float = Field(default=60, gt=0)
    RESPONSE_TIMEOUT_SECONDS: float = Field(default=90, gt=0)
    RESEARCH_TIMEOUT_SECONDS: float = Field(default=60, gt=0)
    MODEL_MAX_RETRIES: int = Field(default=2, ge=0, le=2)
    CLARIFY_MODEL: str | None = None
    # Tên agent lấy từ roster. Khi thiếu cấu hình hoặc model riêng lỗi, dùng model theo vai trò.
    AGENT_MODELS: dict[str, str] = Field(default_factory=lambda: dict(AGENT_MODELS))
    # Trần timeout của model riêng, giới hạn thêm bởi timeout theo vai trò.
    AGENT_MODEL_TIMEOUT_SECONDS: float = Field(default=20, gt=0)
    # Tin nhắn nhiều ý (RouteDecision.tasks) chạy song song ở các agent chuyên trách; False: luôn tuần tự như trước.
    PARALLEL_AGENTS: bool = True
    # Stream token câu trả lời tới client (chỉ model trả lời được stream; các lần gọi tool và
    # định tuyến không stream để kiểm tra schema trước khi thực thi).
    STREAM_RESPONSE_TOKENS: bool = True
    # Yêu cầu nhà cung cấp gửi số liệu sử dụng trong phản hồi stream (stream_options.include_usage).
    MODEL_STREAM_USAGE: bool = True
    SSE_HEARTBEAT_SECONDS: float = Field(default=15, gt=0)
    TAVILY_API_KEY: SecretStr | None = None
    AGENT_DATABASE_URL: SecretStr = SecretStr(
        "postgresql://hercfit:hercfit_secret@localhost:5432/hercfit_db"
    )
    MAX_TOOL_CALLS: int = Field(default=12, ge=1, le=50)
    MAX_GRAPH_STEPS: int = Field(default=60, ge=10)
    # Bao trùm định tuyến, nhiều vòng tool và trả lời khi provider sinh token chậm.
    RUN_TIMEOUT_SECONDS: float = Field(default=180, gt=0)
    # Chế độ Plan: đọc dữ liệu sâu, tra cứu theo từng câu hỏi con và trả lời ở effort cao, nên cần thời gian dài hơn.
    PLAN_RUN_TIMEOUT_SECONDS: float = Field(default=300, gt=0)
    CONFIRMATION_TTL_SECONDS: int = Field(default=1800, gt=0)
    RESEARCH_SOURCE_DOMAINS: list[str] = []
    # Dùng chung với backend (backend/.env): ký các lệnh finalize tra cứu đã kiểm chứng.
    RESEARCH_ATTESTATION_SECRET: SecretStr | None = None
    # Dùng chung với backend (backend/.env): chứng minh service này khi đổi token người dùng
    # lấy token uỷ quyền ngắn hạn (POST /api/v2/auth/delegations).
    AGENT_SERVICE_SECRET: SecretStr | None = None
    # Quên output của tool sức khoẻ, thẻ ngữ cảnh và bộ nhớ phiên khi người dùng thu hồi consent.
    CONSENT_PURGE_ENABLED: bool = True
    # Nguồn ngữ cảnh cá nhân của một lượt (personal_context.sources); khớp personal_context.DEFAULT_SOURCES.
    CONTEXT_SOURCES: list[Literal["card", "context_graph", "backend_reads"]] = [
        "card",
        "context_graph",
        "backend_reads",
    ]
    JEV_MODE: Literal["off", "shadow", "enforce"] = "off"
    # Jev System One qua OpenRouter (POST {JEV_BASE_URL}/systemone), cùng khoá với các LLM.
    JEV_BASE_URL: str = Field(
        default="https://openrouter.ai/api/v1",
        validation_alias=AliasChoices("JEV_BASE_URL", "JEV_GATEWAY_URL"),
    )
    # Để trống thì dùng OPENROUTER_API_KEY (xem jev_key_from_openrouter).
    JEV_API_KEY: SecretStr | None = None
    JEV_MODEL: str | None = None
    JEV_TIMEOUT_SECONDS: float = Field(default=3, gt=0, le=10)
    JEV_ENFORCE_PERCENT: int = Field(default=100, ge=0, le=100)
    JEV_ROUTING_PROFILE: Literal["legacy", "verify_read"] = "legacy"
    JEV_READ_MIN_PROBABILITY: float = Field(default=0.70, ge=0, le=1)
    # Cổng chế độ (phase 'mode'): xác suất "cần chế độ Plan" tối thiểu để bắt đầu thẳng ở chế độ Plan. Hiệu chỉnh 30/11 trên
    # typesafe/jev-1.14-20261014 qua OpenRouter (45 ca tổng hợp): ca thường cao nhất 0,53, ca Plan thấp nhất 0,85 trừ một
    # ngoại lệ; 0,70 cho precision 1,0, recall 0,96 (evaluation/jev_mode_gate.py).
    JEV_PLAN_MIN_PROBABILITY: float = Field(default=0.70, ge=0, le=1)
    JEV_ENABLED_PHASES: list[JevPhase] = ["routing", "local", "final", "mode"]
    # Các cổng mà một lượt chạy 'enforce' được phép thay đổi quyết định; cổng còn lại chỉ ghi nhận như 'shadow'.
    JEV_ENFORCE_PHASES: list[JevPhase] = ["routing", "local", "final", "mode"]
    JEV_POLICY_VERSION: str = Field(default="v1", min_length=1, max_length=64)
    JEV_INPUT_PRICE_PER_MILLION: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    JEV_OUTPUT_PRICE_PER_MILLION: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    RAG_ENABLED: bool = False
    # Mẫu toàn tin nhắn chặt chẽ cho các lệnh đọc phổ biến (tiến độ, mục tiêu hiện tại, số đo
    # gần nhất, hồ sơ, mục tiêu calo): một lần gọi trả lời thay vì bốn.
    FAST_READ_ENABLED: bool = True
    NEO4J_URI: str = "bolt://localhost:7687"
    NEO4J_USER: str = "neo4j"
    NEO4J_PASSWORD: SecretStr | None = None
    NEO4J_DATABASE: str = "neo4j"
    KG_BACKEND_DATABASE_URL: SecretStr | None = None
    KG_BUSINESS_RETENTION_DAYS: int = Field(default=90, ge=1)
    KG_MEMORY_RETENTION_DAYS: int = Field(default=30, ge=1)
    KG_WORKER_POLL_SECONDS: float = Field(default=1, gt=0)
    KG_WORKER_BATCH_SIZE: int = Field(default=100, ge=1, le=1000)
    KG_RECONCILE_SECONDS: float = Field(default=5, gt=0)
    AGENT_DATABASE_POOL_SIZE: int = Field(default=10, ge=2)
    # Thời gian một request thứ hai cho cùng cuộc trò chuyện chờ trước khi trả 409.
    SESSION_LEASE_WAIT_SECONDS: float = Field(default=30, ge=0, le=300)
    # Chốt chặn lạm dụng và chi phí (OWASP LLM10). 0 để tắt một giới hạn.
    AGENT_RATE_LIMIT_PER_MINUTE: int = Field(default=20, ge=0)
    AGENT_DAILY_TURN_LIMIT: int = Field(default=300, ge=0)
    AGENT_DAILY_TOKEN_LIMIT: int = Field(default=2_000_000, ge=0)
    # Danh tính đã kiểm chứng được cache ngắn hạn để tránh mỗi request một lượt gọi backend.
    IDENTITY_CACHE_SECONDS: float = Field(default=60, ge=0, le=600)
    # Chạy bộ đối soát checkpoint và dọn bộ nhớ trong tiến trình này (tắt trên các bản sao phụ).
    AGENT_BACKGROUND_TASKS: bool = True
    KG_RECONCILE_GRACE_SECONDS: float = Field(default=180, gt=0)
    CHECKPOINT_RETENTION_DAYS: int = Field(default=30, ge=1)
    # Bộ nhớ phiên Redis là tầng tuỳ chọn, dựng lại được, nằm trên checkpoint.
    # Nâng dần off -> shadow -> on; mọi lỗi Redis đều quay về dùng checkpoint.
    REDIS_URL: SecretStr | None = None
    REDIS_KEY_PREFIX: str = Field(default="hf:agent", min_length=1, max_length=64)
    REDIS_TIMEOUT_MS: int = Field(default=100, ge=10, le=2000)
    SESSION_MEMORY_MODE: Literal["off", "shadow", "on"] = "off"
    # Cache-aside dùng chung Redis: bằng chứng research đã kiểm chứng (7 ngày) và kết quả Tavily (24 h).
    AGENT_CACHE_ENABLED: bool = False
    SESSION_MEMORY_TTL_SECONDS: int = Field(default=30 * 24 * 3600, gt=0)
    SESSION_MEMORY_MAX_TURNS: int = Field(default=200, ge=10, le=1000)
    # Số tin nhắn nguyên văn mang vào mỗi lượt; 40 khớp với hành vi chỉ dùng checkpoint.
    SESSION_MEMORY_WINDOW_MESSAGES: int = Field(default=40, ge=4, le=200)
    SESSION_MEMORY_SUMMARY_ENABLED: bool = True
    SESSION_MEMORY_SUMMARY_TRIGGER_TURNS: int = Field(default=4, ge=1, le=50)
    SESSION_MEMORY_SUMMARY_MAX_CHARS: int = Field(default=2000, ge=200, le=8000)
    SESSION_MEMORY_ENTITY_LIMIT: int = Field(default=20, ge=0, le=50)
    SUMMARY_MODEL: str | None = None
    CORS_ORIGINS: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ]

    @model_validator(mode="after")
    def jev_key_from_openrouter(self):
        # Jev chạy qua OpenRouter như các LLM: một khoá cho cả hai, trừ khi gateway riêng được cấu hình khoá riêng.
        if self.JEV_API_KEY is None:
            self.JEV_API_KEY = self.OPENROUTER_API_KEY
        return self

    @field_validator("AGENT_MODELS")
    @classmethod
    def known_agents(cls, value):
        # Tên agent gõ sai sẽ âm thầm dùng model mặc định: dừng ngay khi khởi động thay vì vậy.
        unknown = sorted(set(value) - AGENTS)
        if unknown:
            raise ValueError("Unknown agents in AGENT_MODELS: " + ", ".join(unknown))
        return value

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        dotenv = JevDotEnvSettingsSource(
            settings_cls,
            env_file=dotenv_settings.env_file,
            env_file_encoding=dotenv_settings.env_file_encoding,
            case_sensitive=dotenv_settings.case_sensitive,
            env_ignore_empty=dotenv_settings.env_ignore_empty,
        )
        return tuple(
            canonical_source(source)
            for source in (init_settings, env_settings, dotenv, file_secret_settings)
        )

    def check(self):
        if self.JEV_MODE != "off":
            self.check_jev()
        if not self.model_api_key:
            raise ValueError(
                f"API key for {self.DEFAULT_PROVIDER} is required; runtime never falls back to fake models"
            )
        if not self.TAVILY_API_KEY and self.MODE != "dev":
            raise ValueError("TAVILY_API_KEY is required")
        if self.SESSION_MEMORY_MODE != "off" and not self.REDIS_URL:
            raise ValueError("REDIS_URL is required when SESSION_MEMORY_MODE is enabled")
        if self.AGENT_CACHE_ENABLED and not self.REDIS_URL:
            raise ValueError("REDIS_URL is required when AGENT_CACHE_ENABLED is true")

    def check_jev(self, *, require_model=True):
        from urllib.parse import urlsplit

        url = urlsplit(self.JEV_BASE_URL)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "JEV_BASE_URL / JEV_GATEWAY_URL must be an HTTPS API base without credentials, query or fragment"
            )
        if require_model and (not self.JEV_MODEL or not self.JEV_MODEL.strip()):
            raise ValueError(
                "JEV_MODEL is required; discover the gateway model using agentic.scripts.jev_preflight"
            )
        if not self.JEV_API_KEY or not self.JEV_API_KEY.get_secret_value().strip():
            raise ValueError("JEV_API_KEY or OPENROUTER_API_KEY is required when Jev is enabled")

    @property
    def model_api_key(self):
        if self.DEFAULT_PROVIDER == "openrouter":
            return self.OPENROUTER_API_KEY
        return self.MODEL_API_KEY or self.OPENAI_API_KEY

    @property
    def model_base_url(self):
        return self.OPENROUTER_BASE_URL if self.DEFAULT_PROVIDER == "openrouter" else self.MODEL_BASE_URL

    @property
    def session_lease_seconds(self):
        # Bao trùm cả lượt chạy cùng phần ghi nhật ký; lease bị bỏ dở sẽ tự hết hạn. Một tin nhắn có thể chạy hai
        # lượt: lượt thường rồi lượt Plan khi Runtime tự chuyển chế độ.
        return self.RUN_TIMEOUT_SECONDS + self.PLAN_RUN_TIMEOUT_SECONDS + 60


agent_settings = AgentSettings()
