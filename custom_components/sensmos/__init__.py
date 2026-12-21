"""Sensmos — integracja noda ESP32 z Home Assistant."""
from __future__ import annotations

import hashlib
import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, device_registry as dr, translation
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.storage import Store

from .api import SensmosApi, SensmosApiError, SensmosAuthError
from .cloud import CloudAuthError, CloudConnectError, CloudSendError, SensmosCloud
from .const import (
    CLOUD_PLATFORMS,
    CONF_HOST,
    CONF_KEY,
    CONF_MODE,
    CONF_PIN,
    DATA_PLATFORMS,
    DOMAIN,
    EVENT_DEVICE_MESSAGE,
    EVENT_DEVICE_MESSAGE_STATE,
    MODE_CLOUD,
    MODE_DATA,
    OPT_FEEDS,
    OPT_WEBHOOK,
    PLATFORMS,
    SERVICE_MESSENGER_SEND,
    telemetry_key,
)
from .coordinator import GatewayCoordinator, SensmosCoordinator
from .direct import SensmosDirect
from .feeder import Feeder
from .get import SensmosGet
from .ldev import account_device_info, account_key, msg_signal
from .webhook import async_remove_node_webhook, async_setup_node_webhook

_LOGGER = logging.getLogger(__name__)

SERVICE_PUSH_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
        vol.Required("entity_id"): cv.string,
        vol.Required("value"): cv.string,
        vol.Optional("unit", default=""): cv.string,
    }
)

SERVICE_MESSENGER_SEND_SCHEMA = vol.Schema(
    {
        vol.Required("messenger"): vol.All(cv.string, vol.Length(min=1, max=40)),
        vol.Required("message"): vol.All(cv.string, vol.Length(min=1, max=400)),
        vol.Optional("entry_id"): cv.string,
    }
)

SERVICE_LORA_SEND_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): cv.string,
        vol.Required("dst"): vol.All(cv.string, vol.Match(r"^[0-9a-fA-F]{8}$")),
        vol.Optional("sub", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
        vol.Required("payload"): vol.All(cv.string, vol.Length(min=1, max=128)),
        vol.Optional("aes", default=True): cv.boolean,
    }
)


