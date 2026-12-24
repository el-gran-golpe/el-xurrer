from pathlib import Path

from pydantic import Field, SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

from ai_content_pipeline.domain.types import (
    FanvueOAuthCredentials,
    FacebookMediaStagingCredentials,
    MetaCredentials,
)


class Settings(BaseSettings):
    # ComfyUI server (defaults to local; set COMFY_HOST to a ZeroTier IP for a remote machine)
    comfy_host: str = Field(default="127.0.0.1", validation_alias="COMFY_HOST")
    comfy_port: int = Field(default=8188, validation_alias="COMFY_PORT")

    # BaseLLM Keys
    openai_api_key: str = Field(validation_alias="OPENAI_API_KEY")
    deepseek_api_key: str = Field(validation_alias="DEEPSEEK_API_KEY")

    # Note: OpenRouter keys are loaded dynamically due to their naming convention
    # OPENROUTER_API_KEY_HARU, OPENROUTER_API_KEY_CHARLY, etc. — one per profile/
    # account, summed to increase free-tier quota.

    # Google Drive OAuth
    # Set DRIVE_SYNC_ENABLED=false to work entirely off the local resources/
    # tree: both the startup pull and the end-of-run push become no-ops. Use it
    # while testing a resources layout that is not on Drive yet, so a test run
    # cannot overwrite the source of truth (or be overwritten by it).
    drive_sync_enabled: bool = Field(
        default=True,
        validation_alias="DRIVE_SYNC_ENABLED",
    )
    # GoogleDriveSync.pull()/push() refuse to sync any resources directory
    # other than the repo's default resources/ unless this is set, so an
    # AI_CONTENT_RESOURCES_DIR pointed at a migration sandbox can never push
    # to or pull from Drive by accident. Checked after drive_sync_enabled.
    drive_sync_allow_custom_root: bool = Field(
        default=False,
        validation_alias="DRIVE_SYNC_ALLOW_CUSTOM_ROOT",
    )
    client_id: str = Field(validation_alias="client_id")
    client_secret: str = Field(validation_alias="client_secret")
    folder_id: str = Field(validation_alias="folder_id")

    # Profile-specific Meta and Fanvue OAuth credentials are loaded dynamically.

    # Model router cache directory. Defaults to .cache/model_router relative to CWD.
    # Set MODEL_CACHE_DIR to an absolute path when invoking from non-repo-root CWDs.
    model_cache_dir: Path = Field(
        default=Path(".cache/model_router"),
        validation_alias="MODEL_CACHE_DIR",
    )
    # SQLite file backing the jobs DAG state (ai_content_pipeline.jobs.store).
    # Kept out of resources/ so Google Drive sync never sees it. Point
    # JOBS_DB_PATH at shared storage to resume a run from another machine.
    jobs_db_path: Path = Field(
        default=Path(".cache/jobs/state.db"),
        validation_alias="JOBS_DB_PATH",
    )
    # Where `jobs run` writes its end-of-run summary as a Markdown file
    # ({YYYY-MM-DD_HHMMSS}_jobs_run.md), relative to CWD like jobs_db_path.
    # logs/ is already gitignored.
    jobs_report_dir: Path = Field(
        default=Path("logs/runs"),
        validation_alias="JOBS_REPORT_DIR",
    )
    # `jobs serve`: minutes between two ticks, and how many weeks each tick
    # plans from the next Monday (the week in progress was planned when it
    # was the next one, so 1 keeps this week and the next one covered).
    serve_tick_minutes: int = Field(
        default=15,
        ge=1,
        validation_alias="SERVE_TICK_MINUTES",
    )
    serve_weeks_ahead: int = Field(
        default=1,
        ge=1,
        validation_alias="SERVE_WEEKS_AHEAD",
    )
    # `jobs serve`: minutes to wait before retrying a failed `story` (arc and
    # chapter) or `plan` job, the two that call an LLM, so a broken step does
    # not spend LLM quota on every tick.
    failed_llm_job_retry_minutes: int = Field(
        default=60,
        ge=0,
        validation_alias="FAILED_LLM_JOB_RETRY_MINUTES",
    )
    # `jobs serve`: minutes a tick may go without any job starting or ending
    # before the process exits so the container restarts it, so a call that
    # never returns cannot block the service. Longer than any single job.
    serve_stall_minutes: int = Field(
        default=60,
        ge=1,
        validation_alias="SERVE_STALL_MINUTES",
    )
    # Telegram bot of `jobs serve` (notices and commands). Both unset: no
    # bot, and the notices stay unsent in the jobs DB. The token comes from
    # @BotFather; the chat id is the user's own chat with the bot, the only
    # one it ever answers.
    telegram_bot_token: SecretStr | None = Field(
        default=None, validation_alias="TELEGRAM_BOT_TOKEN"
    )
    telegram_chat_id: int | None = Field(
        default=None, validation_alias="TELEGRAM_CHAT_ID"
    )
    # Seconds each long poll waits for the user's next message or button.
    telegram_poll_seconds: int = Field(
        default=30, ge=1, le=50, validation_alias="TELEGRAM_POLL_SECONDS"
    )
    # Every week of chapter days and every week plan is checked by a second
    # LLM call against the context it was written from (`llm/review.py`): a
    # rejection is regenerated with the reviewer's feedback, and what the
    # reviewer doubts, or rejects on every attempt, is kept for a human.
    text_review_enabled: bool = Field(
        default=True, validation_alias="TEXT_REVIEW_ENABLED"
    )
    # A vision model reviews every generated Meta image (safe for work,
    # matches its description, no visible defects) in `jobs run`/`jobs
    # serve`. A failed image is generated again, up to the attempts below;
    # one it doubts, or fails on every attempt, holds its day's post until a
    # human approves it. Fanvue images are not reviewed.
    image_review_enabled: bool = Field(
        default=True, validation_alias="IMAGE_REVIEW_ENABLED"
    )
    image_review_attempts: int = Field(
        default=3, ge=1, validation_alias="IMAGE_REVIEW_ATTEMPTS"
    )
    # Every generated image (Meta and Fanvue), week of chapter days and plan
    # nobody has to approve (the AI reviewer passed it, or does not look at
    # it) is sent to Telegram and goes ahead on its own unless someone vetoes
    # it before its week's deadline: Monday 00:00 local time minus the hours
    # below. The margin leaves time to generate it again before the week
    # starts.
    # Nothing is asked without a Telegram chat (`TELEGRAM_*` above).
    veto_enabled: bool = Field(default=True, validation_alias="VETO_ENABLED")
    veto_deadline_margin_hours: int = Field(
        default=24, ge=0, validation_alias="VETO_DEADLINE_MARGIN_HOURS"
    )
    # An arc the story step generates waits for a human approval (Telegram
    # or `jobs approve`) before its chapters and plans are written.
    story_approval_required: bool = Field(
        default=True, validation_alias="STORY_APPROVAL_REQUIRED"
    )
    # With the gate on, the next arc is generated (and its approval asked)
    # once the week being planned is this many weeks from the current arc's
    # end, so there is time to answer before its first week is due. 0 waits
    # until that first week is planned.
    story_approval_lead_weeks: int = Field(
        default=2, ge=0, validation_alias="STORY_APPROVAL_LEAD_WEEKS"
    )
    # `jobs serve` borrows the GPU machine in sessions (`jobs/gpu.py`): it
    # wakes the machine or asks before using it, and its agent script stops
    # ComfyUI (and powers it off if the pipeline woke it) once the images
    # are done. Off: images are generated whenever ComfyUI answers.
    gpu_session_enabled: bool = Field(
        default=False, validation_alias="GPU_SESSION_ENABLED"
    )
    # When a session may start without a deadline forcing it, in local time:
    # `[days] HH:MM-HH:MM ...`, parts separated by `;` (see `GpuWindow`).
    # The default leaves out 02:00-07:00, when the machine cannot boot
    # unattended because the server its disk unlock depends on is off.
    gpu_window: str = Field(
        default="00:00-02:00 07:00-24:00", validation_alias="GPU_WINDOW"
    )
    # A session's deadline: Monday 00:00 of the earliest week missing images,
    # minus this many hours.
    gpu_deadline_margin_hours: int = Field(
        default=12, ge=0, validation_alias="GPU_DEADLINE_MARGIN_HOURS"
    )
    # How long the Postpone button delays a session before asking again.
    gpu_postpone_minutes: int = Field(
        default=120, ge=1, validation_alias="GPU_POSTPONE_MINUTES"
    )
    # MAC address of the GPU machine, to wake it with Wake-on-LAN; unset,
    # a machine that is off is only notified. The packet goes to
    # GPU_WOL_ADDRESS, which must reach the machine's LAN.
    gpu_wol_mac: str | None = Field(default=None, validation_alias="GPU_WOL_MAC")
    gpu_wol_address: str = Field(
        default="255.255.255.255", validation_alias="GPU_WOL_ADDRESS"
    )
    # The machine counts as on while its agent script checked in this recently.
    gpu_host_seen_minutes: int = Field(
        default=5, ge=1, validation_alias="GPU_HOST_SEEN_MINUTES"
    )
    # A woken machine whose ComfyUI is still down after this is notified, and
    # woken again (inside the window) while its agent has not checked in.
    gpu_wake_timeout_minutes: int = Field(
        default=20, ge=1, validation_alias="GPU_WAKE_TIMEOUT_MINUTES"
    )
    # An image that failed this recently neither keeps a GPU session open nor
    # opens a new one on its own, so one image that keeps failing cannot wake
    # the machine every tick.
    gpu_failed_image_retry_hours: int = Field(
        default=6, ge=1, validation_alias="GPU_FAILED_IMAGE_RETRY_HOURS"
    )
    # `jobs serve`: minutes between two Google Drive pulls (it also pulls at
    # startup), so a hand edit made on Drive reaches the service within this
    # time. It pushes only after a tick that changed a synced file.
    drive_pull_interval_minutes: int = Field(
        default=60,
        ge=1,
        validation_alias="DRIVE_PULL_INTERVAL_MINUTES",
    )
    # How long a provider's model catalog and capabilities cache are considered fresh.
    model_cache_ttl_hours: int = Field(
        default=24,
        validation_alias="MODEL_CACHE_TTL_HOURS",
    )

    # Shared Fanvue OAuth/API settings used by CLI auth and publishing.
    fanvue_oauth_issuer_base_url: str = Field(
        default="https://auth.fanvue.com",
        validation_alias="FANVUE_WEBAPP_OAUTH_ISSUER_BASE_URL",
    )
    fanvue_api_base_url: str = Field(
        default="https://api.fanvue.com",
        validation_alias="FANVUE_WEBAPP_API_BASE_URL",
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="allow",  # Allow dynamic keys like OPENROUTER_API_KEY_* and *_FANVUE_*
    )

    def provider_keys(self, prefix: str) -> dict[str, str]:
        """Returns all non-empty dynamic keys whose name starts with prefix."""
        raw = self.model_dump()
        return {
            k: v for k, v in raw.items() if k.upper().startswith(prefix.upper()) and v
        }

    @property
    def openrouter_keys(self) -> dict[str, str]:
        """Returns a dictionary of all non-empty OpenRouter keys."""
        return self.provider_keys("OPENROUTER_API_KEY")

    def get_fanvue_oauth_credentials(self, alias: str) -> FanvueOAuthCredentials:
        """Dynamically retrieves Fanvue OAuth credentials for a profile alias."""
        alias_norm = alias.strip().replace(" ", "_").lower()
        alias_env_prefix = alias_norm.upper()
        extras = self.model_extra or {}
        client_id = extras.get(f"fanvue_webapp_{alias_norm}_oauth_client_id")
        client_secret = extras.get(f"fanvue_webapp_{alias_norm}_oauth_client_secret")

        missing_keys = [
            key
            for key, value in {
                f"FANVUE_WEBAPP_{alias_env_prefix}_OAUTH_CLIENT_ID": client_id,
                f"FANVUE_WEBAPP_{alias_env_prefix}_OAUTH_CLIENT_SECRET": client_secret,
            }.items()
            if not value
        ]
        if missing_keys:
            raise EnvironmentError(
                f"Missing Fanvue OAuth credentials for alias '{alias}'. "
                f"Ensure these variables exist in .env: {', '.join(missing_keys)}"
            )

        assert client_id is not None
        assert client_secret is not None

        try:
            return FanvueOAuthCredentials(
                client_id=client_id,
                client_secret=client_secret,
            )
        except ValidationError as e:
            raise EnvironmentError(
                f"Invalid Fanvue OAuth credentials for alias '{alias}': {e}"
            )

    def get_meta_credentials(self, alias: str) -> MetaCredentials:
        """
        Dynamically retrieves Meta credentials for a given profile alias.
        """
        alias_norm = alias.strip().replace(" ", "_").lower()  # lowercase
        alias_env_prefix = alias_norm.upper()
        extras = self.model_extra or {}
        instagram_account_id = extras.get(f"{alias_norm}_instagram_account_id")
        facebook_page_id = extras.get(f"{alias_norm}_facebook_page_id")
        facebook_page_access_token = extras.get(
            f"{alias_norm}_facebook_page_access_token"
        )

        missing_keys = [
            key
            for key, value in {
                f"{alias_env_prefix}_INSTAGRAM_ACCOUNT_ID": instagram_account_id,
                f"{alias_env_prefix}_FACEBOOK_PAGE_ID": facebook_page_id,
                f"{alias_env_prefix}_FACEBOOK_PAGE_ACCESS_TOKEN": facebook_page_access_token,
            }.items()
            if not value
        ]
        if missing_keys:
            raise EnvironmentError(
                f"Missing Meta credentials for alias '{alias}'. "
                f"Ensure these variables exist in .env: {', '.join(missing_keys)}"
            )

        # This is just to satisfy the type checker below
        # since we already check for missing keys above
        assert instagram_account_id is not None
        assert facebook_page_id is not None
        assert facebook_page_access_token is not None

        try:
            return MetaCredentials(
                instagram_account_id=instagram_account_id,
                facebook_page_id=facebook_page_id,
                facebook_page_access_token=facebook_page_access_token,
            )
        except ValidationError as e:
            raise EnvironmentError(f"Invalid Meta credentials for alias '{alias}': {e}")

    def get_facebook_media_staging_credentials(
        self,
    ) -> FacebookMediaStagingCredentials:
        """
        Retrieves the shared Facebook staging credentials used to generate public
        media URLs for Instagram publishing.
        """
        extras = self.model_extra or {}
        page_id = extras.get("facebook_staging_page_id")
        page_access_token = extras.get("facebook_staging_page_access_token")

        missing_keys = [
            key
            for key, value in {
                "FACEBOOK_STAGING_PAGE_ID": page_id,
                "FACEBOOK_STAGING_PAGE_ACCESS_TOKEN": page_access_token,
            }.items()
            if not value
        ]
        if missing_keys:
            raise EnvironmentError(
                "Missing Facebook staging credentials. Ensure these variables "
                f"exist in .env: {', '.join(missing_keys)}"
            )

        assert isinstance(page_id, str)
        assert isinstance(page_access_token, str)

        try:
            return FacebookMediaStagingCredentials(
                page_id=page_id,
                page_access_token=page_access_token,
            )
        except ValidationError as e:
            raise EnvironmentError(f"Invalid Facebook staging credentials: {e}")

    # ---------------- Extraction Methods ----------------

    def extract_openrouter_keys(self) -> list[str]:
        """Extracts all OpenRouter API key values."""
        return list(self.openrouter_keys.values())

    # This key is not being used currently
    def extract_openai_key(self) -> str:
        """Returns the single OpenAI API key."""
        return self.openai_api_key

    def extract_deepseek_key(self) -> str:
        """Returns the single DeepSeek API key."""
        return self.deepseek_api_key


# Instantiate once (singleton) for the entire application
settings = Settings()  # type: ignore[call-arg]
