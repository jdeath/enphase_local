"""Support for Enphase-local Monitoring API."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import logging
import time

import json

from contextlib import contextmanager
from urllib3.exceptions import InsecureRequestWarning
from warnings import catch_warnings, simplefilter
import voluptuous as vol
from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.helpers.storage import Store
from homeassistant.core import HomeAssistant
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.util import Throttle

from aiohttp import ClientError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)


async def async_load_state(hass: HomeAssistant, key: str):
    """Read cached integration state from HA's .storage directory.

    Uses the Store helper (the public API on all cores from 2021.2 up;
    the hass.storage shortcut was removed in the 2026.x cores). Returns
    None when no state exists or the stored version is incompatible.
    """
    try:
        return await Store(hass, 1, key).async_load()
    except UnsupportedStorageVersionError:
        return None
    except Exception as err:
        _LOGGER.info("could not read state for %s: %s", key, err)
        return None


async def async_save_state(hass: HomeAssistant, key: str, data: dict) -> None:
    """Persist integration state to HA's .storage directory."""
    try:
        await Store(hass, 1, key).async_save(data)
    except Exception as err:
        _LOGGER.warning("could not persist state for %s: %s", key, err)


@contextmanager
def ignore_insecure_ssl():
    """Silence urllib3's InsecureRequestWarning for the enclosed block only.

    Scoped (not process-global) so other integrations keep their SSL warnings.
    No-op today since all traffic goes through aiohttp, but it protects the
    local-device calls if they ever move to requests/urllib3.
    """
    with catch_warnings():
        simplefilter("ignore", InsecureRequestWarning)
        yield

BROWSER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:162.0) Gecko/20100101 Firefox/162.0',
    'Accept': 'application/json, text/javascript, */*; q=0.01',
    'Accept-Language': 'en-US,en;q=0.9',
    'X-Requested-With': 'XMLHttpRequest',
    'Origin': 'https://enlighten.enphaseenergy.com',
    'Referer': 'https://enlighten.enphaseenergy.com/web/3376117?v=3.4.0',
}

from homeassistant.components.sensor import (
    PLATFORM_SCHEMA,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    CONF_IP_ADDRESS,
    CONF_NAME,
    CONF_USERNAME,
    CONF_PASSWORD,
    UnitOfEnergy,
    UnitOfPower,
)

USE_INVERTERS = "use_inverters"
USE_CLOUD = "use_cloud"
CONF_SERIAL = "serial"
CONF_SITEID = "siteid"

DOMAIN = "enphase_local"

# Minimum seconds between re-requesting a local token from the cloud.
# Prevents a stampede of /tokens calls when the local device is failing.
TOKEN_REFRESH_DELAY = timedelta(seconds=600)

LOGIN_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:149.0) Gecko/20100101 Firefox/149.0',
    'Accept': 'application/json, text/javascript, */*; q=0.01',
    'Accept-Language': 'en-US,en;q=0.9',
    'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
    'e-auth-token': 'null',
    'X-Requested-With': 'XMLHttpRequest',
    'Origin': 'https://enlighten.enphaseenergy.com',
    'DNT': '1',
    'Sec-GPC': '1',
    'Connection': 'keep-alive',
    'Referer': 'https://enlighten.enphaseenergy.com/web',
    'Sec-Fetch-Dest': 'empty',
    'Sec-Fetch-Mode': 'cors',
    'Sec-Fetch-Site': 'same-origin',
    'Priority': 'u=0',
}


