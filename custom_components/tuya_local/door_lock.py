import asyncio
import logging
import re
import struct
from base64 import b64encode
from secrets import randbelow
from time import time
from datetime import timedelta

from homeassistant.components.lock import LockEntity, LockEntityFeature
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

from .device import TuyaLocalDevice
from .entity import TuyaLocalEntity
from .helpers.device_config import TuyaEntityConfig

_LOGGER = logging.getLogger(__name__)
UNLOCK_COOLDOWN_S = 20.0
GUEST_COOLDOWN_S = 3.0
GUEST_SERIAL = 700
GUEST_USER_ID = 1
TEMP_CODE_ENTITY = "input_text.temp_code"
CODE_PORTE_ENTITY = "input_text.code_porte"
CODE_RE = re.compile(r"^\d{6}$")

def _is_valid_code(code) -> bool:
    if code is None:
        return False
    return bool(CODE_RE.match(str(code).strip()))

def _slugify(text: str) -> str:
    t = str(text).lower().strip()
    t = re.sub(r"[^a-z0-9_]+", "_", t)
    t = re.sub(r"_+", "_", t).strip("_")
    return t or "maison"

def _prefix_from_sensor(entity_id: str) -> str | None:
    try:
        e = str(entity_id).lower()
        if "_unlock_" not in e:
            return None
        p = e.replace("sensor.", "").replace("lock.", "").split("_unlock_")[0]
        p = _slugify(p)
        return p or None
    except Exception:
        return None

def _safe_fire(hass, info):
    try:
        if hass is None:
            return
        loop = getattr(hass, "loop", None)
        if loop is not None:
            try:
                if loop.is_running():
                    loop.call_soon_threadsafe(lambda: hass.bus.async_fire("tuya_local_unlock", dict(info)))
                    return
            except Exception:
                pass
        hass.bus.async_fire("tuya_local_unlock", dict(info))
    except Exception:
        pass

def _safe_write(inst):
    try:
        hass = getattr(inst, "hass", None)
        if hass is None:
            return
        loop = getattr(hass, "loop", None)
        if loop is not None:
            try:
                if loop.is_running():
                    loop.call_soon_threadsafe(inst.async_write_ha_state)
                    return
            except Exception:
                pass
        inst.async_write_ha_state()
    except Exception:
        pass

