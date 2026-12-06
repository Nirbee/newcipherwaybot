"""In-memory fake of the RemnawaveClient protocol — no network, deterministic."""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

from src.application.dto.panel import (
    PanelDevice,
    PanelHost,
    PanelNode,
    PanelRef,
    PanelSquad,
    PanelUser,
    PanelUserRef,
    PanelVersion,
    ProvisionSpec,
)


def _key(ref: PanelRef) -> uuid.UUID | None:
    """The fake stores users by uuid, like a 2.x panel; refs may also carry one."""
    if isinstance(ref, PanelUserRef):
        return ref.uuid
    return ref


class FakeRemnawaveClient:
    """Records created users; satisfies application.common.panel.RemnawaveClient."""

    def __init__(self, *, version: tuple[int, int, int] = (2, 8, 0)) -> None:
        self._version = version
        self.users: dict[uuid.UUID | None, PanelUser] = {}
        self.deleted: list[uuid.UUID | None] = []
        self.devices: dict[uuid.UUID | None, list[PanelDevice]] = {}
        self.users_ips: dict[str, list[tuple[str, list[str]]]] = {}
        self.hosts: list[PanelHost] = []
        self.subscription_json: Any = None
        self.subscription_json_fetches = 0
        # Subscription-page config body (None = the panel has none); an Exception is raised.
        self.subpage_config: Any = None
        self.subpage_config_fetches = 0
        # templateJson of the panel's XRAY_JSON subscription template; an Exception is raised.
        self.xray_template: Any = None
        self.xray_template_fetches = 0
        self.short_uuid_lookups = 0
        self.lookup_error: Exception | None = None

    async def get_version(self) -> PanelVersion:
        maj, minr, pat = self._version
        caps = frozenset({"v3_api"}) if maj >= 3 else frozenset()
        return PanelVersion(
            raw=".".join(map(str, self._version)),
            major=maj,
            minor=minr,
            patch=pat,
            capabilities=caps,
        )

    def _make_user(self, spec: ProvisionSpec, panel_uuid: uuid.UUID | None) -> PanelUser:
        return PanelUser(
            uuid=panel_uuid,
            short_id=spec.short_id,
            username=spec.username,
            is_enabled=True,
            expire_at=spec.expire_at,
            traffic_limit_bytes=spec.traffic_limit_bytes,
            traffic_used_bytes=0,
            device_limit=spec.device_limit,
            subscription_url=f"https://panel.test/sub/{spec.short_id}",
            telegram_id=spec.telegram_id,
            internal_squads=spec.internal_squads,
            external_squad=spec.external_squad,
            tag=spec.tag,
        )

    async def create_user(self, spec: ProvisionSpec) -> PanelUser:
        panel_uuid = uuid.uuid4()
        user = self._make_user(spec, panel_uuid)
        self.users[panel_uuid] = user
        return user

    async def update_user(self, ref: PanelRef, spec: ProvisionSpec) -> PanelUser:
        key = _key(ref)
        current = self.users.get(key)
        if spec.only is not None and current is not None:
            # a partial PATCH: only the named fields change, like on the real panel
            fields = {
                "trafficLimitBytes": ("traffic_limit_bytes", spec.traffic_limit_bytes),
                "hwidDeviceLimit": ("device_limit", spec.device_limit),
                "tag": ("tag", spec.extra.get("tag", spec.tag)),
                "expireAt": ("expire_at", spec.expire_at),
            }
            changes = dict(fields[k] for k in spec.only if k in fields)
            self.users[key] = dataclasses.replace(current, **changes)  # type: ignore[arg-type]
            return self.users[key]
        user = self._make_user(spec, key)
        self.users[key] = user
        return user

    async def get_user(self, ref: PanelRef) -> PanelUser | None:
        return self.users.get(_key(ref))

    async def get_user_strict(self, ref: PanelRef) -> PanelUser | None:
        """None only for «not found»; ``lookup_error`` simulates a panel that can't answer."""
        if self.lookup_error is not None:
            raise self.lookup_error
        return self.users.get(_key(ref))

    async def get_user_by_telegram_id(self, telegram_id: int) -> PanelUser | None:
        return next((u for u in self.users.values() if u.telegram_id == telegram_id), None)

    async def get_user_by_short_uuid(self, short_uuid: str) -> PanelUser | None:
        self.short_uuid_lookups += 1
        return next((u for u in self.users.values() if u.short_id == short_uuid), None)

    async def enable_user(self, ref: PanelRef) -> None:
        key = _key(ref)
        user = self.users.get(key)
        if user is not None:
            self.users[key] = dataclasses.replace(user, is_enabled=True)

    async def disable_user(self, ref: PanelRef) -> None:
        key = _key(ref)
        user = self.users.get(key)
        if user is not None:
            self.users[key] = dataclasses.replace(user, is_enabled=False)

    async def delete_user(self, ref: PanelRef) -> None:
        key = _key(ref)
        self.users.pop(key, None)
        self.deleted.append(key)

    async def reset_traffic(self, ref: PanelRef) -> None: ...

    async def revoke_subscription(self, ref: PanelRef) -> PanelUser:
        key = _key(ref)
        user = self.users[key]
        # Like the real panel: a revoke issues a new shortUuid, i.e. a new link token.
        new_short = uuid.uuid4().hex[:16]
        rotated = dataclasses.replace(
            user, short_id=new_short, subscription_url=f"https://panel.test/sub/{new_short}"
        )
        self.users[key] = rotated
        return rotated

    async def drop_connections(self, ref: PanelRef) -> None: ...

    async def start_users_ips_job(self, node_uuid: str) -> str:
        return f"job-{node_uuid}"

    async def get_users_ips_result(self, job_id: str) -> list[tuple[str, list[str]]] | None:
        return self.users_ips.get(job_id, [])

    async def get_devices(self, ref: PanelRef) -> list[PanelDevice]:
        return list(self.devices.get(_key(ref), []))

    async def delete_device(self, ref: PanelRef, hwid: str) -> None:
        key = _key(ref)
        self.devices[key] = [d for d in self.devices.get(key, []) if d.hwid != hwid]

    async def get_internal_squads(self) -> list[PanelSquad]:
        return [PanelSquad(uuid=uuid.uuid4(), name="test-squad")]

    async def get_nodes(self) -> list[PanelNode]:
        return [PanelNode(uuid=uuid.uuid4(), name="node-1", is_online=True)]

    async def list_users(self) -> list[PanelUser]:
        return list(self.users.values())

    async def list_hwid_devices(self) -> list[PanelDevice]:
        return [
            dataclasses.replace(d, user_key=f"uuid:{key}")
            for key, devices in self.devices.items()
            for d in devices
        ]

    async def get_hosts(self) -> list[PanelHost]:
        return list(self.hosts)

    async def fetch_subscription_json(self, subscription_url: str) -> Any:
        self.subscription_json_fetches += 1
        if isinstance(self.subscription_json, Exception):
            raise self.subscription_json
        return self.subscription_json

    async def get_subscription_page_config(self) -> dict[str, Any] | None:
        self.subpage_config_fetches += 1
        if isinstance(self.subpage_config, Exception):
            raise self.subpage_config
        return self.subpage_config

    async def get_xray_template_json(self) -> dict[str, Any] | None:
        self.xray_template_fetches += 1
        if isinstance(self.xray_template, Exception):
            raise self.xray_template
        return self.xray_template

    # not part of the protocol, but handy in assertions
    def created_count(self) -> int:
        return len(self.users) + len(self.deleted)
