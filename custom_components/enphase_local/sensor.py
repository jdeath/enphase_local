"""Support for Enphase-local Monitoring API."""
from __future__ import annotations

from contextlib import suppress
from copy import copy
from dataclasses import dataclass
from datetime import timedelta
import logging
import statistics

import json
import re
import requests

from requests.exceptions import ConnectTimeout, HTTPError
import voluptuous as vol
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.util import Throttle
from urllib3.exceptions import InsecureRequestWarning

import asyncio
from aiohttp import ClientError, ClientResponseError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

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
    CONF_API_KEY,
    CONF_USERNAME,
    CONF_PASSWORD,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfEnergy,
    Platform,
    PERCENTAGE
)

USE_INVERTERS = "use_inverters"
USE_CLOUD = "use_cloud"
CONF_SERIAL = "serial"
CONF_SITEID = "siteid"

DOMAIN = "enphase_local"

SCAN_INTERVAL = timedelta(seconds=30)
UPDATE_DELAY = timedelta(seconds=30)
UPDATE_DELAY_INVERTER = timedelta(seconds=60)
UPDATE_DELAY_CLOUD = timedelta(seconds=600)

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Optional(CONF_IP_ADDRESS, default="envoy.local"): cv.string,
        vol.Optional(CONF_NAME, default="EnphaseLocal"): cv.string,
        vol.Optional(USE_INVERTERS, default="False"): cv.boolean,
        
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
    userName = config[CONF_USERNAME]
    password = config[CONF_PASSWORD]
    serialNumber = config[CONF_SERIAL]
    siteID = config[CONF_SITEID]
    
    session = async_get_clientsession(hass)
    
    headers = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:149.0) Gecko/20100101 Firefox/149.0',
    'Accept': 'application/json, text/javascript, */*; q=0.01',
    'Accept-Language': 'en-US,en;q=0.9',
    # 'Accept-Encoding': 'gzip, deflate, br, zstd',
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
    
    # Get 12-month Token for local access
    postData = {'user[email]': userName, 'user[password]': password}
    response = await session.post('https://enlighten.enphaseenergy.com/login/login.json',headers=headers,data=postData)
    if response.status != 200:
        _LOGGER.error(f"{response.url} returned {response.status}")
        return
    
    response_data = await response.json()
    postData = {'session_id': response_data['session_id'], 'serial_num': serialNumber, 'username':userName}
    
    response = await session.post('https://entrez.enphaseenergy.com/tokens', json=postData)
    if response.status != 200:
        _LOGGER.error(f"{response.url} returned {response.status}")
        return
    
    token = await response.text()
    headers = {'Authorization': "Bearer {}".format(token)}
    data = EnphaseData(hass, headers,ipaddress)
    
    # Create entities
    entities = [
        EnphaseSensor(platform_name, data, description)
        for description in SENSOR_TYPES_LOCAL
    ]

    cloudData = EnphaseDataCloud(hass, userName, password, siteID) 
    for description in SENSOR_TYPES_CLOUD:
        entities.append( EnphaseSensor(platform_name, cloudData, description) )
    
    if useInverters:
        inverterData = EnphaseDataInverters(hass,headers,ipaddress)
    
        response = await session.get('https://' + ipaddress + '/api/v1/production/inverters', headers=headers,ssl=False)
        if response.status != 200:
            _LOGGER.error(f"{response.url} returned {response.status}")
            return
         
        tempdata = await response.read()
        value_json = json.loads(tempdata)
        for x in value_json:
            sensorName = "inverter_" + str(x.get("serialNumber"))
            description = EnphaseLocalSensorEntityDescription(key=sensorName,name=sensorName,native_unit_of_measurement=UnitOfPower.WATT,device_class=SensorDeviceClass.POWER,)
            entities.append(EnphaseSensor(platform_name, inverterData, description))

    async_add_entities(entities, True)
    

