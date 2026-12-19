"""
Setup for different kinds of Tuya lock devices
lock.py = TuyaLocalLock d'origine + Factory
"""
import logging
from base64 import b64encode
from secrets import randbelow
from time import time

from homeassistant.components.lock import LockEntity, LockEntityFeature

from .device import TuyaLocalDevice
from .entity import TuyaLocalEntity
from .helpers.config import async_tuya_setup_platform
from .helpers.device_config import TuyaEntityConfig

_LOGGER = logging.getLogger(__name__)

CODE_LOCK = 0x00
CODE_UNLOCK = 0x01
CODE_SRC_UNKNOWN = 0x0000
CODE_SRC_APP = 0x0001
CODE_SRC_VOICE = 0x0002

# Anti-double : si HA appelle setup 2 fois, on ne recree pas
_CREATED_LOCKS = set()

# Import DoorLock depuis l'autre fichier, sans circularité
try:
    from .door_lock import DoorLock
    _LOGGER.info("lock.py: DoorLock importé OK")
except Exception as e:
    DoorLock = None
    _LOGGER.error("lock.py: DoorLock non importé: %s", e)

DOORLOCK_NAMES = (
    "door lock no pwd",
    "door lock with pwd",
    "create pwd guest",
    "delete pwd guest",
    "creat pwd guest",
)

def _is_doorlock_config(device, config):
    try:
        name = str(getattr(config, "name", "") or "").lower()
        config_id = str(getattr(config, "config_id", "") or "").lower()
        for n in DOORLOCK_NAMES:
            if n in name or n in config_id:
                return True
        if "porte" in name or "maison" in name:
            return False
    except Exception:
        pass
    return False

def LockFactory(device: TuyaLocalDevice, config: TuyaEntityConfig):
    try:
        dev_id = getattr(device, "id", None) or getattr(device, "device_id", None) or str(device)
        cfg_name = str(getattr(config, "name", "") or "").lower()
        key = (str(dev_id), cfg_name)
    except Exception:
        key = None
    if key is not None:
        if key in _CREATED_LOCKS:
            _LOGGER.warning("lock.py: doublon ignoré pour %s", cfg_name)
            return None
        _CREATED_LOCKS.add(key)

    if DoorLock is not None and _is_doorlock_config(device, config):
        _LOGGER.info("lock.py: utilisation DoorLock pour %s", getattr(config, "name", "?"))
        return DoorLock(device, config)
    _LOGGER.info("lock.py: utilisation TuyaLocalLock pour %s", getattr(config, "name", "?"))
    return TuyaLocalLock(device, config)

async def async_setup_entry(hass, config_entry, async_add_entities):
    config = {**config_entry.data, **config_entry.options}
    await async_tuya_setup_platform(
        hass,
        async_add_entities,
        config,
        "lock",
        LockFactory,
    )