async def _async_setup_data_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Tryb 'data' — bez fizycznego noda; wysyłka encji HA na żywą mapę."""
    direct = SensmosDirect(hass, entry)
    await direct.async_start()
    device_id = hashlib.sha256(
        ("sensmos-soft:" + entry.data[CONF_KEY]).encode()
    ).hexdigest()

    # podgląd (GET) encji innych nodów jako sensory HA — długi interwał, nie blokuje setupu
    get = SensmosGet(hass, entry)
    await get.async_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "direct": direct,
        "get": get,
        "device_id": device_id,
        "mode": MODE_DATA,
    }
    await hass.config_entries.async_forward_entry_setups(entry, DATA_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


@callback
def _sync_gateways(hass: HomeAssistant, entry: ConfigEntry, gateways: list[dict]) -> None:
    """Urządzenia wpisu chmury = konto i bramy; brama zdjęta z konta znika z HA."""
    dev_reg = dr.async_get(hass)
    ids = {g["device_id"] for g in gateways} | {account_key(entry)}
    dev_reg.async_get_or_create(config_entry_id=entry.entry_id, **account_device_info(entry))
    for g in gateways:
        dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, g["device_id"])},
            name=g.get("name") or f"LoRaWAN {g['device_id'][:8]}",
            manufacturer="Sensmos",
            model="LoRaWAN gateway",
            serial_number=g.get("eui") or None,
        )
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if not {i[1] for i in device.identifiers if i[0] == DOMAIN} & ids:
            dev_reg.async_remove_device(device.id)


def _cloud_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    return Store(hass, 1, f"{DOMAIN}.cloud_{entry.entry_id}")


async def _async_setup_cloud_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Tryb 'cloud' — konto Sensmos tokenem; HA jest „mózgiem" sparowanych bram (§10)."""
    store = _cloud_store(hass, entry)
    saved = await store.async_load() or {}
    coords: dict[str, GatewayCoordinator] = {}
    ready = False
    # nazwa karty konta z tłumaczeń — rejestr urządzeń czyta je tylko z pamięci podręcznej
    await translation.async_get_translations(hass, hass.config.language, "device", {DOMAIN})

    def on_gateways(gws: list[dict]) -> None:
        _sync_gateways(hass, entry, gws)
        # nowa albo zdjęta brama → nowy komplet koordynatorów i encji
        if ready and set(coords) != {g["device_id"] for g in gws}:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    def on_ldev_msg(m: dict) -> None:
        # po urządzeniach wpisu, nie async_get_device (od HA 2026.9 wycofane, a starsze nie mają następcy)
        key = (DOMAIN, account_key(entry))
        dev = next((d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
                    if key in d.identifiers), None)
        hass.bus.async_fire(EVENT_DEVICE_MESSAGE, {**m, "device_id": dev.id if dev else None})
        async_dispatcher_send(hass, msg_signal(entry.entry_id), m)

    def on_ldev_state(m: dict) -> None:
        key = (DOMAIN, account_key(entry))
        dev = next((d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
                    if key in d.identifiers), None)
        hass.bus.async_fire(EVENT_DEVICE_MESSAGE_STATE, {**m, "device_id": dev.id if dev else None})

    def on_ldevs(_items: list) -> None:
        # nowy albo odparowany komunikator → nowy komplet encji powiadomień
        if ready:
            hass.config_entries.async_schedule_reload(entry.entry_id)

    def on_frame(m: dict) -> dict | None:
        c = coords.get(str(m.get("gw") or "").lower())
        return c.on_frame(m) if c else None

    def on_stats(items: list) -> None:
        for s in items:
            c = coords.get(str(s.get("device_id") or "")) if isinstance(s, dict) else None
            if c:
                c.set_stats(s)

    def save() -> None:
        store.async_delay_save(lambda: {g: c.dump() for g, c in coords.items()}, 10)

    cloud = SensmosCloud(hass, entry, on_gateways, on_frame, on_stats, on_ldev_msg, on_ldev_state, on_ldevs)
    try:
        await cloud.connect()
    except CloudAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except CloudConnectError as err:
        raise ConfigEntryNotReady(str(err)) from err
    for g in cloud.gateways:
        coords[g["device_id"]] = GatewayCoordinator(hass, entry, g, saved.get(g["device_id"]), save)
    ready = True
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "mode": MODE_CLOUD,
        "cloud": cloud,
        "coordinators": coords,
        "store": store,
    }
    await hass.config_entries.async_forward_entry_setups(entry, CLOUD_PLATFORMS)
    entry.async_create_background_task(hass, cloud.run(), f"{DOMAIN}_cloud_{entry.entry_id}")
    _register_cloud_services(hass)
    return True


def _cloud_for_call(hass: HomeAssistant, call: ServiceCall) -> tuple[SensmosCloud, str]:
    """Wpis konta i id8 komunikatora z wywołania: po id8 albo nazwie, wśród komunikatorów kont."""
    want = str(call.data["messenger"]).strip()
    entries = [
        (eid, d) for eid, d in hass.data.get(DOMAIN, {}).items()
        if d.get("mode") == MODE_CLOUD and (not call.data.get("entry_id") or eid == call.data["entry_id"])
    ]
    if not entries:
        raise HomeAssistantError("No Sensmos account (cloud mode) is set up")
    for _eid, d in entries:
        cloud: SensmosCloud = d["cloud"]
        for m in cloud.ldevs:
            if m["id8"] == want.lower() or (m["name"] and m["name"].casefold() == want.casefold()):
                return cloud, m["id8"]
    # id8 spoza listy (np. świeżo sparowany) — serwer i tak sprawdzi, czy to komunikator tego konta
    if len(want) == 8 and all(c in "0123456789abcdefABCDEF" for c in want) and len(entries) == 1:
        return entries[0][1]["cloud"], want.lower()
    raise HomeAssistantError(f"Messenger not found on the Sensmos account: {want}")


