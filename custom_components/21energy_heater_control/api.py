"""21energy Heater Control API Client."""

from __future__ import annotations

import asyncio
import re
import socket
from abc import ABC, abstractmethod
from typing import Any

import aiohttp
from awesomeversion import AwesomeVersion
from awesomeversion.exceptions import AwesomeVersionException

from .const import LOGGER

DEVICE_PLATFORM_CONTRACT_MIN_VERSION = AwesomeVersion("0.5.136")

DEVICE_PLATFORM_HASHRATE_FIELDS = (
    ("hashrate_5s", "mhs5S"),
    ("hashrate_1m", "mhs1M"),
    ("hashrate_5m", "mhs5M"),
    ("hashrate_15m", "mhs15M"),
    ("hashrate_24h", "mhs24H"),
    # The device fills mhsAv with the 5 s value; since-restart keeps the sensor's meaning.
    ("hashrate_av", "mhsSinceRestart"),
)


class HeaterControlApiClientError(Exception):
    """Exception to indicate a general API error."""


class HeaterControlApiClientCommunicationError(
    HeaterControlApiClientError,
):
    """Exception to indicate a communication error."""


class HeaterControlApiClientAuthenticationError(
    HeaterControlApiClientError,
):
    """Exception to indicate an authentication error."""

class HeaterControlApiClientOutdatedError(
    HeaterControlApiClientError,
):
    """Exception to indicate that an expected endpoint is not available. Most likely due to the ofen being outdated."""


def _verify_response_or_raise(response: aiohttp.ClientResponse) -> None:
    """Verify that the response is valid."""
    if response.status in (401, 403):
        msg = "Invalid credentials"
        raise HeaterControlApiClientAuthenticationError(
            msg,
        )
    elif response.status == 404:
        raise HeaterControlApiClientOutdatedError()
    response.raise_for_status()


def pick(primary: str, fallback: str, source: dict):
    """
    Safely return source[primary] unless it is None or empty string.
    Otherwise return source[fallback] if present.
    """
    val = source.get(primary)
    if val is None or val == "":
        return source.get(fallback)
    return val


def _uses_device_platform_contract(version: str | None) -> bool:
    try:
        return AwesomeVersion(version) >= DEVICE_PLATFORM_CONTRACT_MIN_VERSION
    except AwesomeVersionException:
        return False


def _apply_device_platform_summary(data: dict, device_summary: dict) -> None:
    mining = (device_summary.get("forgeSummary") or {}).get("miningDevices") or {}
    data["status_running"] = data["status"] is True and mining.get("enabled") == 1
    if mining.get("powerTargetW") is not None:
        data["power_limit"] = mining["powerTargetW"] / 3
    data["power_consumption"] = mining.get("powerConsumptionW")

    pools = device_summary.get("poolStatus")
    if isinstance(pools, list) and pools:
        data["poolstatus"] = "alive" if any(alive is True for alive in pools) else "dead"

    # Only present while the heater runs; the sensors reading it are unavailable otherwise.
    bos = device_summary.get("bosMinerSummary") or {}
    if "foundBlocks" in bos:
        data["foundblocks"] = bos["foundBlocks"]
    consumption = (bos.get("power") or {}).get("approxConsumptionW")
    if consumption is not None and consumption >= 0:
        data["power_consumption"] = consumption
    hashrate = bos.get("realHashrate") or {}
    for key, field in DEVICE_PLATFORM_HASHRATE_FIELDS:
        if field in hashrate:
            data[key] = hashrate[field]


class DeviceApiClientBase(ABC):
    """Abstract base class all device API clients must implement."""

    @abstractmethod
    async def async_get_status(self) -> bool: ...

    @abstractmethod
    async def async_get_device(self) -> dict: ...

    @abstractmethod
    async def async_get_data(self) -> dict: ...

    @abstractmethod
    async def async_set_enable(self, value: bool) -> None: ...