class TuyaLocalLock(TuyaLocalEntity, LockEntity):
    """Representation of a Tuya Wi-Fi connected lock - class d'origine."""

    def __init__(self, device: TuyaLocalDevice, config: TuyaEntityConfig):
        super().__init__()
        dps_map = self._init_begin(device, config)
        self._lock_dp = dps_map.pop("lock", None)
        self._lock_state_dp = dps_map.pop("lock_state", None)
        self._open_dp = dps_map.pop("open", None)
        self._unlock_fp_dp = dps_map.pop("unlock_fingerprint", None)
        self._unlock_pw_dp = dps_map.pop("unlock_password", None)
        self._unlock_tmppw_dp = dps_map.pop("unlock_temp_pwd", None)
        self._unlock_dynpw_dp = dps_map.pop("unlock_dynamic_pwd", None)
        self._unlock_offlinepw_dp = dps_map.pop("unlock_offline_pwd", None)
        self._unlock_card_dp = dps_map.pop("unlock_card", None)
        self._unlock_app_dp = dps_map.pop("unlock_app", None)
        self._unlock_key_dp = dps_map.pop("unlock_key", None)
        self._unlock_ble_dp = dps_map.pop("unlock_ble", None)
        self._unlock_voice_dp = dps_map.pop("unlock_voice", None)
        self._unlock_face_dp = dps_map.pop("unlock_face", None)
        self._unlock_multi_dp = dps_map.pop("unlock_multi", None)
        self._unlock_ibeacon_dp = dps_map.pop("unlock_ibeacon", None)
        self._req_unlock_dp = dps_map.pop("request_unlock", None)
        self._approve_unlock_dp = dps_map.pop("approve_unlock", None)
        self._code_unlock_dp = dps_map.pop("code_unlock", None)
        self._set_code_dp = dps_map.pop("set_unlock_code", None)
        self._req_intercom_dp = dps_map.pop("request_intercom", None)
        self._approve_intercom_dp = dps_map.pop("approve_intercom", None)
        self._jam_dp = dps_map.pop("jammed", None)
        self._init_end(dps_map)
        if self._open_dp and not self._open_dp.readonly:
            self._attr_supported_features = LockEntityFeature.OPEN

    @property
    def is_locked(self):
        lock = None
        if self._lock_state_dp:
            lock = self._lock_state_dp.get_value(self._device)
        if lock is None and self._lock_dp:
            lock = self._lock_dp.get_value(self._device)
        if lock is None:
            for d in (
                self._unlock_card_dp,
                self._unlock_dynpw_dp,
                self._unlock_fp_dp,
                self._unlock_offlinepw_dp,
                self._unlock_pw_dp,
                self._unlock_tmppw_dp,
                self._unlock_app_dp,
                self._unlock_key_dp,
                self._unlock_ble_dp,
                self._unlock_voice_dp,
                self._unlock_face_dp,
                self._unlock_multi_dp,
                self._unlock_ibeacon_dp,
            ):
                if d:
                    if d.get_value(self._device):
                        lock = False
                    elif lock is None:
                        lock = True
        return lock

    @property
    def is_open(self):
        if self._open_dp:
            return self._open_dp.get_value(self._device)

    @property
    def is_jammed(self):
        if self._jam_dp:
            return self._jam_dp.get_value(self._device)

    @property
    def code_format(self):
        if self._code_unlock_dp and not self._set_code_dp:
            return r".{8}"
        return None

    def unlocker_id(self, dp, how):
        if dp:
            unlock = dp.get_value(self._device)
            if unlock:
                if unlock is True:
                    return f"{how}"
                else:
                    return f"{how} #{unlock}"

    @property
    def changed_by(self):
        for dp, desc in {
            self._unlock_app_dp: "App",
            self._unlock_ble_dp: "Bluetooth",
            self._unlock_card_dp: "Card",
            self._unlock_dynpw_dp: "Dynamic Password",
            self._unlock_fp_dp: "Finger",
            self._unlock_key_dp: "Key",
            self._unlock_offlinepw_dp: "Offline Password",
            self._unlock_pw_dp: "Password",
            self._unlock_tmppw_dp: "Temporary Password",
            self._unlock_voice_dp: "Voice",
            self._unlock_face_dp: "Face",
            self._unlock_multi_dp: "Multifactor",
            self._unlock_ibeacon_dp: "iBeacon",
        }.items():
            by = self.unlocker_id(dp, desc)
            if by:
                if not dp.persist:
                    self._device._cached_state.pop(dp.id, None)
                return by

    async def async_lock(self, **kwargs):
        if self._lock_dp and not self._lock_dp.readonly:
            await self._lock_dp.async_set_value(self._device, True)
        elif self._code_unlock_dp and self._set_code_dp:
            code = "%08d" % randbelow(100000000)
            setting = self.build_code_set_msg(code)
            msg = self.build_code_unlock_msg(CODE_LOCK, member_id=7, code=code, source=CODE_SRC_UNKNOWN)
            await self._device.async_set_properties({self._set_code_dp.id: setting, self._code_unlock_dp.id: msg})
        elif self._code_unlock_dp:
            code = kwargs.get("code")
            if not code:
                raise ValueError("Code required to lock")
            msg = self.build_code_unlock_msg(CODE_LOCK, member_id=1, code=code, source=CODE_SRC_UNKNOWN)
            await self._code_unlock_dp.async_set_value(self._device, msg)
        else:
            raise NotImplementedError()

    async def async_unlock(self, **kwargs):
        if self._lock_dp and not self._lock_dp.readonly:
            await self._lock_dp.async_set_value(self._device, False)
        elif self._code_unlock_dp and self._set_code_dp:
            code = "%08d" % randbelow(100000000)
            setting = self.build_code_set_msg(code)
            msg = self.build_code_unlock_msg(CODE_UNLOCK, member_id=7, code=code, source=CODE_SRC_UNKNOWN)
            await self._device.async_set_properties({self._set_code_dp.id: setting, self._code_unlock_dp.id: msg})
        elif self._code_unlock_dp:
            code = kwargs.get("code")
            if not code:
                raise ValueError("Code required to unlock")
            msg = self.build_code_unlock_msg(CODE_UNLOCK, member_id=1, code=code, source=CODE_SRC_UNKNOWN)
            await self._code_unlock_dp.async_set_value(self._device, msg)
        elif self._approve_unlock_dp:
            if self._req_unlock_dp and not self._req_unlock_dp.get_value(self._device):
                raise TimeoutError()
            await self._approve_unlock_dp.async_set_value(self._device, True)
        elif self._approve_intercom_dp:
            if self._req_intercom_dp and not self._req_intercom_dp.get_value(self._device):
                raise TimeoutError()
            await self._approve_intercom_dp.async_set_value(self._device, True)
        else:
            raise NotImplementedError()

    async def async_open(self, **kwargs):
        if self._open_dp:
            await self._open_dp.async_set_value(self._device, True)

    def build_code_unlock_msg(self, action, member_id, code, source=CODE_SRC_UNKNOWN):
        if len(code) != 8 or not code.isascii():
            raise ValueError("Code must be 8 ASCII characters")
        msg = bytearray()
        msg.append(action)
        msg += member_id.to_bytes(2, "big")
        msg += code.encode("ascii")
        return b64encode(msg).decode("utf-8")

    def build_code_set_msg(self, code):
        if len(code) != 8 or not code.isascii():
            raise ValueError("Code must be 8 ASCII characters")
        validity = int(time())
        msg = bytearray()
        msg += (7).to_bytes(3, "big")
        msg += (validity - 300).to_bytes(4, "big")
        msg += (validity + 300).to_bytes(4, "big")
        msg += (1).to_bytes(2, "big")
        msg += code.encode("ascii")
        return b64encode(msg).decode("utf-8")