def _register_cloud_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_MESSENGER_SEND):
        return

    async def handle_messenger_send(call: ServiceCall) -> ServiceResponse:
        cloud, id8 = _cloud_for_call(hass, call)
        try:
            msg_id = await cloud.send_ldev(id8, call.data["message"])
        except CloudSendError as err:
            raise HomeAssistantError(f"Sensmos messenger {id8}: {err}") from err
        return {"msg_id": msg_id, "messenger": id8}

    hass.services.async_register(
        DOMAIN, SERVICE_MESSENGER_SEND, handle_messenger_send,
        schema=SERVICE_MESSENGER_SEND_SCHEMA, supports_response=SupportsResponse.OPTIONAL,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.data.get(CONF_MODE) == MODE_DATA:
        return await _async_setup_data_entry(hass, entry)
    if entry.data.get(CONF_MODE) == MODE_CLOUD:
        return await _async_setup_cloud_entry(hass, entry)

    api = SensmosApi(
        async_get_clientsession(hass), entry.data[CONF_HOST], entry.data[CONF_PIN]
    )

    try:
        cfg = await api.config()
    except SensmosAuthError as err:
        raise ConfigEntryAuthFailed("invalid_pin") from err
    except SensmosApiError as err:
        raise ConfigEntryNotReady(str(err)) from err

    device_id = cfg.get("device_id", entry.unique_id or "unknown")

    info = {}
    try:
        info = await api.info()
    except SensmosApiError:
        pass

    device_info = DeviceInfo(
        identifiers={(DOMAIN, device_id)},
        name=entry.title,
        manufacturer="Sensmos",
        model="ESP32 Node",
        sw_version=str(info.get("version") or info.get("firmware") or ""),
        configuration_url=f"http://{entry.data[CONF_HOST]}",
    )

    # Pole `lora` w /info = FW ≥ lora9 wykryło SX1262 → encje/zdarzenia/serwis LoRa.
    lora = isinstance(info.get("lora"), dict)
    coordinator = SensmosCoordinator(hass, api, device_id, lora=lora)
    await coordinator.async_config_entry_first_refresh()

    feeder = Feeder(hass, api, entry.options.get(OPT_FEEDS, []))
    feeder.start()

    if entry.options.get(OPT_WEBHOOK, True):
        await async_setup_node_webhook(hass, entry, api, device_id)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "api": api,
        "coordinator": coordinator,
        "feeder": feeder,
        "device_info": device_info,
        "device_id": device_id,
        "lora": lora,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # Auto-sprzątanie duchów: urządzenia TEGO wpisu, których tożsamość nie pasuje do
    # aktualnego device_id (np. node przeflashowany → nowe ID, stary wpis wisiał wyszarzony).
    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        idents = {i[1] for i in device.identifiers if i[0] == DOMAIN}
        if idents and device_id not in idents:
            dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)

    _register_services(hass)
    return True