class HeaterControlApiClient(DeviceApiClientBase):
    """API Client."""

    def __init__(
        self,
        host: str,
        session: aiohttp.ClientSession,
    ) -> None:
        """API Client."""
        self._host = host
        self._session = session
        self._data = {}

    async def async_get_data(self) -> Any:
        """Get all data from the API."""
        data = {}
        device_summary = await self._async_get_value("status/summary")
        if not isinstance(device_summary, dict):
            device_summary = {}
        data["status"] = True
        data["fanspeed"] = int(float(await self._async_get_value("heater/status/fan")))
        data["powertarget"] = await self._async_get_value("heater/powerTarget")
        raw_watt = await self._async_get_value("heater/powerTarget/watt")
        try:
            data["powertarget_watt"] = float(str(raw_watt).replace("W", "")) / 3
        except (ValueError, TypeError):
            data["powertarget_watt"] = None
        data["status_temperature"] = await self._async_get_value(
            "heater/status/temperature"
        )
        # The replacement network/networkStatus requires a device token this integration does not have.
        data["network_status"] = await self.async_get_networkStatus()
        data["pool_config"] = await self.async_get_poolConfig()

        version = (device_summary.get("firmwareVersion") or {}).get("controlversion")
        if _uses_device_platform_contract(version):
            _apply_device_platform_summary(data, device_summary)
        else:
            await self._apply_legacy_summary(data)

        data["enable"] = data["status_running"]
        data["heater"] = self._data

        return data

    async def _apply_legacy_summary(self, data: dict) -> None:
        status_summary = await self._async_get_value("heater/status/summary")

        # v0.4.x and up
        if "forge" in status_summary:
            # keep existing status check but guard for missing keys
            data["status_running"] = (
                    data.get("status") is True and status_summary.get("miningDevices", {}).get("enabled") == 1
            )

            mining = status_summary.get("miningDevices", {})
            last_summaries = mining.get("lastSummaries") or []
            last = last_summaries[0] if len(last_summaries) > 0 else {}

            # --- Mining device top-level values ---
            # power target / consumption at device level
            if "powerTargetW" in mining:
                data["power_limit"] = mining.get("powerTargetW") / 3
            if "powerConsumptionW" in mining:
                data["power_consumption"] = mining.get("powerConsumptionW")

            # overall hash rate (device-level reported as gigahash/s) -> convert to MH/s
            if "hashRate" in mining and mining["hashRate"] is not None:
                try:
                    data["hashrate_overall_mhs"] = float(mining["hashRate"]) * 1000.0
                except Exception:
                    data["hashrate_overall_mhs"] = mining.get("hashRate")

            # chip temps (top-level)
            if "maxChipTemperature" in mining:
                data["max_chip_temp"] = mining.get("maxChipTemperature")
            if "minChipTemperature" in mining:
                data["min_chip_temp"] = mining.get("minChipTemperature")

            # device id (from last summary if present)
            if "id" in last:
                data["device_id"] = last.get("id")

            # --- Parse last summary blocks if present ---
            # Pool stats
            pool = last.get("pool_stats") or {}
            if pool:
                data["accepted_shares"] = pool.get("accepted_shares")
                data["rejected_shares"] = pool.get("rejected_shares")
                data["stale_shares"] = pool.get("stale_shares")
                data["last_difficulty"] = pool.get("last_difficulty")
                data["best_share"] = pool.get("best_share")
                data["generated_work"] = pool.get("generated_work")
                # last_share_time -> convert to ms epoch if present
                lst = pool.get("last_share_time")
                if isinstance(lst, dict) and "seconds" in lst:
                    try:
                        data["last_share_time_ms"] = int(lst.get("seconds", 0)) * 1000 + int(
                            lst.get("nanos", 0)) // 1_000_000
                    except Exception:
                        data["last_share_time"] = lst

            # Miner stats
            miner = last.get("miner_stats") or {}
            if miner:
                # found blocks
                if "found_blocks" in miner:
                    data["foundblocks"] = miner.get("found_blocks")

                # real_hashrate provides multiple windows in GH/s -> convert to MH/s
                real = miner.get("real_hashrate") or {}

                def _gh_to_mh(d, path_keys):
                    # safe accessor: returns value in GH/s converted to MH/s
                    cur = d
                    try:
                        for k in path_keys:
                            cur = cur[k]
                        return float(cur) * 1000.0
                    except Exception:
                        return None

                # Map windows (examples from response: last_5s, last_1m, last_5m, last_15m, last_24h, since_restart)
                v = _gh_to_mh(real, ["last_5s", "gigahash_per_second"])
                if v is not None:
                    data["hashrate_5s"] = v
                v = _gh_to_mh(real, ["last_1m", "gigahash_per_second"])
                if v is not None:
                    data["hashrate_1m"] = v
                v = _gh_to_mh(real, ["last_5m", "gigahash_per_second"])
                if v is not None:
                    data["hashrate_5m"] = v
                v = _gh_to_mh(real, ["last_15m", "gigahash_per_second"])
                if v is not None:
                    data["hashrate_15m"] = v
                v = _gh_to_mh(real, ["last_24h", "gigahash_per_second"])
                if v is not None:
                    data["hashrate_24h"] = v
                # a reasonable "average" fallback: since_restart
                v = _gh_to_mh(real, ["since_restart", "gigahash_per_second"])
                if v is not None:
                    data["hashrate_av"] = v

            # Power stats (from the summary block)
            power = last.get("power_stats") or {}
            approxs = power.get("approximated_consumption") or {}
            if "watt" in approxs:
                data["power_consumption"] = approxs.get("watt")
            eff = power.get("efficiency") or {}
            if "joule_per_terahash" in eff:
                data["efficiency_j_per_th"] = eff.get("joule_per_terahash")

            # Fans / temps
            fans = last.get("fans")
            if isinstance(fans, list):
                # list of rpms and target ratios
                data["fan_rpms"] = [f.get("rpm") for f in fans]
                data["fan_target_speed_ratios"] = [f.get("target_speed_ratio") for f in fans]

            highest_temp = last.get("highest_temperature") or {}
            if "temperature" in highest_temp and isinstance(highest_temp["temperature"], dict):
                data["highest_chip_temp_c"] = highest_temp["temperature"].get("degree_c")

        # end if "forge" in status_summary
        else:
            for key in status_summary:
                if key in ["foundBlocks", "poolStatus"]:
                    data[key.lower()] = status_summary[key]
                elif key == "power":
                    power = status_summary[key] or {}
                    if "limitW" in power:
                        data["power_limit"] = power["limitW"] / 3
                    if "approxConsumptionW" in power:
                        data["power_consumption"] = power["approxConsumptionW"]
                elif key == "realHashrate":
                    hr = status_summary[key] or {}
                    if "mhs5S" in hr:
                        data["hashrate_5s"] = hr["mhs5S"]
                    if "mhs1M" in hr:
                        data["hashrate_1m"] = hr["mhs1M"]
                    if "mhs5M" in hr:
                        data["hashrate_5m"] = hr["mhs5M"]
                    if "mhs15M" in hr:
                        data["hashrate_15m"] = hr["mhs15M"]
                    if "mhs24H" in hr:
                        data["hashrate_24h"] = hr["mhs24H"]
                    if "mhsAv" in hr:
                        data["hashrate_av"] = hr["mhsAv"]

            data["status_running"] = (
                    data["status"] is True and "tunerStatus" in status_summary
            )

    async def async_set_powerTarget(self, value: int) -> None:
        """Set the Power target. Values must between 0 and 4."""
        if value > 4 or value < 0:
            msg = f"Value must be between 0 and 4, but was {value}"
            raise HeaterControlApiClientError(msg)

        await self._api_wrapper(
            method="post",
            url=f"http://{self._host}/21control/heater/powerTarget/{value}",
            headers={"Content-type": "application/json; charset=UTF-8"},
        )

    async def async_set_enable(self, value: bool) -> None:
        """Enable or disable the Heater."""
        await self._api_wrapper(
            method="post",
            url=f"http://{self._host}/21control/heater/enable",
            data={"enabled": value},
            headers={"Content-type": "application/json; charset=UTF-8"},
        )

    async def async_get_status(self) -> bool:
        """Check device liveness. A 200 from the status summary means operational."""
        await self._api_wrapper(
            method="get",
            url=f"http://{self._host}/21control/status/summary",
        )
        return True

    async def async_get_device(self) -> Any:
        """Get heater data from the API."""
        ret = await self._api_wrapper(
            method="get",
            url=f"http://{self._host}/21control/status/system",
        )

        product_id_raw = ret.get("productId") or ""
        product_id_parts = product_id_raw.split()
        data = {
            "model": ret.get("model", "Unknown"),
            "is_paired": ret.get("isPaired", False),
            "product_id": product_id_parts[-1] if product_id_parts else product_id_raw,
            "version": ret.get("version", ""),
        }
        self._data = data
        return data

    async def async_get_poolConfig(self) -> Any:
        """Get heater pool config from the API."""
        ret = await self._api_wrapper(
            method="get",
            url=f"http://{self._host}/21control/heater/poolConfig",
        )
        LOGGER.debug("received poolConfig: %s", ret)
        data = {
            "poolUrl1": pick("url1", "poolUrl1", ret),
            "poolUser1": pick("user1", "poolUser1", ret),
            "poolUrl2": pick("url2", "poolUrl2", ret),
            "poolUser2": pick("user2", "poolUser2", ret),
        }
        return data

    async def async_get_networkStatus(self) -> Any:
        """Get network status from the API."""
        ret = await self._api_wrapper(
            method="get",
            url=f"http://{self._host}/21control/heater/networkStatus",
        )
        data = {
            "type": re.sub(r"\d", "", ret.get("interface") or ""),
            "ssid": ret.get("essid"),
            "quality": ret.get("minQuality"),
            "max_quality": ret.get("maxQuality"),
            "signal_level": ret.get("signalLevel"),
        }
        return data

    async def _async_get_value(self, arg: str) -> Any:
        """Get data from the API."""
        return await self._api_wrapper(
            method="get",
            url=f"http://{self._host}/21control/{arg}",
        )

    async def _api_wrapper(
        self,
        method: str,
        url: str,
        data: dict | None = None,
        headers: dict | None = None,
    ) -> Any:
        """Get information from the API."""
        request_headers = {"Host": self._host}
        if headers:
            request_headers.update(headers)
        try:
            async with asyncio.timeout(10):
                response = await self._session.request(
                    method=method,
                    url=url,
                    headers=request_headers,
                    json=data,
                )
                _verify_response_or_raise(response)
                responseType = "text"
                if "Content-Type" in response.headers:
                    if "application/json" in response.headers["Content-Type"]:
                        responseType = "json"
                if responseType == "json":
                    try:
                        ret = await response.json()
                    except (ValueError, aiohttp.ContentTypeError):
                        ret = await response.text()
                else:
                    ret = await response.text()
                LOGGER.debug("_api_wrapper => url:%s => response:%s", url, ret)
                return ret

        except TimeoutError as exception:
            LOGGER.debug("Timeout on %s %s: %s", method.upper(), url, exception)
            msg = f"Timeout error fetching information - {exception}"
            raise HeaterControlApiClientCommunicationError(
                msg,
            ) from exception
        except (aiohttp.ClientError, socket.gaierror) as exception:
            LOGGER.debug("Connection error on %s %s: %s", method.upper(), url, exception)
            msg = f"Error fetching information - {exception}"
            raise HeaterControlApiClientCommunicationError(
                msg,
            ) from exception
        except HeaterControlApiClientError as exception:
            LOGGER.debug("API error on %s %s: %s", method.upper(), url, exception)
            raise
        except Exception as exception:  # pylint: disable=broad-except
            LOGGER.exception("Unexpected error on %s %s", method.upper(), url)
            msg = f"Something really wrong happened! - {exception}"
            raise HeaterControlApiClientError(
                msg,
            ) from exception


