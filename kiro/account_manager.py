# -*- coding: utf-8 -*-

# Kiro Gateway
# https://github.com/jwadow/kiro-gateway
# Copyright (C) 2025 Jwadow
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

"""
Unified Account System for Kiro Gateway (SQLite-backed).

Persistent state lives in admin.db:
  - accounts         : account configurations (replaces credentials.json)
  - account_state    : per-account runtime state (failures, stats, ...)
  - app_state        : global runtime state (current_account_index)

Public API is unchanged so routes/main.py remain untouched. New admin-only
methods (add_account / update_account / remove_account / reload / reset)
are added for use by the admin panel.
"""

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from loguru import logger

from kiro.auth import KiroAuthManager, AuthType
from kiro.cache import ModelInfoCache
from kiro.model_resolver import ModelResolver, normalize_model_name
from kiro.config import (
    HIDDEN_MODELS,
    MODEL_ALIASES,
    HIDDEN_FROM_LIST,
    ACCOUNT_RECOVERY_TIMEOUT,
    ACCOUNT_MAX_BACKOFF_MULTIPLIER,
    ACCOUNT_PROBABILISTIC_RETRY_CHANCE,
    ACCOUNT_CACHE_TTL,
    STATE_SAVE_INTERVAL_SECONDS,
    FALLBACK_MODELS,
    VPN_PROXY_URL,
)
from kiro.account_errors import ErrorType
from kiro.http_client import KiroHttpClient
from kiro.admin import db as admin_db
from kiro.admin import settings_cache
from kiro.admin.hooks import record_request

import random


APP_STATE_CURRENT_INDEX = "current_account_index"


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{int(seconds / 60)}m"
    if seconds < 86400:
        return f"{int(seconds / 3600)}h"
    return f"{int(seconds / 86400)}d"


def generate_account_id() -> str:
    """Short random id for a new account row."""
    return "acc_" + secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:12]


def _generate_machine_id() -> str:
    """UUID v4 machine id for Kiro request tracking.

    Mirrors Kiro-Go's config.GenerateMachineId() so our UA headers look the
    same shape as the Go project's.
    """
    import uuid
    return str(uuid.uuid4())


@dataclass
class AccountStats:
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0


@dataclass
class ModelCooldown:
    failures: int = 0
    last_failure_time: float = 0.0


@dataclass
class Account:
    id: str
    alias: str = ""
    type: str = ""
    config: Dict = field(default_factory=dict)
    priority: int = 100
    weight: int = 1
    enabled: bool = True
    auth_manager: Optional[KiroAuthManager] = None
    model_cache: Optional[ModelInfoCache] = None
    model_resolver: Optional[ModelResolver] = None
    model_cooldowns: Dict[str, ModelCooldown] = field(default_factory=dict)
    models_cached_at: float = 0.0
    stats: AccountStats = field(default_factory=AccountStats)
    last_error_at: Optional[int] = None
    last_error_code: Optional[int] = None
    last_error_reason: Optional[str] = None
    token_expires_at: Optional[int] = None

    @property
    def failures(self) -> int:
        if not self.model_cooldowns:
            return 0
        return max(mc.failures for mc in self.model_cooldowns.values())

    @property
    def last_failure_time(self) -> float:
        if not self.model_cooldowns:
            return 0.0
        return max(mc.last_failure_time for mc in self.model_cooldowns.values())


@dataclass
class ModelAccountList:
    accounts: List[str] = field(default_factory=list)