class EnphaseSensor(SensorEntity):
    """Representation of an Enphase Monitoring API sensor."""

    entity_description: EnphaseLocalSensorEntityDescription

    def __init__(
        self,
        platform_name,
        data,
        description: EnphaseLocalSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        self._platform_name = platform_name
        self._data = data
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
        """Return a unique, Home Assistant friendly identifier for this entity."""
        return self._attr_name
           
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
        self.signed_in = False
        self.url = "https://enlighten.enphaseenergy.com/pv/systems/" + self.siteID + "/today"
        
    async def async_login(self):
        """Log in to Enlighten (flow from enlighten.fulllogin.har).

        1. GET /login -> sets locale + _enlighten_4_session cookies, and the
           page carries the CSRF authenticity_token for the sign-in form.
        2. POST /login/login with the form fields. The 302 response Set-Cookies
           a fresh _enlighten_4_session, which self.session's cookie jar keeps.
           That cookie is what the pv/ endpoints and the bearer_token call require.
        Returns True on success."""
        resp = await self.session.get(
            'https://enlighten.enphaseenergy.com/login',
            headers=BROWSER_HEADERS,
        )
        if resp.status != 200:
            _LOGGER.error(f"{resp.url} returned {resp.status}")
            return False

        html = await resp.text()
        # Rails page: hidden form input and an equivalent csrf meta tag carry
        # the token; accept either, tolerate attribute order.
        m = re.search(r'name="authenticity_token"[^>]*?value="([^"]+)"', html) or \
            re.search(r'name="csrf-token"[^>]*?content="([^"]+)"', html)
        if not m:
            # If the jar already holds a logged-in _enlighten_4_session, GET
            # /login 302-redirects to /web/... which has no sign-in form.
            # Nothing to post; reuse the session as-is and let the API calls
            # tell us whether it is good.
            if '/web/' in str(resp.url):
                _LOGGER.debug('GET /login redirected to /web/: jar already logged in')
                return True
            _LOGGER.error('could not find authenticity_token on login page')
            return False

        resp = await self.session.post(
            'https://enlighten.enphaseenergy.com/login/login',
            headers={
                'Content-Type': 'application/x-www-form-urlencoded',
                'Referer': 'https://enlighten.enphaseenergy.com/login',
            },
            data={
                'utf8': '✓',
                'authenticity_token': m.group(1),
                'user[email]': self.userName,
                'user[password]': self.password,
                'secured_user': 'true',
                'locale': 'en',
                'commit': 'Sign In',
            },
            allow_redirects=False,
        )
        if 'set-cookie' not in resp.headers:  # CaseInsensitiveDict
            _LOGGER.error('login failed: no Set-Cookie in response')
            return False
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
        
        # Log in on first run; self.signed_in is reset if the session turns out invalid
        if not self.signed_in:
            if not await self.async_login():
                return
            await self.async_get_token()
            self.signed_in = True
        
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:149.0) Gecko/20100101 Firefox/149.0',
            'Accept': '*/*',
            'Accept-Language': 'en-US,en;q=0.9',
            # 'Accept-Encoding': 'gzip, deflate, br, zstd',
            #'e-auth-token': 'sessionID-DoesNotLookLikeNeeded',
            'X-Requested-With': 'XMLHttpRequest',
            'DNT': '1',
            'Sec-GPC': '1',
            'Connection': 'keep-alive',
            'Referer': f'https://enlighten.enphaseenergy.com/web/{self.siteID}/today/graph/hours?v=3.4.0',
            'Sec-Fetch-Dest': 'empty',
            'Sec-Fetch-Mode': 'cors',
            'Sec-Fetch-Site': 'same-origin',
        }
        resp = await self.session.get(self.url,headers=headers)
        if resp.status != 200:
            # session cookie may have gone stale/invalid -> re-auth once and retry
            if await self.async_login():
                await self.async_get_token()
                resp = await self.session.get(self.url, headers=headers)
            if resp.status != 200:
                self.signed_in = False
                _LOGGER.error(f"{resp.url} returned {resp.status}")
                return

        responseJSON = await resp.json()
                    
        if responseJSON["stats"][0] is not None:
            dailyTotal = responseJSON["stats"][0]["totals"]
        else:
            dailyTotal = None
            
        #_LOGGER.debug(dailyTotal)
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

    def __init__(self, hass, headers, ipaddress):
        """Initialize the data object."""
        self.hass = hass
        self.headers = headers
        self.ipaddress = ipaddress
        self.data = {}
        
    @Throttle(UPDATE_DELAY)
    async def async_update(self):
        """Update the data from the Enphase Monitoring API."""
        
        session = async_get_clientsession(self.hass)
        
        resp = await session.get('https://' + self.ipaddress + '/ivp/meters/readings', headers=self.headers, ssl=False)
        if resp.status != 200:
            _LOGGER.error(f"{resp.url} returned {resp.status}")
            return
            
        data = await resp.read()
        value_json = json.loads(data)    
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

    def __init__(self, hass, headers,ipaddress):
        """Initialize the data object."""
        self.hass = hass
        self.headers = headers
        self.ipaddress = ipaddress
        self.data = {}
    
    @Throttle(UPDATE_DELAY_INVERTER)
    async def async_update(self):
        """Update the data from the Enphase Monitoring API."""
        session = async_get_clientsession(self.hass)
        
        resp = await session.get('https://' + self.ipaddress + '/api/v1/production/inverters', headers=self.headers, ssl=False)
        if resp.status != 200:
            _LOGGER.error(f"{resp.url} returned {resp.status}")
            return
            
        data = await resp.read()
        value_json = json.loads(data)
        
        for x in value_json:
            sensorName = "inverter_" + str(x.get("serialNumber"))
            self.data[sensorName] = x.get("lastReportWatts")            