class Unlock_User:
    UNLOCK_DPS = (1, 2, 3, 4, 5, 6, 41)
    UNLOCK_LABELS = {
        1: "Unlock Finger",
        2: "Unlock Password",
        3: "Unlock Temporary",
        4: "Unlock Dynamic",
        5: "Unlock Card",
        6: "Unlock Face",
        41: "Unlock Remote",
    }
    DP_TO_SENSOR = {
        1: "sensor.maison_unlock_finger",
        2: "sensor.maison_unlock_password",
        3: "sensor.maison_unlock_guest",
        4: "sensor.maison_unlock_dynamic_password",
        5: "sensor.maison_unlock_card",
        6: "sensor.maison_unlock_face",
        41: "sensor.maison_unlock_remote",
    }
    _shared_last_unlock = None
    _shared_last_seen = {}

    def __init__(self, device_prefix: str = "maison"):
        self._device_prefix = _slugify(device_prefix) if device_prefix else "maison"
        self._hass = None

    @property
    def last_unlock(self):
        return Unlock_User._shared_last_unlock

    @last_unlock.setter
    def last_unlock(self, value):
        Unlock_User._shared_last_unlock = value

    @property
    def _last_seen(self):
        return Unlock_User._shared_last_seen

    def _find_sensor_by_label(self, label: str) -> str | None:
        try:
            hass = self._hass
            if hass is None:
                return None
            l_norm = str(label).lower().replace("_", " ").replace("-", " ").strip()
            l_short = l_norm.replace("unlock ", "").strip()
            for eid in hass.states.async_entity_ids("sensor"):
                st = hass.states.get(eid)
                if st is None:
                    continue
                friendly = str(st.attributes.get("friendly_name", "") or "")
                f_norm = friendly.lower().replace("_", " ").replace("-", " ").strip()
                e_norm = str(eid).lower().replace("_", " ").strip()
                if l_norm and l_norm in f_norm:
                    return eid
                if l_norm and l_norm in e_norm:
                    return eid
                if l_short and "unlock" in f_norm and l_short in f_norm:
                    return eid
                if l_short and "unlock" in e_norm and l_short in e_norm:
                    return eid
        except Exception:
            pass
        return None

    def _build_entity_id(self, label: str, dp: int | None = None) -> str:
        if dp is not None and dp in self.DP_TO_SENSOR:
            return self.DP_TO_SENSOR[dp]
        found = self._find_sensor_by_label(label)
        if found:
            return found
        unlock_type = str(label).replace("Unlock ", "").replace("Unlock_", "").strip()
        unlock_type = _slugify(unlock_type)
        if unlock_type == "temporary":
            unlock_type = "guest"
        if unlock_type == "dynamic":
            unlock_type = "dynamic_password"
        return f"sensor.{self._device_prefix}_unlock_{unlock_type}"

    def on_receive(self, poll, full_poll=False, force=False):
        if full_poll or not poll:
            return []
        found = []
        if not isinstance(poll, dict):
            return []
        for dp_id in self.UNLOCK_DPS:
            raw = poll.get(dp_id)
            if raw is None:
                raw = poll.get(str(dp_id))
            if raw is None:
                continue
            try:
                v = int(raw)
            except (TypeError, ValueError):
                continue
            if v == 0:
                continue
            if not force and self._last_seen.get(dp_id) == v:
                continue
            self._last_seen[dp_id] = v
            label = self.UNLOCK_LABELS.get(dp_id, f"DP{dp_id}")
            entity_id = self._build_entity_id(label, dp=dp_id)
            info = {"dp": dp_id, "user_id": v, "entity_id": entity_id, "label": label}
            self.last_unlock = info
            found.append(info)
            _LOGGER.warning("Unlock_User: %s #%s -> %s (force=%s)", label, v, entity_id, force)
        return found

