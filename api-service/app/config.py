from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    mongodb_uri: str = "mongodb://mongodb:27017/codeplatform"
    rabbitmq_url: str = "amqp://guest:guest@rabbitmq:5672/"
    queue_name: str = "code_jobs"
    # Dead-letter topology: jobs that exhaust retries land in dlq_name via dlx_name.
    dlx_name: str = "code_jobs.dlx"
    dlq_name: str = "code_jobs.dlq"
    max_job_retries: int = 3
    max_code_bytes: int = 32768
    cors_origins: str = "http://localhost,http://localhost:5173,http://localhost:80"

    # Authentication (optional in dev, required in production via HTTPS).
    # Legacy single key maps to user "default". Prefer per-user keys:
    #   API_KEYS=key-for-alice:alice,key-for-bob:bob
    api_key: str = ""
    api_keys: str = ""
    # When true, mutating requests must arrive over HTTPS (X-Forwarded-Proto
    # set by the nginx gateway, or the request URL scheme).
    require_https: bool = False

    # Per-user (authenticated) or per-IP (anonymous) submission rate limit.
    submission_rate_limit_per_minute: int = 10

    # In-process response cache for safe GETs (see app/cache.py).
    cache_enabled: bool = True
    cache_ttl_sec: int = 5

    # Circuit breaker guarding RabbitMQ publishes.
    circuit_breaker_failure_threshold: int = 5
    circuit_breaker_reset_timeout_sec: int = 30

    # Stale-submission cleanup sweep (app/stale_cleanup.py): QUEUED/RUNNING
    # submissions untouched for longer than stale_submission_after_sec are
    # marked FAILED. This is the safety net for terminal updates that could
    # not be written at the time (e.g. MongoDB down during the worker's
    # dead-letter update), which would otherwise strand a submission in
    # QUEUED forever. Normal jobs finish in seconds (execution timeout is
    # 10s), so 15 minutes is a very generous staleness bound. Set the
    # interval to 0 to disable the sweep.
    stale_submission_after_sec: int = 900
    stale_cleanup_interval_sec: int = 60

    class Config:
        env_file = ".env"
        extra = "ignore"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def configured_api_keys(self) -> dict[str, str]:
        """Map of presented key -> user id."""
        keys: dict[str, str] = {}
        if self.api_key:
            keys[self.api_key] = "default"
        for pair in self.api_keys.split(","):
            pair = pair.strip()
            if not pair:
                continue
            if ":" in pair:
                key, user = pair.split(":", 1)
                keys[key.strip()] = user.strip()
            else:
                keys[pair] = "default"
        return keys


settings = Settings()