class PortControlApiClient(DeviceApiClientBase):
    """API Client for 21port devices."""

    def __init__(
            self,
            host: str,
            session: aiohttp.ClientSession,
    ) -> None:
        self._host = host
        self._session = session

    async def async_get_status(self) -> bool:
        ret = await self._api_wrapper("get", f"http://{self._host}/21port/status/summary")
        # The summary endpoint returns PortSummaryDto — a valid dict response means the device is up
        return isinstance(ret, dict) and "deviceCount" in ret

    async def async_get_device(self) -> dict:
        summary = await self._api_wrapper("get", f"http://{self._host}/21port/status/summary")
        config = await self._api_wrapper("get", f"http://{self._host}/21port/status/configuration")
        firmware = summary.get("firmwareVersion") or {}
        return {
            "model": "21PORT",
            "version": firmware.get("controlVersion", ""),
            "device_count": summary.get("deviceCount", 0),
            "device_name": config.get("id", "21PORT"),
        }

    async def async_get_data(self) -> dict:
        data = {}
        # /status/summary returns the full PortSummaryDto — one call covers everything
        summary = await self._api_wrapper("get", f"http://{self._host}/21port/status/summary")

        firmware = summary.get("firmwareVersion") or {}
        data["version"] = firmware.get("controlVersion", "")
        data["device_count"] = int(summary.get("deviceCount", 0))
        data["forge_status"] = summary.get("forgeStatus", "")
        pool_status = summary.get("poolStatus")
        data["pool_status"] = pool_status
        data["power_level"] = summary.get("powerLevel")
        data["power_consumption"] = summary.get("currentPowerConsumptionW")
        total_ghs = summary.get("totalHashrateGhs")
        data["total_hashrate"] = total_ghs / 1000.0 if total_ghs is not None else None
        data["pool_alive"] = pool_status == "alive" if pool_status is not None else None
        data["forge_reachable"] = data["forge_status"] in ("running", "running_no_main_loop", "paused")

        devices = summary.get("devices") or []
        for d in devices:
            ghs = d.get("hashrateGhs")
            d["hashrateThs"] = ghs / 1000.0 if ghs is not None else None
        data["mining_enabled"] = any(d.get("enabled") for d in devices)
        data["enable"] = data["mining_enabled"]
        data["devices"] = devices

        try:
            pool_list = await self._api_wrapper("get", f"http://{self._host}/21port/mining/poolConfig")
            data["pool_config"] = pool_list if isinstance(pool_list, list) else []
        except Exception as exception:
            LOGGER.debug("21port poolConfig fetch failed, defaulting to []: %s", exception)
            data["pool_config"] = []

        data["status_running"] = data["forge_status"] in ("running", "running_no_main_loop")
        return data

    async def async_set_enable(self, value: bool) -> None:
        await self._api_wrapper(
            "post",
            f"http://{self._host}/21port/mining/enable",
            data={"enabled": value},
        )

    async def async_set_device_enable(self, device_id: str, value: bool) -> None:
        await self._api_wrapper(
            "post",
            f"http://{self._host}/21port/mining/enable",
            data={"enabled": value, "minerId": device_id},
        )

    async def async_set_device_power_level(self, device_id: str, value: int) -> None:
        if not 0 <= value <= 4:
            raise HeaterControlApiClientError(f"Power level must be 0-4, got {value}")
        await self._api_wrapper(
            "post",
            f"http://{self._host}/21port/mining/powerLevel",
            data={"level": value, "minerId": device_id},
        )

    async def async_set_powerLevel(self, value: int) -> None:
        if not 0 <= value <= 4:
            raise HeaterControlApiClientError(f"Power level must be 0-4, got {value}")
        await self._api_wrapper(
            "post",
            f"http://{self._host}/21port/mining/powerLevel",
            data={"level": value},
        )

    async def _api_wrapper(
            self,
            method: str,
            url: str,
            data: dict | None = None,
            headers: dict | None = None,
    ) -> Any:
        """Get information from the API."""
        request_headers = {"Host": self._host}
        if headers:
            request_headers.update(headers)
        try:
            async with asyncio.timeout(10):
                response = await self._session.request(
                    method=method,
                    url=url,
                    headers=request_headers,
                    json=data,
                )
                LOGGER.debug("21port _api_wrapper => %s %s => status:%s", method.upper(), url, response.status)
                _verify_response_or_raise(response)
                responseType = "text"
                if "Content-Type" in response.headers:
                    if "application/json" in response.headers["Content-Type"]:
                        responseType = "json"
                if responseType == "json":
                    try:
                        ret = await response.json()
                    except (ValueError, aiohttp.ContentTypeError):
                        ret = await response.text()
                else:
                    ret = await response.text()
                LOGGER.debug("21port _api_wrapper => url:%s => response:%s", url, ret)
                return ret

        except TimeoutError as exception:
            LOGGER.debug("21port timeout on %s %s: %s", method.upper(), url, exception)
            msg = f"Timeout error fetching information - {exception}"
            raise HeaterControlApiClientCommunicationError(msg) from exception
        except (aiohttp.ClientError, socket.gaierror) as exception:
            LOGGER.debug("21port connection error on %s %s: %s", method.upper(), url, exception)
            msg = f"Error fetching information - {exception}"
            raise HeaterControlApiClientCommunicationError(msg) from exception
        except HeaterControlApiClientError as exception:
            LOGGER.debug("21port API error on %s %s: %s", method.upper(), url, exception)
            raise
        except Exception as exception:  # pylint: disable=broad-except
            LOGGER.exception("21port unexpected error on %s %s", method.upper(), url)
            msg = f"Something really wrong happened! - {exception}"
            raise HeaterControlApiClientError(msg) from exception
