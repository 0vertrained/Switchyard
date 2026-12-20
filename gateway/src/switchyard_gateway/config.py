"""Process settings from the environment, and the routing config from YAML.

Settings say how this process runs (where the database is, how often caches refresh).
The routing config says what the gateway can reach: providers, routes and prices.
Provider API keys never live in the YAML: each provider names the environment
variable that holds its key, which Kubernetes fills from Secret Manager.
"""

from __future__ import annotations

import hashlib
import os
import socket
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """How this gateway process runs. Every field reads from SWITCHYARD_<NAME>."""

    model_config = SettingsConfigDict(env_prefix="SWITCHYARD_")

    config_path: Path = Path("config/local.yaml")
    database_url: str | None = None
    # Turns on the admin API. Without it every /admin route answers 404.
    admin_token: str | None = None
    # When set, GET /metrics needs this bearer token.
    metrics_token: str | None = None
    # When set, prompt hashes are HMACs under this key, so nobody can confirm a guessed
    # prompt against the request log. Keep it the same across replicas and restarts.
    prompt_hash_key: str | None = None
    request_log_dir: Path = Path("data/request-logs")
    request_log_flush_seconds: float = 60.0
    ledger_flush_seconds: float = 1.0
    cache_refresh_seconds: float = 5.0
    heartbeat_seconds: float = 5.0
    degraded_grace_seconds: float = 600.0
    startup_timeout_seconds: float = 60.0
    replica_id: str = Field(default_factory=socket.gethostname)
    max_request_bytes: int = 1_000_000
    # Batches carry many requests, so their bodies may be larger. Anthropic takes up to 256 MB
    # and 100,000 requests a batch; these limits keep a batch's body comfortably in memory.
    max_batch_bytes: int = 32_000_000
    max_batch_requests: int = 10_000
    # How often each replica asks providers about open batches, so their cost is counted
    # even when the caller never comes back for the results.
    batch_poll_seconds: float = 300.0
    max_concurrency: int = 512
    response_cache_entries: int = 10_000
    response_cache_ttl_seconds: float = 86_400.0
    # Content samples, for keys that opt in: how long they are kept, and the most characters
    # kept of a request's messages or of its answer.
    sample_retention_days: int = 30
    sample_max_chars: int = 200_000
    # Task tags get their own metric labels up to this many; later ones count as "other",
    # so a client inventing tags cannot blow up the metrics.
    task_label_limit: int = 50


# RFC 2606 keeps .invalid from ever resolving.
UNSET_URL = "http://address-not-set.invalid"


class Timeouts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connect: float = 2.0
    first_token: float = 20.0
    total: float = 300.0


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["openai", "anthropic"]
    base_url: str = ""
    # For a provider on a private network (a machine of your own, over Tailscale), the
    # environment variable holding its address instead, so the address stays out of the config.
    base_url_env: str | None = None
    api_key_env: str | None = None
    timeouts: Timeouts = Timeouts()
    max_retries: int = Field(default=1, ge=0, le=5)
    # The longest answer to ask for when a request names no limit. Anthropic's API needs one,
    # and OpenAI-style clients often send none, expecting the model's own; for a model of your
    # own, it stops an answer that runs on from holding the GPU for half an hour.
    max_output_tokens: int | None = Field(default=None, ge=1, le=1_000_000)

    @model_validator(mode="after")
    def _has_an_address(self) -> ProviderConfig:
        if bool(self.base_url) == bool(self.base_url_env):
            raise ValueError("a provider needs one of base_url and base_url_env")
        return self

    def api_key(self) -> str | None:
        if self.api_key_env is None:
            return None
        return os.environ.get(self.api_key_env)

    def url(self) -> str:
        """The provider's address. One named by an unset variable is an address that cannot
        resolve, so calls to it fail at once and fall back, and the gateway still starts."""
        if self.base_url_env is None:
            return self.base_url
        return os.environ.get(self.base_url_env) or UNSET_URL


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str

    @property
    def ref(self) -> str:
        return f"{self.provider}/{self.model}"


class RouteConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targets: list[Target] = Field(min_length=1)


class Price(BaseModel):
    """US dollars per million tokens."""

    model_config = ConfigDict(extra="forbid")

    input_per_mtok: float = Field(ge=0)
    output_per_mtok: float = Field(ge=0)


class BreakerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    failure_threshold: int = Field(default=5, ge=1)
    cooldown_seconds: float = Field(default=30.0, gt=0)


class GatewayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providers: dict[str, ProviderConfig]
    routes: dict[str, RouteConfig] = {}
    pricing: dict[str, Price] = {}
    breaker: BreakerConfig = BreakerConfig()

    @model_validator(mode="after")
    def _targets_name_known_providers(self) -> GatewayConfig:
        for route_name, route in self.routes.items():
            if "/" in route_name:
                raise ValueError(f"route name {route_name!r} cannot contain '/'")
            for target in route.targets:
                if target.provider not in self.providers:
                    raise ValueError(
                        f"route {route_name!r} names unknown provider {target.provider!r}"
                    )
                if target.ref not in self.pricing:
                    raise ValueError(
                        f"route {route_name!r} target {target.ref!r} has no price. Every "
                        "model needs one, even 0, or daily budgets could not be enforced"
                    )
        return self

    @property
    def version(self) -> str:
        """A short fingerprint of the routing config, recorded on every request."""
        raw = self.model_dump_json(exclude={"pricing"}).encode()
        return "static-" + hashlib.sha256(raw).hexdigest()[:12]


def load_config(path: Path) -> GatewayConfig:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    return GatewayConfig.model_validate(data)