class EnphaseTokenProvider:
    """Mints and caches the 12-month local-device Bearer token.

    The token is persisted in Home Assistant's storage (.storage), so a
    restart of HA reuses the cached token and only asks the cloud for a
    new one if the cached token is rejected by the local device. Also
    refreshes mid-run if the token expires while HA is up.
    """

    def __init__(self, hass, session, user_name, password, serial_number, ipaddress):
        """Initialize the token provider."""
        self.hass = hass
        self.session = session
        self.user_name = user_name
        self.password = password
        self.serial_number = serial_number
        self.ipaddress = ipaddress
        self.storage_key = f"{DOMAIN}.token.{serial_number}"
        self.token: str | None = None
        self._last_refresh = time.monotonic() - TOKEN_REFRESH_DELAY.total_seconds()

    @property
    def headers(self) -> dict[str, str]:
        """Return the Authorization header for the current token."""
        return {'Authorization': f"Bearer {self.token}"}

    async def async_load(self) -> None:
        """Load a previously cached token from HA persistent storage."""
        cached = await async_load_state(self.hass, self.storage_key)
        if cached and cached.get("token"):
            self.token = cached["token"]
            _LOGGER.info("%s: loaded cached local token", self.storage_key)
        else:
            _LOGGER.debug("%s: no local token in persistent storage", self.storage_key)

    async def async_validate(self) -> bool:
        """Probe the local device to see if the cached token still works.

        Returns True if the token is accepted (or the device is unreachable,
        so we do not burn a new token while the device is offline), False
        if the token was rejected or absent.
        """
        if not self.token:
            return False
        try:
            with ignore_insecure_ssl():
                resp = await self.session.get(
                    f"https://{self.ipaddress}/api/v1/production/inverters",
                    headers=self.headers,
                    ssl=False,
                )
        except (ClientError, TimeoutError):
            _LOGGER.warning("local device unreachable, keeping cached token")
            return True
        if resp.status != 200:
            _LOGGER.warning("cached local token rejected by device (status %s)", resp.status)
            return False
        return True

    async def async_fetch(self) -> bool:
        """Request a fresh 12-month token from entrez and persist it."""
        post_data = {'user[email]': self.user_name, 'user[password]': self.password}
        response = await self.session.post(
            'https://enlighten.enphaseenergy.com/login/login.json',
            headers=LOGIN_HEADERS,
            data=post_data,
        )
        if response.status != 200:
            _LOGGER.error(f"{response.url} returned {response.status}")
            return False
        response_data = await response.json()

        post_data = {'session_id': response_data['session_id'], 'serial_num': self.serial_number, 'username': self.user_name}
        response = await self.session.post('https://entrez.enphaseenergy.com/tokens', json=post_data)
        if response.status != 200:
            _LOGGER.error(f"{response.url} returned {response.status}")
            return False
        token = (await response.text()).strip()
        if not token:
            _LOGGER.error("entrez /tokens returned an empty token")
            return False
        self.token = token
        await async_save_state(self.hass, self.storage_key, {"token": self.token})
        return True

    async def async_refresh(self) -> bool:
        """Re-fetch the token, throttled so failing devices don't spam the cloud."""
        now = time.monotonic()
        if now - self._last_refresh < TOKEN_REFRESH_DELAY.total_seconds():
            return False
        self._last_refresh = now
        return await self.async_fetch()

SCAN_INTERVAL = timedelta(seconds=30)
UPDATE_DELAY = timedelta(seconds=30)
UPDATE_DELAY_INVERTER = timedelta(seconds=60)
UPDATE_DELAY_CLOUD = timedelta(seconds=600)

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Optional(CONF_IP_ADDRESS, default="envoy.local"): cv.string,
        vol.Optional(CONF_NAME, default="EnphaseLocal"): cv.string,
        vol.Optional(USE_INVERTERS, default="False"): cv.boolean,
        vol.Optional(USE_CLOUD, default=True): cv.boolean,

        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Required(CONF_SERIAL): cv.string,
        vol.Required(CONF_SITEID): cv.string,
    }
)


@dataclass
class EnphaseLocalSensorEntityDescription(SensorEntityDescription):
    """Describes Enphase-local sensor entity."""

    extra_attribute: str | None = None


SENSOR_TYPES_LOCAL: tuple[EnphaseLocalSensorEntityDescription, ...] = (
    EnphaseLocalSensorEntityDescription(
        key="powerProduction",
        name="Power Production",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="powerConsumption",
        name="Power Consumption",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="powerNet",
        name="Power Net",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="powerExport",
        name="Power Export",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="powerImport",
        name="Power Import",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyProdLifetime",
        name="Energy Production Lifetime",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyConLifetime",
        name="Energy Consumption Lifetime",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyNetLifetime",
        name="Energy Net Lifetime",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyImportLifetime",
        name="Energy Import Lifetime",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:current-ac",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyExportLifetime",
        name="Energy Export Lifetime",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:current-ac",
    ),

)

