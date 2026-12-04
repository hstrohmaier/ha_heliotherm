from __future__ import annotations

import asyncio
from datetime import timedelta
import threading
from typing import Any, Callable, Dict, Iterable, Tuple, Optional


from pymodbus.client import ModbusTcpClient

from pymodbus.exceptions import ConnectionException

import voluptuous as vol

from homeassistant.helpers.entity import Entity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    CONF_SCAN_INTERVAL,
    # CONF_DEVICE,
    Platform,
)
from homeassistant.core import HomeAssistant, callback
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.event import async_track_time_interval

from .webmi_version import detect_firmware_version

from . import const
from .const import (
    DEFAULT_NAME,
    DEFAULT_PORT,
    DEFAULT_HOSTID,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    CONF_HOSTID,
    CONF_FIRMWARE,
    get_entity_switch,
    get_entity_type,
    get_entity_select,
    get_entity_factor,
    get_entity_max,
    get_entity_min,
    get_entity_reg,
    get_entity_props,
    get_entity_ha,
    is_entity_readonly,
    is_entity_switch,
    is_entity_select,
    is_entity_climate,
)


import sys
import logging

thismodule = sys.modules[__name__]
_LOGGER = logging.getLogger(__name__)
_LOGGER.setLevel(logging.INFO)
_LOGGER.info(f"{thismodule} loaded.")

