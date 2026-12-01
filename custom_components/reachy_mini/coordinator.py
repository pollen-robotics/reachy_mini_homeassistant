"""DataUpdateCoordinator for Reachy Mini.

Fans out to several SDK endpoints in parallel and assembles a
unified, HA-shaped dict the entity platforms read by key:

- ``/api/daemon/status``           — daemon health, motor_control_mode,
                                     firmware version, hardware_id.
- ``/api/daemon/robot-app-lock-status`` — managed app slot owner.
- ``/api/state/doa``               — mic-array direction of arrival.
- ``/api/volume/current``          — speaker volume.
- ``/api/volume/microphone/current`` — microphone volume.

Each fetch is independent: an individual 404 / network error /
malformed response produces ``None`` for that endpoint's contribution
to the dict but does **not** mark the whole coordinator as
``UpdateFailed``. The whole coordinator only fails when *every*
endpoint is unreachable (no network, daemon down) — at which point
HA marks all entities unavailable, which is the correct UX.

HA-shaped derivations live here (not in the SDK):

- ``awake`` = motor_mode in {"enabled", "gravity_compensation"}.
- ``active_app``, ``active_app_transport``, ``remote_session_active``
  derived from the app-lock state + holder name. "Remote session" means
  a remote client (mobile/desktop app over WebRTC) holds the robot app
  slot — deliberately not named after WebRTC itself, since camera-feed
  consumption also uses WebRTC but never takes the slot.
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DAEMON_STATE_RUNNING,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TIMEOUT,
    DOMAIN,
    ENDPOINT_APP_LOCK,
    ENDPOINT_APPS_LIST_INSTALLED,
    ENDPOINT_DOA,
    ENDPOINT_HEAD_STATE,
    ENDPOINT_MOVE_GOTO,
    ENDPOINT_MOVE_LIST,
    ENDPOINT_MOVE_PLAY,
    ENDPOINT_MOVE_RUNNING,
    ENDPOINT_STATUS,
    ENDPOINT_VOLUME_MIC,
    ENDPOINT_VOLUME_SPEAKER,
    RECORDED_MOVE_DATASETS,
)

_LOGGER = logging.getLogger(__name__)

_HEAD_STEP = math.radians(10)
_HEAD_PAN_LIMIT = math.radians(35)
_HEAD_TILT_LIMIT = math.radians(20)
_HEAD_MOVE_DURATION = 0.4
_HEAD_POSE_FIELDS = ("x", "y", "z", "roll", "pitch", "yaw")


def _nudge_angle(angle: float, delta: float, lower: float, upper: float) -> float:
    """Step towards a limit without jumping back from an existing pose."""
    if delta > 0:
        return angle + min(delta, max(0.0, upper - angle))
    return angle - min(-delta, max(0.0, angle - lower))


def _derive_awake(motor_mode: str | None, daemon_state: str | None) -> bool | None:
    """`enabled` and `gravity_compensation` both count as awake.

    A backend that isn't running at all (the Wireless unit's normal
    asleep state — it reports no motor mode) is definitively asleep,
    not unknown.
    """
    if daemon_state is not None and daemon_state != DAEMON_STATE_RUNNING:
        return False
    if motor_mode is None:
        return None
    return motor_mode in ("enabled", "gravity_compensation")


def _derive_app_slot(state: str | None, holder: str | None) -> dict[str, Any]:
    """Expand the raw app-lock fields into HA-shaped values."""
    if state == "local_app":
        return {
            "active_app": holder,
            "active_app_transport": "local",
            "remote_session_active": False,
        }
    if state == "remote_session":
        return {
            "active_app": holder,
            "active_app_transport": "webrtc",
            "remote_session_active": True,
        }
    if state == "free":
        return {
            "active_app": None,
            "active_app_transport": None,
            "remote_session_active": False,
        }
    return {
        "active_app": None,
        "active_app_transport": None,
        "remote_session_active": None,
    }


class ReachyMiniCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fan-out poller for the SDK's individual REST endpoints."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Bind the coordinator to a config entry."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.data[CONF_HOST]}",
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        self._entry = entry
        self._session = async_get_clientsession(hass)
        self._head_move_lock = asyncio.Lock()
        # Recorded-move catalogs. Populated once at setup-time via
        # async_load_move_lists. Stable at runtime — not in the per-tick
        # fan-out poll. Keyed by full HF dataset path.
        self.move_lists: dict[str, list[str]] = {}
        # User's last pick per dataset. Mutated by the select entities'
        # async_select_option; read by the matching play buttons.
        self.selected_move: dict[str, str | None] = {
            ds: None for ds in RECORDED_MOVE_DATASETS
        }
        # Installed app names (SourceKind.INSTALLED only — excludes the
        # not-yet-installed HF Space / dashboard / local catalog).
        # Populated once at setup-time via async_load_available_apps,
        # same lifecycle as move_lists.
        self.available_apps: list[str] = []
        # User's last pick from the app select; read by the start-app button.
        self.selected_app: str | None = None

    @property
    def host(self) -> str:
        """Configured hostname or IP of the daemon."""
        return self._entry.data[CONF_HOST]

    @property
    def port(self) -> int:
        """Configured TCP port of the daemon (default 8000)."""
        return self._entry.data.get(CONF_PORT, DEFAULT_PORT)

    @property
    def base_url(self) -> str:
        """``http://<host>:<port>`` — root for all endpoint paths."""
        return f"http://{self.host}:{self.port}"

    async def _fetch_json(self, path: str) -> Any | None:
        """Fetch one endpoint; return parsed JSON or None on any failure."""
        url = f"{self.base_url}{path}"
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT)
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug("Reachy Mini %s returned %s", path, resp.status)
                    return None
                return await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("Reachy Mini fetch %s failed: %s", path, err)
            return None

    async def async_post(
        self,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        refresh: bool = True,
    ) -> None:
        """POST to a daemon endpoint and optionally refresh coordinator state.

        Shared helper for the integration's writable entities
        (number sliders, select dropdowns, action buttons). Logs and
        re-raises on failure so HA surfaces the action as failed in
        the UI. Triggers an immediate coordinator refresh on success
        so the state snaps to whatever the daemon actually applied —
        users don't have to wait up to 30 s for the next poll.
        """
        url = f"{self.base_url}{path}"
        try:
            async with self._session.post(
                url,
                json=body,
                timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT),
            ) as resp:
                resp.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("Reachy Mini POST %s failed: %s", path, err)
            raise
        if refresh:
            await self.async_request_refresh()

    async def async_look(self, direction: str) -> None:
        """Step the camera head relative to its live pose, or face forward."""
        async with self._head_move_lock:
            state, running = await asyncio.gather(
                self._fetch_json(ENDPOINT_HEAD_STATE),
                self._fetch_json(ENDPOINT_MOVE_RUNNING),
            )
            if not isinstance(state, dict) or not isinstance(running, list):
                raise HomeAssistantError("Could not read the Reachy Mini motion state")
            if state.get("control_mode") != "enabled":
                raise HomeAssistantError(
                    "Enable the Reachy Mini motors to move the camera"
                )
            if running:
                raise HomeAssistantError("Reachy Mini is already running a move")

            head = state.get("head_pose")
            body_yaw = state.get("body_yaw")
            if not isinstance(head, dict) or not all(
                type(value) in (float, int) and math.isfinite(value)
                for value in (body_yaw, *(head.get(key) for key in _HEAD_POSE_FIELDS))
            ):
                raise HomeAssistantError("Could not read the Reachy Mini head pose")

            pose = {key: head[key] for key in _HEAD_POSE_FIELDS}
            target = pose.copy()
            if direction == "center":
                target.update(roll=0.0, pitch=0.0, yaw=body_yaw)
            elif direction in ("left", "right"):
                # Choose the yaw representation nearest the body. The daemon
                # expects yaw in world coordinates and positive yaw turns left.
                yaw = body_yaw + math.remainder(pose["yaw"] - body_yaw, math.tau)
                delta = _HEAD_STEP if direction == "left" else -_HEAD_STEP
                stepped_yaw = _nudge_angle(
                    yaw,
                    delta,
                    max(-math.pi, body_yaw - _HEAD_PAN_LIMIT),
                    min(math.pi, body_yaw + _HEAD_PAN_LIMIT),
                )
                if stepped_yaw != yaw:
                    target["yaw"] = math.remainder(stepped_yaw, math.tau)
            elif direction in ("up", "down"):
                # Positive pitch tilts the camera down.
                delta = _HEAD_STEP if direction == "down" else -_HEAD_STEP
                target["pitch"] = _nudge_angle(
                    pose["pitch"], delta, -_HEAD_TILT_LIMIT, _HEAD_TILT_LIMIT
                )
            else:
                raise ValueError(f"Unknown look direction: {direction}")

            if target == pose:
                return
            await self.async_post(
                ENDPOINT_MOVE_GOTO,
                body={
                    "head_pose": target,
                    "body_yaw": body_yaw,
                    "duration": _HEAD_MOVE_DURATION,
                },
                refresh=False,
            )

    async def _async_update_data(self) -> dict[str, Any]:
        """Poll all endpoints in parallel and assemble the unified dict."""
        status, app_lock, doa, vol_speaker, vol_mic = await asyncio.gather(
            self._fetch_json(ENDPOINT_STATUS),
            self._fetch_json(ENDPOINT_APP_LOCK),
            self._fetch_json(ENDPOINT_DOA),
            self._fetch_json(ENDPOINT_VOLUME_SPEAKER),
            self._fetch_json(ENDPOINT_VOLUME_MIC),
        )

        # If *every* endpoint is None, the daemon is completely
        # unreachable — propagate as UpdateFailed so HA marks the
        # device unavailable. Otherwise, surface what we have.
        if all(x is None for x in (status, app_lock, doa, vol_speaker, vol_mic)):
            raise UpdateFailed(f"Cannot reach Reachy Mini at {self.base_url}")

        data: dict[str, Any] = {
            # Identity / health from /api/daemon/status
            "firmware_version": None,
            "hardware_id": None,
            "robot_name": None,
            "daemon_state": None,
            "motor_mode": None,
            "awake": None,
            # App slot from /api/daemon/robot-app-lock-status
            "active_app": None,
            "active_app_transport": None,
            "remote_session_active": None,
            # DoA from /api/state/doa (null when audio disabled)
            "doa_angle_rad": None,
            "doa_speech_detected": None,
            # Audio mixer
            "speaker_volume": None,
            "mic_volume": None,
        }

        if isinstance(status, dict):
            data["firmware_version"] = status.get("version")
            data["hardware_id"] = status.get("hardware_id")
            data["robot_name"] = status.get("robot_name")
            daemon_state = status.get("state")
            data["daemon_state"] = daemon_state
            backend = status.get("backend_status") or {}
            motor_mode = backend.get("motor_control_mode")
            data["motor_mode"] = motor_mode
            data["awake"] = _derive_awake(motor_mode, daemon_state)

        if isinstance(app_lock, dict):
            data.update(
                _derive_app_slot(app_lock.get("state"), app_lock.get("holder_name"))
            )

        if isinstance(doa, dict):
            data["doa_angle_rad"] = doa.get("angle")
            data["doa_speech_detected"] = doa.get("speech_detected")

        if isinstance(vol_speaker, dict):
            v = vol_speaker.get("volume")
            data["speaker_volume"] = v if isinstance(v, int) and v >= 0 else None

        if isinstance(vol_mic, dict):
            v = vol_mic.get("volume")
            data["mic_volume"] = v if isinstance(v, int) and v >= 0 else None

        return data

    async def async_load_move_lists(self) -> None:
        """Fetch the move name list for each known dataset (best-effort).

        Called once during ``async_setup_entry`` after the first
        coordinator refresh. Failures (404 from older daemons, network
        blip) leave that dataset absent from ``move_lists`` — the
        matching entities are then simply not created downstream.
        """
        for dataset in RECORDED_MOVE_DATASETS:
            path = ENDPOINT_MOVE_LIST.format(dataset=dataset)
            result = await self._fetch_json(path)
            if isinstance(result, list) and result:
                moves = [str(m) for m in result]
                self.move_lists[dataset] = moves
                # Default the selection so a fresh-install button press
                # works without forcing the user to pick first.
                if self.selected_move.get(dataset) is None:
                    self.selected_move[dataset] = moves[0]
            else:
                _LOGGER.info(
                    "Reachy Mini: no recorded moves available for dataset %s",
                    dataset,
                )

    async def async_play_recorded_move(self, dataset: str, move: str) -> None:
        """POST to the play endpoint; re-raises on HTTP failure."""
        await self.async_post(
            ENDPOINT_MOVE_PLAY.format(dataset=dataset, move=move)
        )

    async def async_load_available_apps(self) -> None:
        """Fetch the installed app catalog (best-effort).

        Called once during ``async_setup_entry``, same lifecycle as
        ``async_load_move_lists``. Only installed apps (SourceKind.
        INSTALLED) are listed — not the full HF Space / dashboard /
        local catalog of apps that aren't installed yet. A failure
        (older daemon, network blip) just leaves ``available_apps``
        empty — the app select / start-app button are then simply not
        created downstream.
        """
        result = await self._fetch_json(ENDPOINT_APPS_LIST_INSTALLED)
        if isinstance(result, list) and result:
            names = [str(app["name"]) for app in result if "name" in app]
            self.available_apps = names
            if names and self.selected_app is None:
                self.selected_app = names[0]
        else:
            _LOGGER.info("Reachy Mini: no available apps returned by daemon")