# Przycisk „Usuń urządzenie" w UI urządzenia — HA pokazuje go TYLKO gdy integracja
# implementuje tę funkcję. Pozwalamy usuwać wszystko: żywe urządzenie i tak odtworzy
# się przy najbliższym odświeżeniu encji, a duchy znikają na stałe.
async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    # Brama konta wraca z listą z BE — usuwa się ją w apce (odparowanie), nie tutaj; karta konta
    # żyje razem z wpisem.
    data = hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}
    if data.get("mode") == MODE_CLOUD:
        return not any(
            i[0] == DOMAIN and (i[1] in data["coordinators"] or i[1] == account_key(entry))
            for i in device_entry.identifiers
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data = hass.data[DOMAIN].get(entry.entry_id)

    if data and data.get("mode") == MODE_CLOUD:
        await data["cloud"].close()
        # zapis od razu — przy przeładowaniu nowy wpis czyta ring, zanim minie opóźnienie zapisu
        await data["store"].async_save({g: c.dump() for g, c in data["coordinators"].items()})
        ok = await hass.config_entries.async_unload_platforms(entry, CLOUD_PLATFORMS)
        if ok:
            hass.data[DOMAIN].pop(entry.entry_id, None)
        return ok

    # tryb data — sender (direct) + sensory podglądu (DATA_PLATFORMS)
    if data and data.get("mode") == MODE_DATA:
        data["direct"].stop()
        ok = await hass.config_entries.async_unload_platforms(entry, DATA_PLATFORMS)
        if ok:
            hass.data[DOMAIN].pop(entry.entry_id, None)
        return ok

    if data:
        data["feeder"].stop()
        await async_remove_node_webhook(hass, entry, None, clear_node=False)
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Wpis usunięty — zapisane ramki bram (odszyfrowane) nie mogą zostać na dysku."""
    if entry.data.get(CONF_MODE) == MODE_CLOUD:
        await _cloud_store(hass, entry).async_remove()


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Opcje zmienione (mapowania/webhook) → przeładuj wpis."""
    await hass.config_entries.async_reload(entry.entry_id)


# ── Serwisy ───────────────────────────────────────────────────


def _entry_data_for_call(hass: HomeAssistant, call: ServiceCall) -> dict:
    """Znajdź wpis NODA po device_id z rejestru HA (albo jedyny wpis noda).

    Tylko wpisy trybu node mają API noda; wpisy konta (cloud) i danych (data) są pomijane.
    """
    entries = [
        d for d in hass.data.get(DOMAIN, {}).values()
        if isinstance(d, dict) and d.get("mode") is None and "api" in d
    ]
    if not entries:
        raise ServiceValidationError("No Sensmos node is configured")

    ha_device_id = call.data.get("device_id")
    if not ha_device_id:
        if len(entries) == 1:
            return entries[0]
        raise ServiceValidationError("Several Sensmos nodes are configured, choose device_id")

    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get(ha_device_id)
    if device:
        for ident in device.identifiers:
            if ident[0] == DOMAIN:
                for data in entries:
                    if data.get("device_id") == ident[1]:
                        return data
    # fallback: potraktuj jako device_id Sensmos
    for data in entries:
        if data.get("device_id", "").startswith(ha_device_id):
            return data
    raise ServiceValidationError(f"Sensmos node not found: {ha_device_id}")


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "push"):
        return

    async def handle_push(call: ServiceCall) -> None:
        entity_id: str = call.data["entity_id"]
        # ta sama bramka co w feederze/config_flow: telemetria noda jest tylko do odczytu
        if telemetry_key(entity_id):
            raise ServiceValidationError(
                f"{entity_id}: node telemetry is read-only, the node computes it itself"
            )
        data = _entry_data_for_call(hass, call)
        api: SensmosApi = data["api"]
        await api.push_data(
            entity_id, call.data["value"], call.data.get("unit", "")
        )

    hass.services.async_register(
        DOMAIN, "push", handle_push, schema=SERVICE_PUSH_SCHEMA
    )

    async def handle_lora_send(call: ServiceCall) -> None:
        data = _entry_data_for_call(hass, call)
        if not data.get("lora"):
            raise ServiceValidationError("This node has no LoRa radio")
        api: SensmosApi = data["api"]
        await api.lora_send(
            call.data["dst"].lower(),
            call.data["payload"],
            sub=call.data.get("sub", 0),
            aes=call.data.get("aes", True),
        )

    hass.services.async_register(
        DOMAIN, "lora_send", handle_lora_send, schema=SERVICE_LORA_SEND_SCHEMA
    )