SENSOR_TYPES_CLOUD: tuple[EnphaseLocalSensorEntityDescription, ...] = (
    EnphaseLocalSensorEntityDescription(
        key="energyExport",
        name="Energy Export",
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        icon="mdi:solar-power",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyNet",
        name="Net Export Energy",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:solar-power",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyImport",
        name="Energy Import",
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        icon="mdi:solar-power",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyProduction",
        name="Energy Production",
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        icon="mdi:solar-power",
    ),
    EnphaseLocalSensorEntityDescription(
        key="energyConsumption",
        name="Energy Consumption",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:solar-power",
    ),
    EnphaseLocalSensorEntityDescription(
        key="solarHome",
        name="Solar Home",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:solar-power",
    ),
    EnphaseLocalSensorEntityDescription(
        key="generatorHome",
        name="Generator Home",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:solar-power",
    ),
)

async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Create the Enphase Monitoring API sensor."""

    platform_name = config[CONF_NAME]
    ipaddress = config[CONF_IP_ADDRESS]
    useInverters = config[USE_INVERTERS]
    useCloud = config[USE_CLOUD]
    userName = config[CONF_USERNAME]
    password = config[CONF_PASSWORD]
    serialNumber = config[CONF_SERIAL]
    siteID = config[CONF_SITEID]

    session = async_get_clientsession(hass)

    # Reuse the cached 12-month token from HA persistent storage; only ask
    # the cloud for a new one if the cached token is missing/rejected.
    token_provider = EnphaseTokenProvider(hass, session, userName, password, serialNumber, ipaddress)
    await token_provider.async_load()
    if not await token_provider.async_validate():
        if not await token_provider.async_fetch():
            return

    data = EnphaseData(hass, token_provider, ipaddress)

    # Create entities
    entities = [
        EnphaseSensor(platform_name, data, description, serialNumber)
        for description in SENSOR_TYPES_LOCAL
    ]

    if useCloud:
        cloudData = EnphaseDataCloud(hass, userName, password, siteID)
        for description in SENSOR_TYPES_CLOUD:
            entities.append(EnphaseSensor(platform_name, cloudData, description, serialNumber))

    if useInverters:
        inverterData = EnphaseDataInverters(hass, token_provider, ipaddress)

        with ignore_insecure_ssl():
            response = await session.get('https://' + ipaddress + '/api/v1/production/inverters', headers=token_provider.headers,ssl=False)
        if response.status != 200:
            _LOGGER.error(f"{response.url} returned {response.status}")
            return

        tempdata = await response.read()
        value_json = json.loads(tempdata)
        for x in value_json:
            sensorName = "inverter_" + str(x.get("serialNumber"))
            description = EnphaseLocalSensorEntityDescription(key=sensorName,name=sensorName,native_unit_of_measurement=UnitOfPower.WATT,device_class=SensorDeviceClass.POWER,)
            entities.append(EnphaseSensor(platform_name, inverterData, description, serialNumber))

    async_add_entities(entities, True)


class EnphaseSensor(SensorEntity):
    """Representation of an Enphase Monitoring API sensor."""

    entity_description: EnphaseLocalSensorEntityDescription

    def __init__(
        self,
        platform_name,
        data,
        description: EnphaseLocalSensorEntityDescription,
        device_key: str,
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        self._platform_name = platform_name
        self._data = data
        self._device_key = device_key
        self._attr_name = f"{platform_name}_{description.name}"

    @property
    def extra_state_attributes(self):
        """Return the state attributes."""
        if extra_attr := self.entity_description.extra_attribute:
            try:
                return {extra_attr: self._data.info.get(self.entity_description.key)}
            except KeyError:
                pass
        return None

    @property
    def unique_id(self) -> str:
        """Return a stable unique identifier (does not change on rename)."""
        return f"{DOMAIN}-{self._device_key}-{self.entity_description.key}"

    async def async_update(self) -> None:
        """Get the latest data from the sensor and update the state."""
        await self._data.async_update()
        self._attr_native_value = self._data.data.get(self.entity_description.key)

class EnphaseDataCloud:
    """Get and update the latest data."""

    def __init__(self, hass, userName, password, siteID):
        """Initialize the data object."""
        self.hass = hass
        self.userName = userName
        self.password = password
        self.siteID = siteID
        self.session = async_get_clientsession(self.hass)
        self.data = {}
        self.token = ''
        self.cookie: str | None = None
        self.loaded = False
        self.url = "https://enlighten.enphaseenergy.com/pv/systems/" + self.siteID + "/today"
        self.storage_key = f"{DOMAIN}.cloud.{siteID}"

    async def async_load(self):
        """Load cached _enlighten_4_session cookie and bearer token from .storage."""
        self.loaded = True
        cached = await async_load_state(self.hass, self.storage_key)
        if cached and cached.get("cookie"):
            self.cookie = cached["cookie"]
            self.token = cached.get("token", "")
            _LOGGER.info("%s: loaded cached cloud session cookie", self.storage_key)
        else:
            _LOGGER.debug("%s: no cloud session cookie in persistent storage", self.storage_key)

    async def async_save(self):
        """Persist session cookie and bearer token to .storage."""
        await async_save_state(self.hass, self.storage_key, {"cookie": self.cookie, "token": self.token})

    def pv_headers(self) -> dict[str, str]:
        """Headers for the pv/ endpoint, including the cached session cookie."""
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:149.0) Gecko/20100101 Firefox/149.0',
            'Accept': '*/*',
            'Accept-Language': 'en-US,en;q=0.9',
            'X-Requested-With': 'XMLHttpRequest',
            'DNT': '1',
            'Sec-GPC': '1',
            'Connection': 'keep-alive',
            'Referer': f'https://enlighten.enphaseenergy.com/web/{self.siteID}/today/graph/hours?v=3.4.0',
            'Sec-Fetch-Dest': 'empty',
            'Sec-Fetch-Mode': 'cors',
            'Sec-Fetch-Site': 'same-origin',
        }
        if self.cookie:
            headers['Cookie'] = f"_enlighten_4_session={self.cookie}"
        return headers

    async def async_login(self):
        """Sign in via /login/login.json (same call the local token flow uses).

        The site's own JS sets the session cookie as
        `document.cookie = "_enlighten_4_session=${data.session_id}"`, so the
        session_id returned by the JSON login IS the _enlighten_4_session
        cookie value expected by the pv/ and app-api endpoints (confirmed in
        enlighten.fulllogin.har). No HTML form scraping needed.
        Returns True on success."""
        post_data = {'user[email]': self.userName, 'user[password]': self.password}
        response = await self.session.post(
            'https://enlighten.enphaseenergy.com/login/login.json',
            headers=LOGIN_HEADERS,
            data=post_data,
        )
        if response.status != 200:
            _LOGGER.error(f"{response.url} returned {response.status}")
            return False
        data = await response.json()
        session_id = data.get('session_id')
        if not session_id:
            # Successes carry no 'status' field (the site's own JS only checks
            # session_id), so session_id presence is the only valid signal.
            _LOGGER.error("login/login.json returned no session_id (status=%s)", data.get('status'))
            return False
        self.cookie = session_id
        return True

    async def async_get_token(self):
        """POST /app-api/authentication/bearer_token using the logged-in
        session cookies (in particular _enlighten_4_session). The token
        is not required by the pv/ endpoint but is kept for reference."""
        resp = await self.session.post(
            'https://enlighten.enphaseenergy.com/app-api/authentication/bearer_token'
            f'?email_id={self.userName}&app_name=enstore',
            headers={
                **BROWSER_HEADERS,
                'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                'Cookie': f"_enlighten_4_session={self.cookie}",
            },
            data={'skipEAuth': 'true'},
        )
        if resp.status != 200:
            _LOGGER.error(f"{resp.url} returned {resp.status}")
            return False
        try:
            self.token = (await resp.json())['token']
        except (ValueError, KeyError):
            _LOGGER.error('bearer_token response had no token')
            return False
        return True

    @Throttle(UPDATE_DELAY_CLOUD)
    async def async_update(self):
        """Update the data from the Enphase Monitoring API."""

        # Try the cached cookie first; only sign in if the API rejects it.
        if not self.loaded:
            await self.async_load()

        resp = await self.session.get(self.url, headers=self.pv_headers())
        if resp.status != 200:
            if not await self.async_login():
                return
            await self.async_get_token()
            await self.async_save()
            resp = await self.session.get(self.url, headers=self.pv_headers())
            if resp.status != 200:
                _LOGGER.error(f"{resp.url} returned {resp.status}")
                return

        responseJSON = await resp.json()

        if responseJSON["stats"][0] is not None:
            dailyTotal = responseJSON["stats"][0]["totals"]
        else:
            dailyTotal = None


        production = 0
        consumption = 0
        grid_home = 0
        solar_grid = 0
        solar_home = 0
        generator_home = 0

        if "production" in dailyTotal:
            production = dailyTotal["production"]
        self.data["energyProduction"] = production

        if "consumption" in dailyTotal:
            consumption = dailyTotal["consumption"]
        self.data["energyConsumption"] = consumption

        if "grid_home" in dailyTotal:
            grid_home = dailyTotal["grid_home"]
        self.data["energyImport"] = grid_home

        if "solar_grid" in dailyTotal:
            solar_grid = dailyTotal["solar_grid"]
        self.data["energyExport"] = solar_grid

        if "solar_home" in dailyTotal:
            solar_home = dailyTotal["solar_home"]
        self.data["solarHome"] = solar_home

        if "generator_home" in dailyTotal:
            generator_home = dailyTotal["generator_home"]
        self.data["generatorHome"] = generator_home

        # Get Net Energy from cloud to be consistent
        self.data["energyNet"] = production - consumption




class EnphaseData:
    """Get and update the latest data."""

    def __init__(self, hass, token_provider, ipaddress):
        """Initialize the data object."""
        self.hass = hass
        self.token_provider = token_provider
        self.ipaddress = ipaddress
        self.data = {}
    @Throttle(UPDATE_DELAY)
    async def async_update(self):
        """Update the data from the Enphase Monitoring API."""

        session = async_get_clientsession(self.hass)

        with ignore_insecure_ssl():
            resp = await session.get('https://' + self.ipaddress + '/ivp/meters/readings', headers=self.token_provider.headers, ssl=False)
        if resp.status != 200:
            _LOGGER.error(f"{resp.url} returned {resp.status}")
            # Token may have expired while HA was running; the provider
            # re-fetches (throttled) and persists the new token.
            await self.token_provider.async_refresh()
            return

        data = await resp.read()
        value_json = json.loads(data)
        if not isinstance(value_json, list) or len(value_json) < 2:
            _LOGGER.error("unexpected meters/readings shape: %s", value_json)
            return
        powerProduction = value_json[0].get("activePower")
        self.data["powerProduction"] = powerProduction
        powerConsumption = value_json[1].get("activePower")
        self.data["powerConsumption"]= powerConsumption
        self.data["powerNet"] = powerProduction-powerConsumption
        self.data["powerExport"] = max(0,powerProduction - powerConsumption)
        self.data["powerImport"] = max(0,powerConsumption - powerProduction)

        energyProductionLifetime = value_json[0].get("actEnergyDlvd")
        self.data["energyProdLifetime"] = energyProductionLifetime
        energyConsumptionLifetime = value_json[1].get("actEnergyDlvd")
        self.data["energyConLifetime"] = energyConsumptionLifetime
        self.data["energyNetLifetime"] = energyProductionLifetime - energyConsumptionLifetime


class EnphaseDataInverters:
    """Get and update the latest data."""

    def __init__(self, hass, token_provider, ipaddress):
        """Initialize the data object."""
        self.hass = hass
        self.token_provider = token_provider
        self.ipaddress = ipaddress
        self.data = {}

    @Throttle(UPDATE_DELAY_INVERTER)
    async def async_update(self):
        """Update the data from the Enphase Monitoring API."""
        session = async_get_clientsession(self.hass)

        with ignore_insecure_ssl():
            resp = await session.get('https://' + self.ipaddress + '/api/v1/production/inverters', headers=self.token_provider.headers, ssl=False)
        if resp.status != 200:
            _LOGGER.error(f"{resp.url} returned {resp.status}")
            await self.token_provider.async_refresh()
            return

        data = await resp.read()
        value_json = json.loads(data)

        for x in value_json:
            sensorName = "inverter_" + str(x.get("serialNumber"))
            self.data[sensorName] = x.get("lastReportWatts")