class DoorLock(TuyaLocalEntity, LockEntity):
    _global_unlocking = False
    _global_last_unlock_ts = 0.0
    _global_cooldown_until = 0.0
    _global_last_unlock_key = None
    _global_last_unlock_emit_ts = 0.0
    _global_last_interior_ts = 0.0
    _instances = set()

    UNLOCK_SENSOR_SUFFIX = {
        "unlock_finger": 1,
        "unlock_fingerprint": 1,
        "unlock_password": 2,
        "unlock_guest": 3,
        "unlock_temporary": 3,
        "unlock_dynamic_password": 4,
        "unlock_dynamic": 4,
        "unlock_card": 5,
        "unlock_face": 6,
        "unlock_key": 7,
        "unlock_remote": 41,
    }

    def __init__(self, device: TuyaLocalDevice, config: TuyaEntityConfig):
        dps_map = self._init_begin(device, config)
        self._lock_state = dps_map.pop("lock_state", None)
        self._unlock_no_pwd = dps_map.pop("unlock_no_pwd", None)
        self._unlock_valid_pwd = dps_map.pop("unlock_valid_pwd", None)
        self._unlock_remote = dps_map.pop("unlock_remote", None)
        self._unlock_with_password = dps_map.pop("unlock_with_password", None)
        self._creat_pwd_guest = dps_map.pop("create_pwd_guest", None)
        if self._creat_pwd_guest is None:
            self._creat_pwd_guest = dps_map.pop("creat_pwd_guest", None)
        self._delete_pwd_guest = dps_map.pop("delete_pwd_guest", None)
        if self._delete_pwd_guest is None:
            self._delete_pwd_guest = dps_map.pop("delete_temporary_password", None)
        self._unlock_user_dps = {}
        for _dp in (1, 2, 3, 4, 5, 6, 7, 41):
            _v = dps_map.pop(f"unlock_user_{_dp}", None)
            if _v is not None:
                self._unlock_user_dps[_dp] = _v
        self._generic_lock = None
        self._generic_mode = False
        self._child_lock_mode = False
        if self._unlock_no_pwd is None and self._unlock_valid_pwd is None and self._unlock_with_password is None and self._creat_pwd_guest is None and self._delete_pwd_guest is None:
            if isinstance(dps_map, dict) and "lock" in dps_map and len(dps_map) == 1:
                self._generic_lock = dps_map.pop("lock", None)
                if self._generic_lock is not None:
                    self._generic_mode = True
                    self._child_lock_mode = True
                    self._lock_state = self._generic_lock
        self._init_end(dps_map)
        self._attr_supported_features = LockEntityFeature.OPEN
        self._attr_is_locked = True
        self._reset_task = None
        self._current_key = None
        self._member_id = 1
        self._unlocking = False
        self._last_unlock_ts = 0.0
        self._cooldown_until = 0.0
        self._tuya_serial = GUEST_SERIAL
        self._last_guest_code = None
        self._last_dp24 = None
        try:
            _lname = str(self.name).lower()
        except Exception:
            _lname = ""
        self._is_delete_entity = ("delete" in _lname or "supprim" in _lname or "effac" in _lname) or (self._delete_pwd_guest is not None and self._creat_pwd_guest is None)
        self._is_create_entity = (not self._is_delete_entity) and ("guest" in _lname or "create pwd" in _lname or "creat pwd" in _lname or "creation" in _lname or "création" in _lname or self._creat_pwd_guest is not None)
        if self._creat_pwd_guest is not None and self._delete_pwd_guest is not None:
            self._is_create_entity = False
            self._is_delete_entity = False
        _prefix = "maison"
        self._unlock_user = Unlock_User(device_prefix=_prefix)
        self._last_dps_log = None
        self._dump_done = False
        self._last_open_close = None
        self._last_unlock_emit_ts = 0.0

    def _cooldown_for_this_button(self) -> float:
        if self._is_create_entity or self._is_delete_entity:
            return GUEST_COOLDOWN_S
        return UNLOCK_COOLDOWN_S

    def _set_last_unlock_from_self(self, dp: int = 2):
        try:
            entity_id = self.entity_id
        except Exception:
            entity_id = None
        if not entity_id or "door_lock" not in str(entity_id):
            lname = str(self.name).lower()
            if "with pwd" in lname or "with_pwd" in lname:
                entity_id = "lock.maison_door_lock_with_pwd"
            else:
                entity_id = "lock.maison_door_lock_no_pwd"
        u = getattr(self, "_unlock_user", None)
        if u is not None:
            if "no_pwd" in str(entity_id):
                sensor_entity = "sensor.maison_unlock_finger"
                dp = 1
            elif "with_pwd" in str(entity_id):
                sensor_entity = "sensor.maison_unlock_password"
                dp = 2
            else:
                sensor_entity = entity_id
            u.last_unlock = {
                "dp": dp,
                "user_id": self._member_id,
                "entity_id": entity_id,
                "sensor_entity_id": sensor_entity,
                "label": self.name,
            }
            _LOGGER.warning("Unlock_User: %s -> %s (sensor %s)", self.name, entity_id, sensor_entity)
        DoorLock._refresh_all_instances()

    @classmethod
    def _refresh_all_instances(cls):
        for inst in list(cls._instances):
            _safe_write(inst)

    def _on_unlock_sensor_change(self, event):
        new_state = event.data.get("new_state")
        entity_id = str(event.data.get("entity_id") or "")
        real_prefix = _prefix_from_sensor(entity_id)
        if real_prefix:
            u_tmp = getattr(self, "_unlock_user", None)
            if u_tmp is not None:
                u_tmp._device_prefix = real_prefix
        if new_state is None or new_state.state in ("unknown", "unavailable", "", "None"):
            return
        dp = None
        for suffix, _dp in self.UNLOCK_SENSOR_SUFFIX.items():
            if entity_id.endswith(suffix) or entity_id.endswith(suffix + "_2"):
                dp = _dp
                break
        if dp is None:
            return
        try:
            v = int(float(new_state.state))
        except (TypeError, ValueError):
            return
        if v == 0:
            return
        u = getattr(self, "_unlock_user", None)
        if u is None:
            return
        found = u.on_receive({dp: v}, full_poll=False, force=True)
        for info in found:
            _safe_fire(self.hass, info)
        if found:
            DoorLock._refresh_all_instances()

    def _find_unlock_sensor_entities(self):
        try:
            all_sensors = self.hass.states.async_entity_ids("sensor")
        except Exception:
            all_sensors = []
        found = []
        prefixes = set()
        for eid in all_sensors:
            for suffix in self.UNLOCK_SENSOR_SUFFIX:
                if eid.endswith(suffix) or eid.endswith(suffix + "_2"):
                    if eid not in found:
                        found.append(eid)
                    p = _prefix_from_sensor(eid)
                    if p:
                        prefixes.add(p)
                    break
        if prefixes:
            prefix = sorted(prefixes)[0]
        else:
            prefix = "maison"
        expected = [
            f"sensor.{prefix}_unlock_finger",
            f"sensor.{prefix}_unlock_password",
            f"sensor.{prefix}_unlock_guest",
            f"sensor.{prefix}_unlock_temporary",
            f"sensor.{prefix}_unlock_dynamic_password",
            f"sensor.{prefix}_unlock_dynamic",
            f"sensor.{prefix}_unlock_card",
            f"sensor.{prefix}_unlock_face",
            f"sensor.{prefix}_unlock_key",
            f"sensor.{prefix}_unlock_remote",
        ]
        for eid in expected:
            if eid not in found:
                found.append(eid)
        return found

    def _get_all_dps(self):
        dev = getattr(self, "_device", None)
        if dev is None:
            dev = getattr(self, "device", None)
        if dev is None:
            return {}
        all_dps = {}
        try:
            cs = getattr(dev, "_cached_state", None)
            if isinstance(cs, dict) and cs:
                for k, val in cs.items():
                    try:
                        ik = int(k)
                        all_dps[ik] = val
                    except Exception:
                        continue
        except Exception:
            pass
        try:
            if hasattr(dev, "get_property"):
                for dp_id in (1, 2, 3, 4, 5, 6, 8, 41, 22):
                    try:
                        v = dev.get_property(dp_id)
                        if v is not None:
                            all_dps[dp_id] = v
                    except Exception:
                        pass
        except Exception:
            pass
        return all_dps

    def on_receive(self, poll, full_poll=False):
        try:
            super().on_receive(poll, full_poll)
        except Exception:
            pass
        if full_poll:
            return
        if not isinstance(poll, dict) or not poll:
            return
        u = getattr(self, "_unlock_user", None)
        if u is None:
            return
        unlock_poll = {}
        for dp_id in (1, 2, 3, 4, 5, 6, 41):
            if dp_id in poll:
                unlock_poll[dp_id] = poll[dp_id]
            elif str(dp_id) in poll:
                unlock_poll[dp_id] = poll[str(dp_id)]
        now_ts = time()
        # --- Cas 1 : déverrouillage par utilisateur ---
        if unlock_poll:
            cur_key = tuple(sorted(unlock_poll.items()))
            if DoorLock._global_last_unlock_key == cur_key and (now_ts - DoorLock._global_last_unlock_emit_ts) < 1.5:
                return
            DoorLock._global_last_unlock_key = cur_key
            DoorLock._global_last_unlock_emit_ts = now_ts
            DoorLock._global_last_unlock_ts = now_ts
            found = u.on_receive(unlock_poll, full_poll=False, force=True)
            if found:
                for info in found:
                    _safe_fire(self.hass, info)
                DoorLock._refresh_all_instances()
            return
        # --- Cas 2 : ouverture de l'intérieur ---
        # DP 8 = false = open, sans DP 1-6 juste avant
        # Dans ta config : true=closed, false=open
        dp8 = poll.get(8, poll.get("8", None))
        if dp8 is not None:
            is_open = (dp8 is False) or (dp8 == 0) or (str(dp8).lower() in ("false", "0", "open"))
            if is_open:
                # Si on vient d'avoir un unlock utilisateur il y a < 5 sec, c'est lui, pas l'intérieur
                if (now_ts - DoorLock._global_last_unlock_ts) < 5.0:
                    return
                # Debounce global pour les 4 instances
                if (now_ts - DoorLock._global_last_interior_ts) < 1.5:
                    return
                DoorLock._global_last_interior_ts = now_ts
                info = {"dp": 8, "user_id": 0, "entity_id": "event.maison_open_door", "label": "Interior"}
                if u is not None:
                    u.last_unlock = info
                _LOGGER.warning("Unlock_User: Interior -> event.maison_open_door")
                _safe_fire(self.hass, info)
                DoorLock._refresh_all_instances()
                return

    def _poll_device_dps(self, now=None):
        try:
            if list(DoorLock._instances)[0] is not self:
                return
        except Exception:
            pass
        dps = self._get_all_dps()
        if not isinstance(dps, dict) or not dps:
            return
        dps_str = str(sorted(dps.items(), key=lambda kv: str(kv[0])))
        if dps_str != self._last_dps_log:
            _LOGGER.warning("DoorLock DPS Porte Maison: %s", dps_str)
            self._last_dps_log = dps_str

    def _handle_device_update(self):
        try:
            self._poll_device_dps()
        except Exception:
            pass
        try:
            super()._handle_device_update()
        except Exception:
            pass

    async def async_device_updated(self):
        try:
            self._poll_device_dps()
        except Exception:
            pass

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        DoorLock._instances.add(self)
        try:
            self._unlock_user._hass = self.hass
        except Exception:
            pass
        try:
            self.async_on_remove(async_track_state_change_event(self.hass, [TEMP_CODE_ENTITY], self._handle_temp_code_changed))
        except Exception as err:
            _LOGGER.warning("DoorLock %s: track temp_code fail %s", self.name, err)
        try:
            sensors = self._find_unlock_sensor_entities()
            self.async_on_remove(async_track_state_change_event(self.hass, sensors, self._on_unlock_sensor_change))
        except Exception as err:
            _LOGGER.warning("DoorLock %s: track unlock sensors fail %s", self.name, err)
        try:
            self.async_on_remove(async_track_time_interval(self.hass, self._poll_device_dps, timedelta(seconds=1)))
            _LOGGER.warning("DoorLock %s: poll DP Porte Maison demarre", self.name)
        except Exception as err:
            _LOGGER.warning("DoorLock %s: poll DP fail %s", self.name, err)

    async def async_will_remove_from_hass(self):
        try:
            DoorLock._instances.discard(self)
        except Exception:
            pass
        await super().async_will_remove_from_hass()

    async def _handle_temp_code_changed(self, event):
        self.async_write_ha_state()

    def _get_temp_code(self) -> str | None:
        try:
            hass = getattr(self, "hass", None)
            if hass is None:
                return None
            st = hass.states.get(TEMP_CODE_ENTITY)
            if st is None or st.state in ("unknown", "unavailable", "", "None"):
                return None
            return str(st.state).strip()
        except Exception:
            return None

    def _is_temp_code_empty(self) -> bool | None:
        code = self._get_temp_code()
        if code is None:
            return None
        return code == "000000"

    @property
    def extra_state_attributes(self):
        now = time()
        remaining = max(DoorLock._global_cooldown_until - now, self._cooldown_until - now)
        if remaining < 0:
            remaining = 0
        try:
            base = super().extra_state_attributes or {}
        except Exception:
            base = {}
        temp_code = self._get_temp_code()
        u = getattr(self, "_unlock_user", None)
        return base | {
            "unlocking": self._unlocking or DoorLock._global_unlocking,
            "global_unlocking": DoorLock._global_unlocking,
            "unlock_cooldown_remaining_s": int(remaining) if remaining > 0 else 0,
            "cooldown_s": self._cooldown_for_this_button(),
            "member_id": self._member_id,
            "temp_code_valid": _is_valid_code(temp_code),
            "has_temp_code": (temp_code is not None and temp_code != "000000" and _is_valid_code(temp_code)),
            "is_create_entity": self._is_create_entity,
            "is_delete_entity": self._is_delete_entity,
            "guest_serial": GUEST_SERIAL,
            "last_unlock": u.last_unlock if u is not None else None,
        }

    @property
    def available(self) -> bool:
        if DoorLock._global_unlocking or self._unlocking:
            return False
        now = time()
        if now < DoorLock._global_cooldown_until or now < self._cooldown_until:
            return False
        if self._is_create_entity or self._is_delete_entity:
            code = self._get_temp_code()
            if code is not None and not _is_valid_code(code):
                return False
        empty = self._is_temp_code_empty()
        if empty is True and self._is_delete_entity:
            return False
        elif empty is False and self._is_create_entity:
            return False
        try:
            return super().available
        except Exception:
            return True

    def _generate_random_key(self) -> str:
        first = str(randbelow(9) + 1)
        rest = "".join(str(randbelow(10)) for _ in range(7))
        self._current_key = first + rest
        return self._current_key

    def _get_raw_code_porte(self) -> str:
        try:
            hass = getattr(self, "hass", None)
            if hass is None:
                return ""
            st = hass.states.get(CODE_PORTE_ENTITY)
            if st is None or st.state in ("unknown", "unavailable", "None"):
                return ""
            return str(st.state).strip()
        except Exception:
            return None

    def _get_manual_code(self):
        code = self._get_raw_code_porte()
        if code == "":
            return None
        if code == "000000":
            return None
        if not _is_valid_code(code):
            return None
        return code

    async def _clear_code_porte_now(self):
        try:
            hass = getattr(self, "hass", None)
            if hass is not None:
                await hass.services.async_call("input_text", "set_value", {"entity_id": CODE_PORTE_ENTITY, "value": ""}, blocking=True)
        except Exception as err:
            _LOGGER.warning("Clear code_porte fail %s", err)

    async def _clear_code_porte_after_use(self, delay: float = 2.0):
        await asyncio.sleep(delay)
        await self._clear_code_porte_now()

    def _build_dp48(self, key: str, start_ts: int, end_ts: int, usable: int = 1) -> str:
        payload = struct.pack(">B H I I H 8s", 1, self._member_id, start_ts, end_ts, usable, key.encode("ascii"))
        return b64encode(payload).decode("ascii")

    def _build_dp49(self, key: str) -> str:
        payload = struct.pack(">B H 8s H", 1, self._member_id, key.encode("ascii"), 1)
        return b64encode(payload).decode("ascii")

    def _generate_guest_code(self) -> str:
        while True:
            first = str(randbelow(9) + 1)
            rest = "".join(str(randbelow(10)) for _ in range(5))
            code = first + rest
            if code != "000000" and _is_valid_code(code):
                return code

    def _build_dp24(self, code: str, start_ts: int, end_ts: int) -> str:
        payload = struct.pack(">H H H I I 7x 6s", GUEST_SERIAL, GUEST_USER_ID, 0, start_ts, end_ts, code.encode("ascii"))
        return b64encode(payload).decode("ascii")

    def _build_dp25_delete(self) -> str:
        payload = struct.pack(">H H H", GUEST_SERIAL, GUEST_USER_ID, 0)
        return b64encode(payload).decode("ascii")

    async def _refresh_after_cooldown(self, delay: float):
        await asyncio.sleep(delay + 0.2)
        DoorLock._refresh_all_instances()

    async def _delete_guest_code(self) -> dict:
        if self._delete_pwd_guest is None:
            return {"success": False, "step": "delete_not_configured"}
        hass = getattr(self, "hass", None)
        if hass is not None:
            st = hass.states.get(TEMP_CODE_ENTITY)
            current = str(st.state).strip() if st is not None else ""
            if not _is_valid_code(current):
                return {"success": False, "step": "invalid_temp_code"}
            if current == "000000":
                return {"success": False, "step": "nothing_to_delete"}
        value_del = self._build_dp25_delete()
        try:
            await self._delete_pwd_guest.async_set_value(self._device, value_del)
            await asyncio.sleep(8)
            await self._delete_pwd_guest.async_set_value(self._device, value_del)
        except Exception as err:
            return {"success": False, "step": "delete_send_fail", "error": str(err)}
        try:
            if hass is not None:
                await hass.services.async_call("input_text", "set_value", {"entity_id": TEMP_CODE_ENTITY, "value": "000000"}, blocking=True)
        except Exception:
            pass
        self._last_guest_code = None
        self._last_dp24 = None
        self._current_key = None
        DoorLock._refresh_all_instances()
        return {"success": True, "deleted_serial": GUEST_SERIAL}

    async def _create_guest_code(self) -> dict:
        if self._creat_pwd_guest is None:
            return {"success": False, "step": "creat_pwd_guest_not_configured"}
        hass = getattr(self, "hass", None)
        now = int(time())
        if hass is not None:
            st = hass.states.get(TEMP_CODE_ENTITY)
            current = str(st.state).strip() if st is not None else ""
            if not _is_valid_code(current):
                return {"success": False, "step": "invalid_temp_code"}
            if current != "000000":
                return {"success": False, "step": "code_already_exists"}
        code = self._generate_guest_code()
        def _parse_input_datetime(entity_id, default_ts):
            if hass is None:
                return default_ts
            st = hass.states.get(entity_id)
            if st is None or st.state in ("unknown", "unavailable", "", "None"):
                return default_ts
            try:
                from datetime import datetime
                s = str(st.state).strip().replace("T", " ")
                dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
                return int(dt.timestamp())
            except Exception:
                return default_ts
        start_ts = _parse_input_datetime("input_datetime.temp_date_debut", now - 300)
        end_ts = _parse_input_datetime("input_datetime.temp_date_fin", now + 24 * 3600)
        if end_ts <= start_ts:
            end_ts = start_ts + 24 * 3600
        value24 = self._build_dp24(code, start_ts, end_ts)
        try:
            await self._creat_pwd_guest.async_set_value(self._device, value24)
            await asyncio.sleep(8)
            await self._creat_pwd_guest.async_set_value(self._device, value24)
        except Exception as err:
            return {"success": False, "step": "dp24_send_fail", "error": str(err)}
        try:
            if hass is not None:
                await hass.services.async_call("input_text", "set_value", {"entity_id": TEMP_CODE_ENTITY, "value": code}, blocking=True)
        except Exception:
            pass
        self._last_guest_code = code
        self._last_dp24 = value24
        self._current_key = code
        DoorLock._refresh_all_instances()
        return {"success": True, "start_ts": start_ts, "end_ts": end_ts, "serial": GUEST_SERIAL}

    async def _reset_after_open(self, delay: float = 1.0):
        await asyncio.sleep(delay)
        self._attr_is_locked = True
        self.async_write_ha_state()

    async def async_create_code_and_unlock(self, duration_minutes: int = 5, usable: int = 1, timeout: float = 15.0, member_id: int = None) -> dict:
        now = time()
        cooldown = self._cooldown_for_this_button()
        if DoorLock._global_unlocking:
            return {"success": False, "step": "busy_global_unlocking"}
        if now < DoorLock._global_cooldown_until:
            return {"success": False, "step": "busy_global_cooldown", "cooldown_remaining_s": int(DoorLock._global_cooldown_until - now)}
        DoorLock._global_unlocking = True
        DoorLock._global_last_unlock_ts = now
        DoorLock._global_cooldown_until = now + cooldown
        self._unlocking = True
        self._last_unlock_ts = now
        self._cooldown_until = now + cooldown
        DoorLock._refresh_all_instances()
        _failed = False
        try:
            result = await self._async_create_code_and_unlock_inner(duration_minutes, usable, timeout, member_id)
            if not result.get("success", False):
                _failed = True
                DoorLock._global_cooldown_until = 0.0
                DoorLock._global_last_unlock_ts = 0.0
                self._cooldown_until = 0.0
                self._last_unlock_ts = 0.0
            return result
        except Exception as err:
            _failed = True
            DoorLock._global_cooldown_until = 0.0
            DoorLock._global_last_unlock_ts = 0.0
            self._cooldown_until = 0.0
            self._last_unlock_ts = 0.0
            return {"success": False, "step": "exception", "error": str(err)}
        finally:
            DoorLock._global_unlocking = False
            self._unlocking = False
            DoorLock._refresh_all_instances()
            if _failed:
                DoorLock._refresh_all_instances()
            else:
                asyncio.create_task(self._refresh_after_cooldown(cooldown))

    async def _async_create_code_and_unlock_inner(self, duration_minutes: int = 5, usable: int = 1, timeout: float = 15.0, member_id: int = None) -> dict:
        try:
            _lname = str(self.name).lower()
        except Exception:
            _lname = ""
        is_delete = ("delete" in _lname or "supprim" in _lname or "effac" in _lname)
        if self._delete_pwd_guest is not None and self._creat_pwd_guest is None:
            is_delete = True
        if is_delete:
            return await self._delete_guest_code()
        is_guest = ("guest" in _lname or "create pwd" in _lname or "creat pwd" in _lname or "creation" in _lname or "création" in _lname)
        if not is_guest and self._creat_pwd_guest is not None and self._unlock_no_pwd is None and self._unlock_valid_pwd is None:
            is_guest = True
        if is_guest:
            return await self._create_guest_code()
        if self._child_lock_mode:
            try:
                await self._lock_state.async_set_value(self._device, False)
            except Exception as err:
                return {"success": False, "step": "child_lock_unlock_fail", "error": str(err)}
            self._attr_is_locked = False
            self._set_last_unlock_from_self(dp=1)
            self.async_write_ha_state()
            return {"success": True, "child_lock": True}
        is_with_pwd = "with pwd" in self.name.lower()
        if is_with_pwd:
            try:
                raw = self._get_raw_code_porte()
                if raw == "":
                    return {"success": False, "step": "no_manual_code"}
                if not _is_valid_code(raw):
                    await self._clear_code_porte_now()
                    return {"success": False, "step": "invalid_code_cleared"}
                manual = raw
                if self._unlock_with_password is None:
                    return {"success": False, "step": "unlock_with_password_not_configured"}
                pwd_b64 = b64encode(manual.encode("ascii")).decode("ascii")
                await self._unlock_with_password.async_set_value(self._device, pwd_b64)
                await asyncio.sleep(1.0)
                self._attr_is_locked = False
                self._set_last_unlock_from_self(dp=2)
                self.async_write_ha_state()
                asyncio.create_task(self._clear_code_porte_after_use(delay=2.0))
                if self._reset_task is None or self._reset_task.done():
                    self._reset_task = asyncio.create_task(self._reset_after_open(delay=1.0))
                return {"success": True, "code_porte_cleared": True}
            except Exception as err:
                return {"success": False, "step": "unlock_with_password_fail", "error": str(err)}
        try:
            if member_id is not None:
                self._member_id = member_id
            now2 = int(time())
            start_ts = now2
            end_ts = now2 + int(duration_minutes * 60)
            key = self._generate_random_key()
            current_member = self._member_id
            value48 = self._build_dp48(key, start_ts, end_ts, usable)
            await self._unlock_no_pwd.async_set_value(self._device, value48)
            await asyncio.sleep(5.0)
            value49 = self._build_dp49(key)
            await self._unlock_valid_pwd.async_set_value(self._device, value49)
            self._attr_is_locked = False
            self._set_last_unlock_from_self(dp=1)
            self.async_write_ha_state()
            next_member = current_member + 1
            if next_member > 100:
                next_member = 1
            self._member_id = next_member
            if self._reset_task is None or self._reset_task.done():
                self._reset_task = asyncio.create_task(self._reset_after_open(delay=1.0))
            return {"success": True, "member_id": current_member, "start_ts": start_ts, "end_ts": end_ts}
        except Exception as err:
            return {"success": False, "step": "unlock_fail", "error": str(err)}

    async def async_delete_guest_code(self) -> dict:
        return await self._delete_guest_code()

    @property
    def is_locked(self) -> bool | None:
        return self._attr_is_locked

    async def async_lock(self, **kwargs):
        if self._child_lock_mode:
            try:
                await self._lock_state.async_set_value(self._device, True)
            except Exception:
                pass
            self._attr_is_locked = True
            self.async_write_ha_state()
            return
        self._attr_is_locked = True
        self.async_write_ha_state()

    async def async_unlock(self, **kwargs):
        result = await self.async_create_code_and_unlock(duration_minutes=5, usable=1)
        return result

    async def async_open(self, **kwargs):
        await self.async_unlock(**kwargs)

RemoteLockNoPwd = DoorLock