PLATFORMS = [
    Platform.BINARY_SENSOR,  # BINARYSENSOR_TYPES (r/o)
    Platform.SENSOR,  # SENSOR_TYPES (r/o)
    Platform.SELECT,  # SELECT_TYPES (r/w)
    Platform.SWITCH,  # BINARY_TYPES (r/w)
    Platform.CLIMATE,  # CLIMATE_TYPES (r/w)
    Platform.NUMBER,  # NUMBER_TYPES (r/w)
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up a modbus connection."""
    _LOGGER.info(f"Setup Entry: {entry}")
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    hass.data.setdefault(DOMAIN, {})

    host = entry.options.get(CONF_HOST, entry.data.get(CONF_HOST))
    name = entry.data.get(CONF_NAME)
    port = entry.options.get(CONF_PORT, entry.data.get(CONF_PORT, DEFAULT_PORT))
    scan_interval = entry.options.get(
        CONF_SCAN_INTERVAL, entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    )
    try:
        scan_interval = int(scan_interval)
    except (TypeError, ValueError):
        scan_interval = DEFAULT_SCAN_INTERVAL

    if scan_interval < 5:
        scan_interval = DEFAULT_SCAN_INTERVAL

    hostid = entry.options.get(CONF_HOSTID, entry.data.get(CONF_HOSTID, DEFAULT_HOSTID))
    try:
        hostid = int(hostid)
    except (TypeError, ValueError):
        hostid = DEFAULT_HOSTID

    _LOGGER.info("Setup %s.%s", DOMAIN, name)

    hub = MyModbusHub(hass, name, host, port, scan_interval, hostid)

    version = await hub.detect_firmware_version()
    if not version:
        version = entry.options.get(CONF_FIRMWARE, None)

    _LOGGER.info(f"Firmware-Version: {version}")

    const.init(version)

    hass.data[DOMAIN][name] = {"hub": hub}

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    """Unload modbus entry."""
    unload_ok = all(
        await asyncio.gather(
            *[
                hass.config_entries.async_forward_entry_unload(entry, component)
                for component in PLATFORMS
            ]
        )
    )
    if not unload_ok:
        return False

    name = entry.data[CONF_NAME]
    hass.data[DOMAIN].pop(name, None)
    return True


class MyModbusHub:
    """Thread safe wrapper class for pymodbus."""

    def __init__(
        self,
        hass: HomeAssistant,
        name,
        host,
        port,
        scan_interval,
        hostid,
    ):
        """Initialize the Modbus hub."""
        self._hass = hass
        self._client = ModbusTcpClient(host=host, port=port, timeout=3, retries=3)
        self._lock = threading.Lock()
        self._name = name
        self._scan_interval = timedelta(seconds=scan_interval)
        self._hostid = hostid
        self._unsub_interval_method = None
        self._sensors = []
        self._read_result_listeners: set[Callable[[bool], None]] = set()
        self.data: Dict[str, Any] = {}

    @callback
    def async_subscribe_read_result(
        self, listener: Callable[[bool], None]
    ) -> Callable[[], None]:
        """Subscribe to completed read cycles without affecting polling."""
        self._read_result_listeners.add(listener)
        return lambda: self._read_result_listeners.discard(listener)

    @callback
    def _async_report_read_result(self, successful: bool) -> None:
        for listener in tuple(self._read_result_listeners):
            try:
                listener(successful)
            except Exception:
                _LOGGER.exception("Could not report Modbus read result")

    @callback
    def async_add_my_modbus_sensor(self, update_callback):
        """Listen for data updates."""
        # This is the first sensor, set up interval.
        if not self._sensors:
            # DO NOT open connection here anymore: self.connect()
            self._unsub_interval_method = async_track_time_interval(
                self._hass, self.async_refresh_modbus_data, self._scan_interval
            )

        self._sensors.append(update_callback)

    @callback
    def async_remove_my_modbus_sensor(self, update_callback):
        """Remove data update."""
        self._sensors.remove(update_callback)

        if not self._sensors:
            # """stop the interval timer upon removal of last sensor"""
            self._unsub_interval_method()
            self._unsub_interval_method = None
            self.close()

    async def detect_firmware_version(self) -> str | None:
        return await detect_firmware_version(self._hass, self._client.comm_params.host)

    def _do_read_cycle(self) -> bool:
        """Connect, read all registers, close. Runs in executor under self._lock."""
        with self._lock:
            if not self._client.connect():
                _LOGGER.warning("Modbus connect failed")
                return False
            try:
                return self.read_modbus_registers()
            finally:
                self._client.close()

    async def async_refresh_modbus_data(self, _now: Optional[int] = None) -> None:
        """Time to update."""
        if not self._sensors:
            return

        try:
            update_result = await self._hass.async_add_executor_job(self._do_read_cycle)
        except Exception:
            self._async_report_read_result(False)
            raise

        self._async_report_read_result(bool(update_result))

        if update_result:
            for update_callback in self._sensors:
                update_callback()


    @property
    def name(self):
        """Return the name of this hub."""
        return self._name

    def close(self):
        """Disconnect client."""
        with self._lock:
            self._client.close()

    def connect(self):
        """Connect client."""
        with self._lock:
            self._client.connect()

    # ---- Helper ----------------------------------------------------------

    # ---- Switches ----------------------------------------------------------
    def _encode_switch(self, v: Any) -> int:
        if isinstance(v, str):
            v = v.strip().lower()
            return 0 if v in {"off", "aus", "false", "0", "nein", "no"} else 1
        else:
            return 1 if bool(v) else 0

    def _decode_switch(self, props: Dict[str, Any], raw: int) -> str:
        """
        SWITCH-Mapping -> 'off'/'on'.
        Erlaubt {"off": 0}  oder {"off": 0, "on": 1}.
        """
        m: Dict[str, int] = get_entity_switch(props) or {}
        off_v = m.get("off", 0)
        return "off" if raw == off_v else "on"

    # ---- Numerische Werte ----------------------------------------------------------
    def _encode_numeric(
        self, value: float, faktor: float, min_v: float | None, max_v: float | None
    ) -> int:
        """
        Skaliert den Wert mit FAKTOR und gibt eine ganzzahlige Registerdarstellung zurück.
        Begrenzung erfolgt auf MIN und MAX (ebenfalls skaliert).
        """
        if min_v is not None and value < min_v:
            raise ValueError("VALUE darf nicht < MIN sein.")
        if max_v is not None and value > max_v:
            raise ValueError("VALUE darf nicht > MAX sein.")
        if faktor == 0:
            raise ValueError("FAKTOR darf nicht 0 sein.")

        return round(value / faktor)

    def _decode_numeric(self, props: Dict[str, Any], raw: int) -> float:
        """Rohwert -> physikalischer Wert mittels FAKTOR (raw * faktor)."""
        # Sentinel für 'ungültig': -500
        if raw == -500:
            return None
        faktor = get_entity_factor(props) or 1.0
        value = raw * faktor
        return float(value)

    def _decode_climate(self, props: Dict[str, Any], raw: int) -> dict:
        value = self._decode_numeric(props, raw)
        min_value = get_entity_min(props)
        max_value = get_entity_max(props)

        return {
            "temperature": value,
            "target_temp_low": min_value,
            "target_temp_high": max_value,
        }

    # ---- Select Werte ----------------------------------------------------------
    def _encode_select(self, props: Dict[str, Any], value: Any) -> int:
        """Ermittle den zu schreibenden Integer aus VALUES-Mapping (Label oder Index erlaubt)."""
        values = props["VALUES"]
        # label -> index
        if isinstance(value, str):
            inv = {str(v): k for k, v in values.items() if k != "default"}
            if value in inv:
                return int(inv[value])
            # tolerant gegen unterschiedliche Groß-/Kleinschreibung
            for k, v in inv.items():
                if k.lower() == value.lower():
                    return int(v)
            raise ValueError(
                f"Unbekannte Option '{value}'. Zulässig: {list(inv.keys())}"
            )
        # index (int) direkt
        try:
            iv = int(value)
        except Exception as e:
            raise ValueError(f"Ungültiger Select-Wert: {value!r}") from e
        if iv not in {k for k in values.keys() if isinstance(k, int)}:
            raise ValueError(
                f"Index {iv} nicht in VALUES: {sorted(k for k in values.keys() if isinstance(k, int))}"
            )
        return iv

    def _decode_select(self, props: Dict[str, Any], raw: int) -> str | None:
        """
        Invertiere VALUES (Index->Text) zu Text
        Unbekannte Indizes -> None.
        """
        values: Dict[Any, Any] = get_entity_select(props) or {}
        return values.get(raw, f"Ungültiger Wert: {raw}")

    # ***************************************** SCHREIBEN **************************************************************

    async def write_entity_value(self, entity_key: str, value: Any) -> None:
        """
        Generisches Schreiben für alle beschreibbaren Entitäten.
        - SWITCH: akzeptiert bool / 'on'/'off'/0/1
        - SELECT (VALUES): akzeptiert Label (String) oder Index (int)
        - NUMBER/CLIMATE: beachtet FAKTOR, MIN/MAX
        - UINT32: wird Big-Endian in zwei Registern geschrieben (REG, REG+1)
        - HA (Hand-Aktiv): falls vorhanden und activate_hand=True -> 1 schreiben
        """

        _LOGGER.info(f"Schreibe Entität {entity_key} -> {value}")
        print(f"write_entity_value: {entity_key} -> {value}")

        # Props finden
        props = get_entity_props(entity_key)
        if not props:
            raise ValueError(
                f"Ungültige Entität {entity_key}. Definition in const.ENTITIES_DICT nicht gefunden."
            )
        if is_entity_readonly(props):
            raise PermissionError(f"Register {entity_key} ist read-only.")

        reg, dt = get_entity_reg(props)
        if reg is None or dt is None:
            raise ValueError(f"Fehlende Registerdefinition für {entity_key}.")

        # 1) Wert in Roh-Registerwert(e) umwandeln
        reg_words: Tuple[int, ...] | list[int]

        if is_entity_switch(props):
            raw = self._encode_switch(value)
        elif is_entity_select(props):
            raw = self._encode_select(props, value)
        elif is_entity_climate(props):
            raw = self._encode_numeric(
                float(value["temperature"]),
                get_entity_factor(props),
                get_entity_min(props),
                get_entity_max(props),
            )
        else:
            # numerisch
            raw = self._encode_numeric(
                float(value),
                get_entity_factor(props),
                get_entity_min(props),
                get_entity_max(props),
            )

        if dt == ModbusTcpClient.DATATYPE.BITS:
            reg_words = (bool(raw),)
        else:
            reg_words = self._client.convert_to_registers(value=raw, data_type=dt)

        # 2) Schreiben (run blocking modbus in executor)
        await self._hass.async_add_executor_job(self._write_modbus_registers, reg, reg_words, dt)

        # 3) Hand-Aktiv setzen
        entity_ha = get_entity_ha(props)
        if entity_ha:
            props_ha = get_entity_props(entity_ha)
            reg_ha, dt_ha = get_entity_reg(props_ha)
            value_ha = 1
            _LOGGER.info(f"Schreibe Hand-Aktiv in {entity_ha} -> {value_ha}")
            if reg_ha and (dt_ha == ModbusTcpClient.DATATYPE.UINT16):
                await self._hass.async_add_executor_job(self._write_modbus_registers, reg_ha, (value_ha,), dt_ha)
            else:
                raise ValueError(f"Fehlende/fehlerhafte Registerdefinition für {entity_ha}.")

        # Kein sofortiger Re-Read hier: Entities setzen ihren Wert bereits
        # optimistisch selbst (siehe z. B. climate.py/number.py/switch.py).
        # Ein Read direkt nach dem Write kann den Wert lesen, bevor das Gerät
        # ihn intern übernommen hat, und würde die Entity dadurch kurzzeitig
        # auf den alten Wert zurückspringen lassen (vgl. ha_comfoconnectpro#23).
        # Der reguläre, periodische Poll gleicht den tatsächlichen
        # Gerätezustand ohnehin zeitnah ab.
        _LOGGER.info("Schreibvorgang abgeschlossen.")

    async def setter_function_callback(self, entity: Entity, option):
        await self.write_entity_value(entity.entity_description.key, option)

    # ***************************************** LESEN **************************************************************

    def read_entity_value(
        self, buf: list[int | bool], idx: int, dt: ModbusTcpClient.DATATYPE
    ):
        if buf:
            if dt == ModbusTcpClient.DATATYPE.BITS:
                dtlen = 1
            else:
                dtlen = dt.value[1]
            buflen = len(buf)
            out_of_bounds = (idx < 0) or (idx + dtlen > buflen)
            if out_of_bounds:
                raise ValueError(
                    f"Puffer hat nur {buflen} Elemente und ist damit zu klein zum Lesen von {dtlen} Elementen ab Index {idx}!!"
                )
            else:
                if dt == ModbusTcpClient.DATATYPE.BITS:
                    return buf[idx]
                else:
                    return self._client.convert_from_registers(
                        registers=buf[idx : idx + dtlen], data_type=dt
                    )
        else:
            raise ValueError(
                "Puffer hat keine Elemente. Fehler in Definition const.ENTITIES_DICT!!"
            )

    def _validate_modbus_response(self, response, reg_type_name: str, attr_name: str) -> bool:
        """Validate a modbus response object. Returns False and logs error on failure."""
        if response is None:
            _LOGGER.error(f"Fehler beim Lesen der {reg_type_name}: keine Antwort (None).")
            return False
        if not hasattr(response, attr_name):
            _LOGGER.error(f"Fehler beim Lesen der {reg_type_name}: ungültige Antwortstruktur.")
            return False
        if not getattr(response, attr_name):
            _LOGGER.error(f"Fehler beim Lesen der {reg_type_name}: leere Antwort.")
            return False
        return True

    def read_modbus_registers(self):
        """Read from modbus registers. Caller must hold self._lock."""

        if const.C_MAX_INPUT_REGISTER >= const.C_MIN_INPUT_REGISTER:
            _LOGGER.debug(
                f"Lese Input-Register {const.C_MIN_INPUT_REGISTER} bis {const.C_MAX_INPUT_REGISTER}..."
            )
            modbusdata_input = self._client.read_input_registers(
                address=const.C_MIN_INPUT_REGISTER,
                count=const.C_MAX_INPUT_REGISTER - const.C_MIN_INPUT_REGISTER + 1,
                device_id=self._hostid,
            )
            if not self._validate_modbus_response(modbusdata_input, "Input-Register", "registers"):
                return False
            _LOGGER.debug(
                f"{len(modbusdata_input.registers)} Input-Register: {modbusdata_input.registers}"
            )
            input_regs = modbusdata_input.registers
        else:
            _LOGGER.debug("Keine Input-Register definiert.")
            input_regs = None

        if const.C_MAX_HOLDING_REGISTER >= const.C_MIN_HOLDING_REGISTER:
            _LOGGER.debug(
                f"Lese Holding-Register {const.C_MIN_HOLDING_REGISTER} bis {const.C_MAX_HOLDING_REGISTER}..."
            )
            modbusdata_holding = self._client.read_holding_registers(
                address=const.C_MIN_HOLDING_REGISTER,
                count=const.C_MAX_HOLDING_REGISTER - const.C_MIN_HOLDING_REGISTER + 1,
                device_id=self._hostid,
            )
            if not self._validate_modbus_response(modbusdata_holding, "Holding-Register", "registers"):
                return False
            _LOGGER.debug(
                f"{len(modbusdata_holding.registers)} Holding-Register: {modbusdata_holding.registers}"
            )
            holding_regs = modbusdata_holding.registers
        else:
            _LOGGER.debug("Keine Holding-Register definiert.")
            holding_regs = None

        if const.C_MAX_COILS >= const.C_MIN_COILS:
            _LOGGER.debug(f"Lese Coils {const.C_MIN_COILS} bis {const.C_MAX_COILS}...")
            modbusdata_coils = self._client.read_coils(
                address=const.C_MIN_COILS,
                count=const.C_MAX_COILS - const.C_MIN_COILS + 1,
                device_id=self._hostid,
            )
            if not self._validate_modbus_response(modbusdata_coils, "Coils", "bits"):
                return False
            _LOGGER.debug(
                f"{len(modbusdata_coils.bits)} Coils: {modbusdata_coils.bits}"
            )
            coils = modbusdata_coils.bits
        else:
            _LOGGER.debug("Keine Coils definiert.")
            coils = None

        if const.C_MAX_DISCRETE_INPUTS >= const.C_MIN_DISCRETE_INPUTS:
            _LOGGER.debug(
                f"Lese Discrete Inputs {const.C_MIN_DISCRETE_INPUTS} bis {const.C_MAX_DISCRETE_INPUTS} ..."
            )
            modbusdata_discrete = self._client.read_discrete_inputs(
                address=const.C_MIN_DISCRETE_INPUTS,
                count=const.C_MAX_DISCRETE_INPUTS - const.C_MIN_DISCRETE_INPUTS + 1,
                device_id=self._hostid,
            )
            if not self._validate_modbus_response(modbusdata_discrete, "Discrete Inputs", "bits"):
                return False
            _LOGGER.debug(
                f"{len(modbusdata_discrete.bits)} Discrete Inputs: {modbusdata_discrete.bits}"
            )
            discrete = modbusdata_discrete.bits
        else:
            _LOGGER.debug("Keine Discrete Inputs definiert.")
            discrete = None

        for entity_key, props in const.ENTITIES_DICT.items():
            reg_type = get_entity_type(props)
            reg, dt = get_entity_reg(props)
            if reg is None:
                continue  # defensiv
            _LOGGER.debug(f"Lese Entität '{entity_key}'.")
            match reg_type:
                case const.C_REG_TYPE_COILS:
                    raw = self.read_entity_value(coils, reg - const.C_MIN_COILS, dt)
                case const.C_REG_TYPE_DISCRETE_INPUTS:
                    raw = self.read_entity_value(
                        discrete, reg - const.C_MIN_DISCRETE_INPUTS, dt
                    )
                case const.C_REG_TYPE_INPUT_REGISTERS:
                    raw = self.read_entity_value(
                        input_regs, reg - const.C_MIN_INPUT_REGISTER, dt
                    )
                case const.C_REG_TYPE_HOLDING_REGISTERS:
                    raw = self.read_entity_value(
                        holding_regs, reg - const.C_MIN_HOLDING_REGISTER, dt
                    )

            if is_entity_switch(props):
                value = self._decode_switch(props, raw)
            elif is_entity_select(props):
                value = self._decode_select(props, raw)
            elif is_entity_climate(props):
                if is_entity_readonly(props):
                    value = self._decode_numeric(props, raw)
                else:
                    value = self._decode_climate(props, raw)
            else:
                value = self._decode_numeric(props, raw)

            _LOGGER.debug(f"Value: '{value}'")
            self.data[entity_key] = value

        _LOGGER.info("Lesen der Register erfolgreich abgeschlossen.")
        return True

    # ***************************************** SCHREIBEN **************************************************************

    def _write_modbus_registers(
        self, base_reg: int, reg_values: Iterable[int], dt: ModbusTcpClient.DATATYPE
    ):
        """
        Schreibt eine Sequenz 16-bit Registerwerte ab base_reg.

        Mit int(word) & 0xFFFF: sicherstellen, dass der Wert in den gültigen Bereich passt.
        Beispiel: 70000 & 0xFFFF → 4464
                  -1 & 0xFFFF → 65535
        """
        _LOGGER.info(f"Schreibzugriff auf Register {base_reg}: {reg_values}")

        with self._lock:
            if not self._client.connect():
                _LOGGER.warning("Modbus connect failed")
                return

            try:
                for offset, word in enumerate(reg_values):
                    if dt == ModbusTcpClient.DATATYPE.BITS:
                        response = self._client.write_coil(
                            address=base_reg + offset,
                            value=bool(word),
                            device_id=self._hostid,
                        )
                    else:
                        response = self._client.write_register(
                            address=base_reg + offset,
                            value=int(word) & 0xFFFF,
                            device_id=self._hostid,
                        )
                    if hasattr(response, "isError") and response.isError():
                        _LOGGER.error(
                            "Fehler beim Schreiben von Register %s: %s",
                            base_reg + offset,
                            response,
                        )
            finally:
                self._client.close()