class AccountManager:
    """
    Manages multiple Kiro accounts with intelligent failover.

    All persistent state lives in admin.db. Legacy credentials.json/state.json
    are no longer read or written by this class.
    """

    def __init__(self, credentials_file: str = "", state_file: str = ""):
        # credentials_file/state_file kept as parameters for backward compat
        # with the old constructor signature but are no longer used.
        self._accounts: Dict[str, Account] = {}
        self._model_to_accounts: Dict[str, ModelAccountList] = {}
        self._lock = asyncio.Lock()
        self._dirty = False
        self._current_account_index: int = 0

    # ------------------------------------------------------------------
    # Load / persist
    # ------------------------------------------------------------------

    async def load_credentials(self) -> None:
        """Load account rows from SQLite into memory."""
        rows = await admin_db.fetch_all(
            "SELECT id, alias, type, config_json, priority, weight, enabled "
            "FROM accounts WHERE enabled = 1 "
            "ORDER BY priority ASC, created_at ASC"
        )

        for row in rows:
            try:
                config = json.loads(row["config_json"])
            except Exception as e:
                logger.warning(f"Skipping account {row['id']}: invalid config_json ({e})")
                continue

            account = Account(
                id=row["id"],
                alias=row["alias"],
                type=row["type"],
                config=config,
                priority=row["priority"],
                weight=max(1, int(row["weight"] or 1)),
                enabled=bool(row["enabled"]),
            )
            self._accounts[row["id"]] = account

        logger.info(f"Loaded {len(self._accounts)} account(s) from admin.db")

    async def load_state(self) -> None:
        """Restore runtime state from admin.db."""
        idx_raw = await admin_db.get_app_state(APP_STATE_CURRENT_INDEX, "0")
        try:
            self._current_account_index = int(idx_raw)
        except (TypeError, ValueError):
            self._current_account_index = 0

        rows = await admin_db.fetch_all(
            "SELECT account_id, failures, last_failure_time, models_cached_at, "
            "total_requests, successful_requests, failed_requests, "
            "last_error_at, last_error_code, last_error_reason, token_expires_at, "
            "model_cooldowns_json "
            "FROM account_state"
        )

        for row in rows:
            account = self._accounts.get(row["account_id"])
            if not account:
                continue

            # Restore per-model cooldowns
            cooldowns_raw = row["model_cooldowns_json"] if "model_cooldowns_json" in row.keys() else None
            if cooldowns_raw:
                try:
                    cooldowns_data = json.loads(cooldowns_raw)
                    for model_name, cd_data in cooldowns_data.items():
                        account.model_cooldowns[model_name] = ModelCooldown(
                            failures=cd_data.get("failures", 0),
                            last_failure_time=cd_data.get("last_failure_time", 0.0),
                        )
                except (json.JSONDecodeError, TypeError):
                    pass
            elif row["failures"] and row["failures"] > 0:
                # Legacy: migrate old account-level failures to a generic cooldown entry
                account.model_cooldowns["_legacy"] = ModelCooldown(
                    failures=row["failures"],
                    last_failure_time=row["last_failure_time"],
                )

            account.models_cached_at = row["models_cached_at"]
            account.stats = AccountStats(
                total_requests=row["total_requests"],
                successful_requests=row["successful_requests"],
                failed_requests=row["failed_requests"],
            )
            account.last_error_at = row["last_error_at"]
            account.last_error_code = row["last_error_code"]
            account.last_error_reason = row["last_error_reason"]
            account.token_expires_at = row["token_expires_at"]

        logger.debug(f"Restored runtime state for {len(rows)} account(s)")

    async def _save_state(self) -> None:
        """Persist current runtime state to admin.db."""
        try:
            await admin_db.set_app_state(
                APP_STATE_CURRENT_INDEX, str(self._current_account_index)
            )

            async with admin_db.connection() as db:
                for account_id, account in self._accounts.items():
                    cooldowns_json = json.dumps({
                        model: {"failures": mc.failures, "last_failure_time": mc.last_failure_time}
                        for model, mc in account.model_cooldowns.items()
                        if mc.failures > 0
                    }) if account.model_cooldowns else None

                    await db.execute(
                        "INSERT INTO account_state "
                        "(account_id, failures, last_failure_time, models_cached_at, "
                        " total_requests, successful_requests, failed_requests, "
                        " last_error_at, last_error_code, last_error_reason, token_expires_at, "
                        " model_cooldowns_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(account_id) DO UPDATE SET "
                        "  failures = excluded.failures, "
                        "  last_failure_time = excluded.last_failure_time, "
                        "  models_cached_at = excluded.models_cached_at, "
                        "  total_requests = excluded.total_requests, "
                        "  successful_requests = excluded.successful_requests, "
                        "  failed_requests = excluded.failed_requests, "
                        "  last_error_at = excluded.last_error_at, "
                        "  last_error_code = excluded.last_error_code, "
                        "  last_error_reason = excluded.last_error_reason, "
                        "  token_expires_at = excluded.token_expires_at, "
                        "  model_cooldowns_json = excluded.model_cooldowns_json",
                        (
                            account_id,
                            account.failures,
                            account.last_failure_time,
                            account.models_cached_at,
                            account.stats.total_requests,
                            account.stats.successful_requests,
                            account.stats.failed_requests,
                            account.last_error_at,
                            account.last_error_code,
                            account.last_error_reason,
                            account.token_expires_at,
                            cooldowns_json,
                        ),
                    )
                await db.commit()
        except Exception as e:
            logger.error(f"Failed to save state: {e}")

    async def save_state_periodically(self) -> None:
        while True:
            await asyncio.sleep(STATE_SAVE_INTERVAL_SECONDS)
            if self._dirty:
                async with self._lock:
                    await self._save_state()
                    self._dirty = False

    # ------------------------------------------------------------------
    # Admin-facing CRUD
    # ------------------------------------------------------------------

    async def add_account(
        self,
        alias: str,
        type: str,
        config: Dict,
        priority: int = 100,
        enabled: bool = True,
        weight: int = 1,
    ) -> Account:
        """Insert a new account row and load it into memory."""
        account_id = generate_account_id()
        now = int(time.time())

        # Ensure every account has a stable machine_id for Kiro request tracking.
        # Matches Kiro-Go's GenerateMachineId() (UUID v4).
        if "machine_id" not in config or not config["machine_id"]:
            config = dict(config)
            config["machine_id"] = _generate_machine_id()

        weight = max(1, int(weight or 1))

        await admin_db.execute(
            "INSERT INTO accounts "
            "(id, alias, type, config_json, priority, weight, enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                account_id,
                alias or account_id,
                type,
                json.dumps(config, ensure_ascii=False),
                priority,
                weight,
                1 if enabled else 0,
                now,
                now,
            ),
        )
        await admin_db.execute(
            "INSERT INTO account_state (account_id) VALUES (?) "
            "ON CONFLICT(account_id) DO NOTHING",
            (account_id,),
        )

        async with self._lock:
            account = Account(
                id=account_id,
                alias=alias or account_id,
                type=type,
                config=config,
                priority=priority,
                weight=weight,
                enabled=enabled,
            )
            if enabled:
                self._accounts[account_id] = account

        logger.info(f"Added account {account_id} (alias={alias}, type={type}, weight={weight})")
        return account

    async def update_account(
        self,
        account_id: str,
        alias: Optional[str] = None,
        config: Optional[Dict] = None,
        priority: Optional[int] = None,
        enabled: Optional[bool] = None,
        weight: Optional[int] = None,
    ) -> None:
        """Update fields on an existing account row and reload in memory."""
        sets = []
        params: list = []
        if alias is not None:
            sets.append("alias = ?")
            params.append(alias)
        if config is not None:
            sets.append("config_json = ?")
            params.append(json.dumps(config, ensure_ascii=False))
        if priority is not None:
            sets.append("priority = ?")
            params.append(priority)
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if weight is not None:
            sets.append("weight = ?")
            params.append(max(1, int(weight or 1)))

        if not sets:
            return

        sets.append("updated_at = ?")
        params.append(int(time.time()))
        params.append(account_id)

        await admin_db.execute(
            f"UPDATE accounts SET {', '.join(sets)} WHERE id = ?",
            tuple(params),
        )

        async with self._lock:
            account = self._accounts.get(account_id)

            # If account was disabled, remove from active set
            if enabled is False and account:
                self._accounts.pop(account_id, None)
                self._purge_from_model_map(account_id)
                return

            # If account was just (re-)enabled and not in active set, create it
            if (enabled is True or enabled is None) and not account:
                row = await admin_db.fetch_one(
                    "SELECT id, alias, type, config_json, priority, weight, enabled "
                    "FROM accounts WHERE id = ?",
                    (account_id,),
                )
                if row and row["enabled"]:
                    try:
                        cfg = json.loads(row["config_json"])
                        self._accounts[account_id] = Account(
                            id=row["id"],
                            alias=row["alias"],
                            type=row["type"],
                            config=cfg,
                            priority=row["priority"],
                            weight=max(1, int(row["weight"] or 1)),
                            enabled=True,
                        )
                    except Exception as e:
                        logger.warning(f"Failed to reload account {account_id}: {e}")
                return

            # Active account: patch in-memory fields, drop initialized state so
            # the next request re-initializes with the new config.
            if account:
                priority_changed = priority is not None and account.priority != priority
                if alias is not None:
                    account.alias = alias
                if config is not None:
                    account.config = config
                    account.auth_manager = None
                    account.model_cache = None
                    account.model_resolver = None
                    account.models_cached_at = 0.0
                    self._purge_from_model_map(account_id)
                if priority is not None:
                    account.priority = priority
                if weight is not None:
                    account.weight = max(1, int(weight or 1))

                # Rebuild the dict ordering so _build_weighted_rotation picks
                # up the new priority immediately. Python dicts iterate in
                # insertion order, which is how load_credentials establishes
                # the (priority asc, alias asc) order — so on a priority
                # change we have to rebuild the dict to reorder it.
                if priority_changed:
                    reordered = sorted(
                        self._accounts.items(),
                        key=lambda kv: (kv[1].priority, kv[1].alias),
                    )
                    self._accounts = {k: v for k, v in reordered}

    async def remove_account(self, account_id: str) -> None:
        """Delete account + state rows and drop from memory."""
        await admin_db.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        async with self._lock:
            self._accounts.pop(account_id, None)
            self._purge_from_model_map(account_id)

    async def reset_account(self, account_id: str) -> None:
        """Clear failure/cooldown counters for an account."""
        async with self._lock:
            account = self._accounts.get(account_id)
            if account:
                account.model_cooldowns.clear()
                account.last_error_at = None
                account.last_error_code = None
                account.last_error_reason = None
                self._dirty = True
        await admin_db.execute(
            "UPDATE account_state SET failures = 0, last_failure_time = 0, "
            "model_cooldowns_json = NULL, "
            "last_error_at = NULL, last_error_code = NULL, last_error_reason = NULL "
            "WHERE account_id = ?",
            (account_id,),
        )

    def list_accounts(self) -> List[Account]:
        """Snapshot of in-memory (enabled) accounts."""
        return list(self._accounts.values())

    def get_account(self, account_id: str) -> Optional[Account]:
        return self._accounts.get(account_id)

    def _purge_from_model_map(self, account_id: str) -> None:
        empty_models = []
        for model, mal in self._model_to_accounts.items():
            if account_id in mal.accounts:
                mal.accounts.remove(account_id)
            if not mal.accounts:
                empty_models.append(model)
        for m in empty_models:
            self._model_to_accounts.pop(m, None)

    # ------------------------------------------------------------------
    # Initialization
    # ------------------------------------------------------------------

    def _build_auth_manager(self, account: Account) -> Optional[KiroAuthManager]:
        """Construct a KiroAuthManager from an account's stored config.

        Supported credential types:
          - "json"          - path-based Kiro IDE credential file
          - "sqlite"        - path-based kiro-cli SQLite db (legacy)
          - "refresh_token" - inline credentials. When config.client_id and
                              config.client_secret are both set, KiroAuthManager
                              auto-detects AWS_SSO_OIDC mode; otherwise it
                              falls back to KIRO_DESKTOP (social refreshToken).
        """
        config = account.config
        cred_type = account.type
        machine_id = config.get("machine_id")
        proxy_url = settings_cache.resolve_proxy_url(
            config.get("proxy_url", ""), VPN_PROXY_URL
        ) or None

        try:
            if cred_type == "json":
                return KiroAuthManager(
                    creds_file=config.get("path"),
                    profile_arn=config.get("profile_arn"),
                    region=config.get("region", "us-east-1"),
                    api_region=config.get("api_region"),
                    machine_id=machine_id,
                    proxy_url=proxy_url,
                )
            if cred_type == "sqlite":
                return KiroAuthManager(
                    sqlite_db=config.get("path"),
                    profile_arn=config.get("profile_arn"),
                    region=config.get("region", "us-east-1"),
                    api_region=config.get("api_region"),
                    machine_id=machine_id,
                    proxy_url=proxy_url,
                )
            if cred_type == "refresh_token":
                # Route by explicit auth_method first, then fall back to
                # presence of OIDC client credentials. Matches Kiro-Go: a
                # social-login export with stale client_id residue must still
                # go through the Kiro Desktop endpoint.
                auth_method = (config.get("auth_method") or "").lower()
                client_id = config.get("client_id")
                client_secret = config.get("client_secret")

                if auth_method == "social":
                    is_oidc = False
                elif auth_method == "idc":
                    is_oidc = True
                else:
                    is_oidc = bool(client_id and client_secret)

                return KiroAuthManager(
                    refresh_token=config.get("refresh_token"),
                    profile_arn=config.get("profile_arn"),
                    region=config.get("region", "us-east-1"),
                    api_region=config.get("api_region"),
                    client_id=client_id if is_oidc else None,
                    client_secret=client_secret if is_oidc else None,
                    machine_id=machine_id,
                    auth_method=auth_method or None,
                    proxy_url=proxy_url,
                )
            logger.error(f"Unknown credential type: {cred_type}")
            return None
        except Exception as e:
            logger.error(f"Failed to build auth manager for {account.id}: {e}")
            return None

    async def _initialize_account(self, account_id: str) -> bool:
        account = self._accounts.get(account_id)
        if not account:
            return False

        try:
            auth_manager = self._build_auth_manager(account)
            if auth_manager is None:
                return False

            # Verify credentials by fetching a token.
            await auth_manager.get_access_token()

            # Record token expiry so the admin UI can surface it.
            try:
                if auth_manager._expires_at:
                    account.token_expires_at = int(auth_manager._expires_at.timestamp())
            except Exception:
                pass

            params = {"origin": "AI_EDITOR"}
            if auth_manager.auth_type == AuthType.KIRO_DESKTOP and auth_manager.profile_arn:
                params["profileArn"] = auth_manager.profile_arn

            list_models_url = f"{auth_manager.q_host}/ListAvailableModels"
            proxy_url = settings_cache.resolve_proxy_url(
                account.config.get("proxy_url", ""), VPN_PROXY_URL
            ) or None
            http_client = KiroHttpClient(auth_manager, shared_client=None, proxy_url=proxy_url)

            try:
                response = await http_client.request_with_retry(
                    method="GET",
                    url=list_models_url,
                    json_data=None,
                    params=params,
                    stream=False,
                )
                if response.status_code == 200:
                    data = response.json()
                    models_list = data.get("models", [])
                else:
                    raise Exception(f"HTTP {response.status_code}")
            except Exception as e:
                logger.error(
                    f"Failed to fetch models for {account_id} after retries: {e}"
                )
                logger.warning(
                    "Using pre-configured fallback models. Models will be refreshed on next TTL cycle."
                )
                models_list = FALLBACK_MODELS
            finally:
                await http_client.close()

            model_cache = ModelInfoCache()
            await model_cache.update(models_list)
            for display_name, internal_id in HIDDEN_MODELS.items():
                model_cache.add_hidden_model(display_name, internal_id)

            model_resolver = ModelResolver(
                cache=model_cache,
                hidden_models=HIDDEN_MODELS,
                aliases=MODEL_ALIASES,
                hidden_from_list=HIDDEN_FROM_LIST,
            )

            account.auth_manager = auth_manager
            account.model_cache = model_cache
            account.model_resolver = model_resolver
            account.models_cached_at = time.time()

            for model in model_resolver.get_available_models():
                if model not in self._model_to_accounts:
                    self._model_to_accounts[model] = ModelAccountList()
                if account_id not in self._model_to_accounts[model].accounts:
                    self._model_to_accounts[model].accounts.append(account_id)

            logger.info(
                f"Initialized account {account_id} "
                f"({len(model_resolver.get_available_models())} models)"
            )
            self._dirty = True
            return True

        except Exception as e:
            logger.error(f"Failed to initialize account {account_id}: {e}")
            return False

    async def _refresh_account_models(self, account_id: str) -> None:
        account = self._accounts.get(account_id)
        if not account or not account.auth_manager:
            return

        proxy_url = settings_cache.resolve_proxy_url(
            account.config.get("proxy_url", ""), VPN_PROXY_URL
        ) or None
        http_client = KiroHttpClient(account.auth_manager, shared_client=None, proxy_url=proxy_url)
        try:
            params = {"origin": "AI_EDITOR"}
            if account.auth_manager.auth_type == AuthType.KIRO_DESKTOP and account.auth_manager.profile_arn:
                params["profileArn"] = account.auth_manager.profile_arn

            list_models_url = f"{account.auth_manager.q_host}/ListAvailableModels"
            response = await http_client.request_with_retry(
                method="GET",
                url=list_models_url,
                json_data=None,
                params=params,
                stream=False,
            )
            if response.status_code == 200:
                data = response.json()
                models_list = data.get("models", [])
                await account.model_cache.update(models_list)
                account.models_cached_at = time.time()

                for model in account.model_resolver.get_available_models():
                    if model not in self._model_to_accounts:
                        self._model_to_accounts[model] = ModelAccountList()
                    if account_id not in self._model_to_accounts[model].accounts:
                        self._model_to_accounts[model].accounts.append(account_id)

                self._dirty = True
        except Exception as e:
            logger.warning(f"Failed to refresh models for {account_id}: {e}")
        finally:
            await http_client.close()

    # ------------------------------------------------------------------
    # Request-time selection
    # ------------------------------------------------------------------

    def _build_weighted_rotation(self) -> List[str]:
        """Expand accounts into a weighted rotation list.

        An account with weight=N appears N times in the list, so a simple
        round-robin sweep over this list naturally favours high-weight
        accounts in proportion to their weight.

        Mirrors Kiro-Go's pool.Reload(): weight<=1 appears once, weight=2
        twice, etc. The list order follows insertion order of self._accounts
        which itself is ordered by (priority asc, created_at asc) from
        load_credentials.
        """
        rotation: List[str] = []
        for acc_id, acc in self._accounts.items():
            reps = max(1, int(acc.weight or 1))
            rotation.extend([acc_id] * reps)
        return rotation

    async def get_next_account(
        self, model: str, exclude_accounts: Optional[set] = None
    ) -> Optional[Account]:
        async with self._lock:
            if not self._accounts:
                return None

            # Single account: bypass Circuit Breaker so real errors surface.
            if len(self._accounts) == 1:
                account_id = next(iter(self._accounts))
                account = self._accounts[account_id]
                if exclude_accounts and account_id in exclude_accounts:
                    return None
                if account.auth_manager is None:
                    if not await self._initialize_account(account_id):
                        return None
                if account.models_cached_at > 0:
                    age = time.time() - account.models_cached_at
                    if age > ACCOUNT_CACHE_TTL:
                        try:
                            await self._refresh_account_models(account_id)
                        except Exception as e:
                            logger.warning(f"TTL refresh failed for {account_id}: {e}")
                if account.model_resolver:
                    normalized = normalize_model_name(model)
                    if normalized not in account.model_resolver.get_available_models():
                        return None
                return account

            normalized_model = normalize_model_name(model)
            rotation = self._build_weighted_rotation()
            if not rotation:
                return None

            # Advance the global cursor by 1 every call so successive requests
            # visit different slots even when all accounts are healthy. This
            # replaces the previous sticky-index behaviour which starved
            # lower-priority / lower-weight accounts.
            self._current_account_index = (self._current_account_index + 1) % len(rotation)
            start = self._current_account_index
            self._dirty = True

            seen: set = set()
            for i in range(len(rotation)):
                idx = (start + i) % len(rotation)
                account_id = rotation[idx]
                if account_id in seen:
                    continue
                seen.add(account_id)

                account = self._accounts.get(account_id)
                if account is None:
                    continue

                if exclude_accounts and account_id in exclude_accounts:
                    continue

                model_cd = account.model_cooldowns.get(normalized_model)
                if model_cd and model_cd.failures > 0:
                    time_since_failure = time.time() - model_cd.last_failure_time
                    backoff_multiplier = min(
                        2 ** (model_cd.failures - 1),
                        ACCOUNT_MAX_BACKOFF_MULTIPLIER,
                    )
                    effective_timeout = ACCOUNT_RECOVERY_TIMEOUT * backoff_multiplier
                    if time_since_failure < effective_timeout:
                        if random.random() > ACCOUNT_PROBABILISTIC_RETRY_CHANCE:
                            continue
                        logger.info(f"Probabilistic retry for {account_id} model={normalized_model}")
                    else:
                        logger.info(
                            f"Half-Open state for {account_id} model={normalized_model} "
                            f"(recovery timeout passed, effective={effective_timeout}s)"
                        )

                if account.auth_manager is None:
                    if not await self._initialize_account(account_id):
                        init_cd = account.model_cooldowns.get(normalized_model)
                        if init_cd is None:
                            init_cd = ModelCooldown()
                            account.model_cooldowns[normalized_model] = init_cd
                        init_cd.failures += 1
                        init_cd.last_failure_time = time.time()
                        self._dirty = True
                        continue

                if account.models_cached_at > 0:
                    age = time.time() - account.models_cached_at
                    if age > ACCOUNT_CACHE_TTL:
                        try:
                            await self._refresh_account_models(account_id)
                        except Exception as e:
                            logger.warning(f"TTL refresh failed for {account_id}: {e}")

                if normalized_model not in account.model_resolver.get_available_models():
                    continue

                return account

            return None

    # ------------------------------------------------------------------
    # Feedback
    # ------------------------------------------------------------------

    async def report_success(
        self, account_id: str, model: str, latency_ms: Optional[int] = None,
        tokens: Optional[int] = None
    ) -> None:
        async with self._lock:
            account = self._accounts.get(account_id)
            if not account:
                return

            normalized = normalize_model_name(model)
            model_cd = account.model_cooldowns.get(normalized)
            if model_cd and model_cd.failures > 0:
                del account.model_cooldowns[normalized]
                self._dirty = True

            account.stats.total_requests += 1
            account.stats.successful_requests += 1
            self._dirty = True

        record_request(
            account_id=account_id,
            model=model,
            status_code=200,
            latency_ms=latency_ms,
            error_reason=None,
            api_type="",
            success=True,
            tokens=tokens,
        )

    async def report_failure(
        self,
        account_id: str,
        model: str,
        error_type: ErrorType,
        status_code: int,
        reason: Optional[str],
        latency_ms: Optional[int] = None,
    ) -> None:
        async with self._lock:
            account = self._accounts.get(account_id)
            if not account:
                return

            if error_type == ErrorType.RECOVERABLE:
                normalized = normalize_model_name(model)
                model_cd = account.model_cooldowns.get(normalized)
                if model_cd is None:
                    model_cd = ModelCooldown()
                    account.model_cooldowns[normalized] = model_cd
                model_cd.failures += 1
                model_cd.last_failure_time = time.time()
                self._dirty = True

                backoff_multiplier = min(
                    2 ** (model_cd.failures - 1), ACCOUNT_MAX_BACKOFF_MULTIPLIER
                )
                effective_timeout = ACCOUNT_RECOVERY_TIMEOUT * backoff_multiplier
                logger.warning(
                    f"Account {account_id} model={normalized} failure #{model_cd.failures}: "
                    f"status={status_code}, reason={reason}, "
                    f"cooldown={_format_duration(effective_timeout)}"
                )

            account.stats.total_requests += 1
            account.stats.failed_requests += 1
            account.last_error_at = int(time.time())
            account.last_error_code = status_code
            account.last_error_reason = reason
            self._dirty = True

        record_request(
            account_id=account_id,
            model=model,
            status_code=status_code,
            latency_ms=latency_ms,
            error_reason=reason,
            api_type="",
            success=False,
        )

    # ------------------------------------------------------------------
    # Legacy helpers
    # ------------------------------------------------------------------

    def get_first_account(self) -> Account:
        for account in self._accounts.values():
            if account.auth_manager is not None:
                return account
        raise RuntimeError("No initialized accounts available")

    def get_all_available_models(self) -> List[str]:
        all_models = set()
        for account in self._accounts.values():
            if account.model_resolver:
                all_models.update(account.model_resolver.get_available_models())
        return sorted(all_models)
