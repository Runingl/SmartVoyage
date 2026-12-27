"""定时采集天气预报并写入 MySQL，只负责数据采集，不提供实时查询接口。

数据源优先级：和风 v1 → 中央气象台 → Open-Meteo。
配置来源：项目根目录 config.py；城市列表、数据库和调度参数均不在本文件硬编码。

运行方式（在项目根目录下）：
    python -m utils.spider_weather --once   # 按新鲜度判断采集一轮后退出
    python -m utils.spider_weather          # 采集一轮后常驻定时
    python -m utils.spider_weather --force  # 忽略新鲜度判断，强制重新采集
前置条件：.env 中设置 weather_source = db，否则脚本拒绝启动。
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import mysql.connector
import pytz
import requests

# 把项目根目录加入 sys.path，兼容 `python -m utils.spider_weather` 和直接运行本文件
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config
from create_logger import logger

cfg = Config()
TZ = pytz.timezone(cfg.weather_timezone)


def get_db_config():
    """从项目 Config 生成 mysql.connector 连接参数。"""
    host, user, password, database = cfg.get_mysql_config()
    return {
        "host": host,
        "port": cfg.db_port,
        "user": user,
        "password": password,
        "database": database,
        "connection_timeout": cfg.db_connect_timeout,
        "charset": "utf8mb4",
    }


def connect_db():
    """创建天气爬虫使用的 MySQL 连接。"""
    return mysql.connector.connect(**get_db_config())


# 中央气象台站点检索：先查这些省，避免每次扫全国。
NMC_PROVINCE_HINTS = {
    "北京": "ABJ",
    "上海": "ASH",
    "广州": "AGD",
    "成都": "ASC",
    "都江堰": "ASC",
    "乐山": "ASC",
    "德阳": "ASC",
    "绵阳": "ASC",
}
NMC_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.nmc.cn/",
    "Accept": "application/json,text/plain,*/*",
}
# 缓存键包含城市与省份提示，避免同名城市或不同提示之间互相污染
_nmc_station_cache: dict[tuple[str, str | None], str] = {}

WMO_WEATHER_TEXT = {
    0: "晴",
    1: "晴间多云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾",
    51: "小雨",
    53: "中雨",
    55: "大雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    80: "阵雨",
    81: "阵雨",
    82: "暴雨",
    95: "雷阵雨",
    96: "雷阵雨",
    99: "雷阵雨",
}


def _to_int(value):
    """把浮点或数字字符串收敛成整数，避免浮点写进 INT 列被 MySQL 静默四舍五入。"""
    if value is None or value == "":
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _wind_dir_text(degree) -> str:
    """把 0-360 风向角转成中文风向。"""
    if degree is None:
        return ""
    labels = ["北风", "东北风", "东风", "东南风", "南风", "西南风", "西风", "西北风"]
    return labels[int((float(degree) + 22.5) // 45) % 8]


def _nmc_clean(value):
    """中央气象台用 9999 表示缺测。"""
    if value is None or value == "":
        return None
    if value in (9999, 9999.0, "9999"):
        return None
    return value


def _nmc_get(url, params=None):
    response = requests.get(url, params=params, headers=NMC_HEADERS, timeout=15)
    response.raise_for_status()
    return response.json()


def resolve_nmc_station(city, province_hint=None):
    """按中文城市名解析中央气象台 stationid。

    stationid 是 5 位字母码（如北京 Wqsps），不是数字站号，必须走省份接口查。
    """
    hinted = province_hint or NMC_PROVINCE_HINTS.get(city)
    cache_key = (city, hinted)
    if cache_key in _nmc_station_cache:
        return _nmc_station_cache[cache_key]
    if hinted is None and (city, None) in _nmc_station_cache:
        return _nmc_station_cache[(city, None)]

    try:
        provinces = _nmc_get("https://www.nmc.cn/rest/province")
    except (requests.RequestException, json.JSONDecodeError, ValueError, TypeError) as exc:
        logger.warning("%s 中央气象台省份列表失败: %s", city, exc)
        return None

    ordered = []
    for item in provinces or []:
        code = (item or {}).get("code")
        if not code:
            continue
        if hinted and code == hinted:
            ordered.insert(0, code)
        else:
            ordered.append(code)

    for province_code in ordered:
        try:
            cities = _nmc_get(f"https://www.nmc.cn/rest/province/{province_code}")
        except (requests.RequestException, json.JSONDecodeError, ValueError, TypeError):
            continue
        for item in cities or []:
            name = (item or {}).get("city")
            station = (item or {}).get("code")
            if name and station:
                # 提示省份排在前面，因此同名城市优先命中更可能正确的那个
                _nmc_station_cache.setdefault((name, province_code), station)
                _nmc_station_cache.setdefault((name, None), station)
        if cache_key in _nmc_station_cache:
            return _nmc_station_cache[cache_key]
        if hinted and (city, None) in _nmc_station_cache:
            return _nmc_station_cache[(city, None)]

    logger.warning("%s 中央气象台未找到站点", city)
    return None


def parse_nmc_weather(payload):
    """把中央气象台 /rest/weather 响应对齐到统一的 daily 结构。"""
    data = (payload or {}).get("data") or {}
    predict = data.get("predict") or {}
    details = predict.get("detail") or []
    if not details:
        return None

    real = data.get("real") or {}
    sunrise_info = real.get("sunriseSunset") or {}
    real_weather = real.get("weather") or {}
    update_time = datetime.now(TZ).isoformat()

    rows = []
    for item in details:
        fx_date = item.get("date")
        if not fx_date:
            continue
        day = item.get("day") or {}
        night = item.get("night") or {}
        day_weather = day.get("weather") or {}
        night_weather = night.get("weather") or {}
        day_wind = day.get("wind") or {}
        night_wind = night.get("wind") or {}
        sunrise = None
        sunset = None
        raw_sunrise = sunrise_info.get("sunrise") or ""
        raw_sunset = sunrise_info.get("sunset") or ""
        if str(raw_sunrise).startswith(fx_date):
            sunrise = str(raw_sunrise)[11:16]
        if str(raw_sunset).startswith(fx_date):
            sunset = str(raw_sunset)[11:16]
        humidity = None
        real_publish = str(real.get("publish_time") or "")
        if real_publish.startswith(fx_date):
            humidity = _to_int(_nmc_clean(real_weather.get("humidity")))

        rows.append({
            "fxDate": fx_date,
            "sunrise": sunrise,
            "sunset": sunset,
            "moonrise": None,
            "moonset": None,
            "moonPhase": None,
            "moonPhaseIcon": None,
            "tempMax": _to_int(_nmc_clean(day_weather.get("temperature"))),
            "tempMin": _to_int(_nmc_clean(night_weather.get("temperature"))),
            "iconDay": str(_nmc_clean(day_weather.get("img")) or ""),
            "textDay": _nmc_clean(day_weather.get("info")) or "",
            "iconNight": str(_nmc_clean(night_weather.get("img")) or ""),
            "textNight": _nmc_clean(night_weather.get("info")) or "",
            "wind360Day": None,
            "windDirDay": _nmc_clean(day_wind.get("direct")) or "",
            "windScaleDay": _nmc_clean(day_wind.get("power")),
            "windSpeedDay": None,
            "wind360Night": None,
            "windDirNight": _nmc_clean(night_wind.get("direct")) or "",
            "windScaleNight": _nmc_clean(night_wind.get("power")),
            "windSpeedNight": None,
            "humidity": humidity,
            "precip": _nmc_clean(item.get("precipitation")),
            "pressure": None,
            "vis": None,
            "cloud": None,
            "uvIndex": None,
        })

    if not rows:
        return None
    return {
        "code": "200",
        "updateTime": update_time,
        "daily": rows,
        "source": "nmc",
    }


def fetch_weather_from_nmc(city):
    """从中央气象台拉取城市预报（官网 JSON，约 7 天）。"""
    try:
        station = resolve_nmc_station(city)
        if not station:
            return None
        payload = _nmc_get(
            "https://www.nmc.cn/rest/weather",
            params={"stationid": station},
        )
        if (payload or {}).get("code") not in (0, "0", None) and (payload or {}).get("msg") != "success":
            logger.warning("%s 中央气象台返回异常: %s", city, payload.get("msg"))
            return None
        parsed = parse_nmc_weather(payload)
        if not parsed:
            logger.warning("%s 中央气象台没有可用预报", city)
            return None
        logger.info("%s 已从中央气象台获取 %s 天预报", city, len(parsed.get("daily") or []))
        return parsed
    except requests.RequestException as exc:
        logger.warning("请求 %s 中央气象台失败: %s", city, exc)
        return None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("%s 中央气象台解析失败: %s", city, exc)
        return None


def fetch_weather_from_open_meteo(city, lat, lon):
    """用 Open-Meteo 免费接口按经纬度拉预报。

    免费接口最多约 16 天，字段对齐到统一的 daily 结构，后续入库逻辑不用改。
    """
    try:
        forecast = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": float(lat),
                "longitude": float(lon),
                "daily": ",".join([
                    "weather_code",
                    "temperature_2m_max",
                    "temperature_2m_min",
                    "precipitation_sum",
                    "relative_humidity_2m_mean",
                    "wind_speed_10m_max",
                    "wind_direction_10m_dominant",
                    "cloud_cover_mean",
                    "uv_index_max",
                    "sunrise",
                    "sunset",
                    "visibility_mean",
                ]),
                "forecast_days": 16,
                "timezone": cfg.weather_timezone,
            },
            timeout=15,
        )
        forecast.raise_for_status()
        daily = (forecast.json() or {}).get("daily") or {}
        dates = daily.get("time") or []
        rows = []
        for index, fx_date in enumerate(dates):
            code = (daily.get("weather_code") or [None])[index]
            text = WMO_WEATHER_TEXT.get(int(code) if code is not None else -1, "多云")
            wind_degree = (daily.get("wind_direction_10m_dominant") or [None])[index]
            wind_dir = _wind_dir_text(wind_degree)
            sunrise = (daily.get("sunrise") or [""])[index]
            sunset = (daily.get("sunset") or [""])[index]
            vis = (daily.get("visibility_mean") or [None])[index]
            rows.append({
                "fxDate": fx_date,
                "sunrise": sunrise[11:16] if sunrise else None,
                "sunset": sunset[11:16] if sunset else None,
                "moonrise": None,
                "moonset": None,
                "moonPhase": None,
                "moonPhaseIcon": None,
                "tempMax": _to_int((daily.get("temperature_2m_max") or [None])[index]),
                "tempMin": _to_int((daily.get("temperature_2m_min") or [None])[index]),
                "iconDay": str(code) if code is not None else None,
                "textDay": text,
                "iconNight": str(code) if code is not None else None,
                "textNight": text,
                "wind360Day": _to_int(wind_degree),
                "windDirDay": wind_dir,
                "windScaleDay": None,
                "windSpeedDay": _to_int((daily.get("wind_speed_10m_max") or [None])[index]),
                "wind360Night": _to_int(wind_degree),
                "windDirNight": wind_dir,
                "windScaleNight": None,
                "windSpeedNight": _to_int((daily.get("wind_speed_10m_max") or [None])[index]),
                "humidity": _to_int((daily.get("relative_humidity_2m_mean") or [None])[index]),
                "precip": (daily.get("precipitation_sum") or [None])[index],
                "pressure": None,
                "vis": _to_int(vis / 1000) if vis else None,
                "cloud": _to_int((daily.get("cloud_cover_mean") or [None])[index]),
                "uvIndex": _to_int((daily.get("uv_index_max") or [None])[index]),
            })
        logger.info("%s 已从 Open-Meteo 获取 %s 天预报", city, len(rows))
        return {
            "code": "200",
            "updateTime": datetime.now(TZ).isoformat(),
            "daily": rows,
        }
    except requests.RequestException as exc:
        logger.warning("请求 %s Open-Meteo 失败: %s", city, exc)
        return None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("%s Open-Meteo 解析失败: %s", city, exc)
        return None


# 和风 v1 的 moonPhase 是英文代码，转成表里其他数据源使用的中文名
MOON_PHASE_TEXT = {
    "new-moon": "新月",
    "waxing-crescent": "娥眉月",
    "first-quarter": "上弦月",
    "waxing-gibbous": "盈凸月",
    "full-moon": "满月",
    "waning-gibbous": "亏凸月",
    "last-quarter": "下弦月",
    "waning-crescent": "残月",
}

# 和风 v1 的风向是 16 方位英文代码
COMPASS_TEXT = {
    "n": "北风", "nne": "北东北风", "ne": "东北风", "ene": "东东北风",
    "e": "东风", "ese": "东东南风", "se": "东南风", "sse": "南东南风",
    "s": "南风", "ssw": "南西南风", "sw": "西南风", "wsw": "西西南风",
    "w": "西风", "wnw": "西西北风", "nw": "西北风", "nnw": "北西北风",
}

# 和风预报天数（1-30）
QWEATHER_DAYS = 7


def _qvalue(obj, *path, default=None):
    """按路径取嵌套值，任一层缺失就返回默认值。"""
    current = obj
    for key in path:
        if not isinstance(current, dict):
            return default
        current = current.get(key)
        if current is None:
            return default
    return current


def parse_qweather_daily(payload):
    """把和风 v1 /weather/v1/daily 响应归一化成统一的 daily 结构。

    """
    days = (payload or {}).get("days") or []
    rows = []
    for item in days:
        fx_date = (item.get("forecastStartTime") or "")[:10]
        if not fx_date:
            continue
        astro = item.get("astro") or {}
        day = item.get("daytime") or {}
        night = item.get("nighttime") or {}
        day_cond = day.get("condition") or {}
        night_cond = night.get("condition") or {}
        day_wind = day.get("wind") or {}
        night_wind = night.get("wind") or {}
        day_dir = day_wind.get("direction") or {}
        night_dir = night_wind.get("direction") or {}
        humidity = day.get("humidity")
        cloud = day.get("cloudCover")
        speed_day = _qvalue(day_wind, "speed", "value")
        speed_night = _qvalue(night_wind, "speed", "value")
        rows.append({
            "fxDate": fx_date,
            # astro 里的时间形如 2026-12-25T07:33+08:00，取 T 后面的时分
            "sunrise": (astro.get("sunrise") or "")[11:16] or None,
            "sunset": (astro.get("sunset") or "")[11:16] or None,
            "moonrise": (astro.get("moonrise") or "")[11:16] or None,
            "moonset": (astro.get("moonset") or "")[11:16] or None,
            "moonPhase": MOON_PHASE_TEXT.get(astro.get("moonPhase")),
            "moonPhaseIcon": None,  # v1 只给月相文字代码，没有图标编号
            "tempMax": _to_int(_qvalue(item, "temperatureMax", "value")),
            "tempMin": _to_int(_qvalue(item, "temperatureMin", "value")),
            "iconDay": day_cond.get("code") or "",
            "textDay": day_cond.get("text") or "",
            "iconNight": night_cond.get("code") or "",
            "textNight": night_cond.get("text") or "",
            "wind360Day": _to_int(day_dir.get("degree")),
            "windDirDay": COMPASS_TEXT.get(day_dir.get("compass"), ""),
            "windScaleDay": f"{day_wind.get('scale')}级" if day_wind.get("scale") is not None else None,
            # v1 风速是 m/s，表里统一按 km/h 存
            "windSpeedDay": _to_int(speed_day * 3.6) if speed_day is not None else None,
            "wind360Night": _to_int(night_dir.get("degree")),
            "windDirNight": COMPASS_TEXT.get(night_dir.get("compass"), ""),
            "windScaleNight": f"{night_wind.get('scale')}级" if night_wind.get("scale") is not None else None,
            "windSpeedNight": _to_int(speed_night * 3.6) if speed_night is not None else None,
            "humidity": _to_int(humidity * 100) if humidity is not None else None,
            "precip": _qvalue(day, "precipitation", "amount", "value"),
            "pressure": None,   # v1 daily 不提供气压
            "vis": None,        # v1 daily 不提供能见度
            "cloud": _to_int(cloud * 100) if cloud is not None else None,
            "uvIndex": _to_int(item.get("uvIndexMax")),
        })
    if not rows:
        return None
    return {
        "code": "200",
        "updateTime": datetime.now(TZ).isoformat(),
        "daily": rows,
        "source": "qweather",
    }


def fetch_weather_from_qweather(city, lat, lon):
    """从和风 v1 按经纬度拉每日预报，字段最全（含每天的日出日落与月相）。"""
    if not cfg.weather_api_key or not cfg.weather_api_base_url:
        return None
    url = f"{cfg.weather_api_base_url}/weather/v1/daily/{lat}/{lon}"
    try:
        response = requests.get(
            url,
            headers={"X-QW-Api-Key": cfg.weather_api_key},
            params={"days": QWEATHER_DAYS, "localTime": "true"},
            timeout=15,
        )
        response.raise_for_status()
        parsed = parse_qweather_daily(response.json())
        if not parsed:
            logger.warning("%s 和风天气没有可用预报", city)
            return None
        logger.info("%s 已从和风天气获取 %s 天预报", city, len(parsed["daily"]))
        return parsed
    except requests.RequestException as exc:
        logger.warning("请求 %s 和风天气失败: %s", city, exc)
        return None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("%s 和风天气解析失败: %s", city, exc)
        return None


def fetch_weather_data(city, lat, lon):
    """优先和风 v1（字段最全），其次中央气象台（约 7 天），最后 Open-Meteo（约 16 天）。"""
    data = fetch_weather_from_qweather(city, lat, lon)
    if data:
        return data
    logger.info("%s 和风天气不可用，改用中央气象台", city)
    data = fetch_weather_from_nmc(city)
    if data:
        return data
    logger.info("%s 中央气象台不可用，改用 Open-Meteo", city)
    return fetch_weather_from_open_meteo(city, lat, lon)


def get_latest_update_time(cursor, city):
    """返回指定城市在 weather_data 中最新的 update_time，无数据时返回 None。"""
    cursor.execute("SELECT MAX(update_time) FROM weather_data WHERE city = %s", (city,))
    result = cursor.fetchone()
    return result[0]


def should_update_data(latest_time, force_update=False, min_age_minutes=None):
    """按 update_time 判断数据是否需要更新。

    未配置间隔（<=0）时按自然日判断：只要最新数据不是今天的就更新，
    避免定时任务因秒级漂移而卡在 1440 分钟边界跳过一整天。
    """
    if force_update:
        return True
    if not latest_time:
        return True
    current_time = datetime.now(TZ)
    if latest_time.tzinfo is None:
        latest_time = TZ.localize(latest_time)
    else:
        latest_time = latest_time.astimezone(TZ)
    age_minutes = cfg.weather_interval_minutes if min_age_minutes is None else min_age_minutes
    if age_minutes <= 0:
        return latest_time.date() < current_time.date()
    return (current_time - latest_time).total_seconds() / 60 >= age_minutes


def store_weather_data(conn, cursor, city, data):
    """将归一化后的 daily 预报按 (city, fx_date) UPSERT 到 weather_data。

    同一城市的多天预报共用一个事务；任一天写入失败时回滚该城市本轮全部变更。
    """

    if not data or data.get("code") != "200":
        logger.warning("%s 数据无效，跳过存储。", city)
        return

    daily_data = data.get("daily", [])
    raw_update = data.get("updateTime") or datetime.now(TZ).isoformat()
    try:
        update_time = datetime.fromisoformat(str(raw_update).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        logger.warning("%s updateTime 格式异常，使用当前时间: %s", city, raw_update)
        update_time = datetime.now(TZ)
    if update_time.tzinfo is None:
        update_time = TZ.localize(update_time)
    update_time = update_time.astimezone(TZ).replace(tzinfo=None)

    # 先校验并解析全部日期，避免非法日期中途抛错导致事务状态不明确
    valid_days = []
    for day in daily_data:
        if not isinstance(day, dict):
            continue
        try:
            fx_date = datetime.strptime(str(day.get("fxDate") or ""), "%Y-%m-%d").date()
        except ValueError:
            logger.warning("%s 预报日期格式非法，跳过: %s", city, day.get("fxDate"))
            continue
        valid_days.append((fx_date, day))
    if not valid_days:
        logger.warning("%s 没有有效日期的预报数据，跳过存储。", city)
        return

    # 依赖 unique_city_date(city, fx_date) 去重；AS new 是 MySQL 8.0.20+ 的行别名写法。
    insert_query = """
                   INSERT INTO weather_data (city, fx_date, sunrise, sunset, moonrise, moonset, moon_phase,
                                             moon_phase_icon,
                                             temp_max, temp_min, icon_day, text_day, icon_night, text_night,
                                             wind360_day, wind_dir_day, wind_scale_day, wind_speed_day,
                                             wind360_night, wind_dir_night, wind_scale_night, wind_speed_night,
                                             precip, uv_index, humidity, pressure, vis, cloud, update_time)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                           %s, %s, %s, %s, %s, %s, %s) AS new
                   ON DUPLICATE KEY UPDATE sunrise          = new.sunrise,
                                           sunset           = new.sunset,
                                           moonrise         = new.moonrise,
                                           moonset          = new.moonset,
                                           moon_phase       = new.moon_phase,
                                           moon_phase_icon  = new.moon_phase_icon,
                                           temp_max         = new.temp_max,
                                           temp_min         = new.temp_min,
                                           icon_day         = new.icon_day,
                                           text_day         = new.text_day,
                                           icon_night       = new.icon_night,
                                           text_night       = new.text_night,
                                           wind360_day      = new.wind360_day,
                                           wind_dir_day     = new.wind_dir_day,
                                           wind_scale_day   = new.wind_scale_day,
                                           wind_speed_day   = new.wind_speed_day,
                                           wind360_night    = new.wind360_night,
                                           wind_dir_night   = new.wind_dir_night,
                                           wind_scale_night = new.wind_scale_night,
                                           wind_speed_night = new.wind_speed_night,
                                           precip           = new.precip,
                                           uv_index         = new.uv_index,
                                           humidity         = new.humidity,
                                           pressure         = new.pressure,
                                           vis              = new.vis,
                                           cloud            = new.cloud,
                                           update_time      = new.update_time \
                   """
    for fx_date, day in valid_days:
        values = (
            city,
            fx_date,
            day.get("sunrise"), day.get("sunset"),
            day.get("moonrise"), day.get("moonset"),
            day.get("moonPhase"), day.get("moonPhaseIcon"),
            day.get("tempMax"), day.get("tempMin"),
            day.get("iconDay"), day.get("textDay"),
            day.get("iconNight"), day.get("textNight"),
            day.get("wind360Day"), day.get("windDirDay"), day.get("windScaleDay"), day.get("windSpeedDay"),
            day.get("wind360Night"), day.get("windDirNight"), day.get("windScaleNight"), day.get("windSpeedNight"),
            day.get("precip"), day.get("uvIndex"),
            day.get("humidity"), day.get("pressure"),
            day.get("vis"), day.get("cloud"),
            update_time
        )
        try:
            cursor.execute(insert_query, values)
            logger.info("%s %s 数据写入/更新成功: %s, 影响行数: %s",
                        city, fx_date, day.get("textDay"), cursor.rowcount)
        except mysql.connector.Error as exc:
            logger.error("%s %s 数据库错误: %s", city, fx_date, exc)
            try:
                conn.rollback()
                logger.warning("%s 事务回滚。", city)
            except Exception:
                logger.exception("%s 事务回滚失败", city)
            return

    try:
        conn.commit()
        logger.info("%s 共写入 %s 天，事务已提交。", city, len(valid_days))
    except mysql.connector.Error as exc:
        logger.error("%s 提交事务失败: %s", city, exc)
        try:
            conn.rollback()
        except Exception:
            logger.exception("%s 提交失败后的回滚也失败", city)


def update_weather(force_update=False):
    """更新配置中的所有城市，并始终关闭数据库连接。

    每个城市先读取最新 update_time：无数据、超过新鲜度阈值或 force_update
    为 True 时才采集。数据源依次尝试和风 v1、中央气象台和 Open-Meteo，
    全部不可用时跳过该城市，不影响其他城市。
    """
    conn = None
    cursor = None
    try:
        conn = connect_db()
        cursor = conn.cursor()
    except Exception as exc:
        logger.exception("连接天气数据库失败，跳过本轮更新: %s", exc)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.exception("关闭天气数据库连接失败")
        return

    try:
        for info in cfg.weather_cities.values():
            city = str((info or {}).get("name") or "").strip()
            if not city:
                continue
            try:
                latest_time = get_latest_update_time(cursor, city)
                if not should_update_data(latest_time, force_update):
                    logger.info("%s 数据已为最新，无需更新。最新更新时间: %s", city, latest_time)
                    continue
                logger.info("开始更新 %s 天气数据...", city)
                data = fetch_weather_data(city, info.get("lat"), info.get("lon"))
                if data:
                    store_weather_data(conn, cursor, city, data)
                else:
                    logger.warning("%s 所有数据源均不可用，跳过。", city)
            except Exception as exc:
                # 单个城市失败不影响其他城市，异常也不能让常驻调度进程退出
                logger.exception("更新 %s 天气数据失败: %s", city, exc)
                try:
                    conn.rollback()
                except Exception:
                    logger.exception("%s 异常回滚失败", city)
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                logger.exception("关闭天气爬虫游标失败")
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.exception("关闭天气爬虫数据库连接失败")


def _safe_update_weather():
    """定时任务包装：捕获异常，避免调度循环因单次失败退出。"""
    try:
        update_weather()
    except Exception as exc:
        logger.exception("定时天气更新任务异常: %s", exc)


def setup_scheduler():
    """启动常驻采集循环；api 模式不启动任务，db 模式按配置定时执行。

    不依赖系统本地时区，时间判断统一按 config.weather_timezone（默认北京时间）。
    """
    if cfg.weather_source == "api":
        return

    interval = cfg.weather_interval_minutes
    if interval > 0:
        logger.info("天气爬虫已启动，每隔 %s 分钟更新一次。", interval)
        # main 已先执行过一轮，这里从下一个完整间隔开始调度
        next_run = time.monotonic() + interval * 60
        while True:
            try:
                now = time.monotonic()
                if now >= next_run:
                    _safe_update_weather()
                    next_run = time.monotonic() + interval * 60
                time.sleep(max(1, min(30, next_run - time.monotonic())))
            except Exception as exc:
                logger.exception("天气调度循环异常: %s", exc)
                time.sleep(30)

    try:
        target_time = datetime.strptime(cfg.weather_schedule_time, "%H:%M").time()
    except ValueError:
        logger.error(
            "weather_schedule_time 配置非法: %s，回退为 01:00", cfg.weather_schedule_time
        )
        target_time = datetime.strptime("01:00", "%H:%M").time()

    logger.info(
        "天气爬虫已启动，每天 %s（%s）更新一次。",
        target_time.strftime("%H:%M"),
        cfg.weather_timezone,
    )
    last_run_date = None
    while True:
        try:
            now = datetime.now(TZ)
            if now.time() >= target_time and last_run_date != now.date():
                last_run_date = now.date()
                _safe_update_weather()
        except Exception as exc:
            logger.exception("天气调度循环异常: %s", exc)
        time.sleep(30)


CREATE_WEATHER_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS weather_data
(
    id               INT AUTO_INCREMENT PRIMARY KEY,
    city             VARCHAR(50) NOT NULL COMMENT '城市名称',
    fx_date          DATE        NOT NULL COMMENT '预报日期',
    sunrise          TIME COMMENT '日出时间',
    sunset           TIME COMMENT '日落时间',
    moonrise         TIME COMMENT '月升时间',
    moonset          TIME COMMENT '月落时间',
    moon_phase       VARCHAR(20) COMMENT '月相名称',
    moon_phase_icon  VARCHAR(10) COMMENT '月相图标代码',
    temp_max         INT COMMENT '最高温度',
    temp_min         INT COMMENT '最低温度',
    icon_day         VARCHAR(10) COMMENT '白天天气图标代码',
    text_day         VARCHAR(20) COMMENT '白天天气描述',
    icon_night       VARCHAR(10) COMMENT '夜间天气图标代码',
    text_night       VARCHAR(20) COMMENT '夜间天气描述',
    wind360_day      INT COMMENT '白天风向360角度',
    wind_dir_day     VARCHAR(20) COMMENT '白天风向',
    wind_scale_day   VARCHAR(10) COMMENT '白天风力等级',
    wind_speed_day   INT COMMENT '白天风速 (km/h)',
    wind360_night    INT COMMENT '夜间风向360角度',
    wind_dir_night   VARCHAR(20) COMMENT '夜间风向',
    wind_scale_night VARCHAR(10) COMMENT '夜间风力等级',
    wind_speed_night INT COMMENT '夜间风速 (km/h)',
    precip           DECIMAL(5, 1) COMMENT '降水量 (mm)',
    uv_index         INT COMMENT '紫外线指数',
    humidity         INT COMMENT '相对湿度 (%)',
    pressure         INT COMMENT '大气压强 (hPa)',
    vis              INT COMMENT '能见度 (km)',
    cloud            INT COMMENT '云量 (%)',
    update_time      DATETIME COMMENT '数据更新时间',
    UNIQUE KEY unique_city_date (city, fx_date)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_unicode_ci COMMENT ='天气数据表'
"""


def ensure_weather_table():
    """保证 weather_data 表存在，便于单独启动爬虫。

    注意：mysql.connector 的连接上下文管理器只做 commit/rollback，不会 close 连接，
    这里显式关闭，避免连接泄漏。
    """
    conn = mysql.connector.connect(**get_db_config())
    cursor = None
    try:
        cursor = conn.cursor()
        cursor.execute(CREATE_WEATHER_TABLE_SQL)
        conn.commit()
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                logger.exception("关闭建表游标失败")
        try:
            conn.close()
        except Exception:
            logger.exception("关闭建表数据库连接失败")


def main(argv=None):
    """命令行入口：立刻拉一轮城市列表预报，可选常驻定时。"""
    import argparse

    parser = argparse.ArgumentParser(description="按城市列表爬取天气预报并写入本地 MySQL")
    parser.add_argument("--once", action="store_true", help="只执行一轮后退出（默认按新鲜度判断）")
    parser.add_argument("--force", action="store_true", help="忽略入库新鲜度判断，强制重新拉取")
    args = parser.parse_args(argv)

    if cfg.weather_source != "db":
        raise SystemExit(
            "天气爬虫只适用于数据库模式，请在 .env 中设置 weather_source = db"
        )

    logger.info("监控城市: %s", ", ".join(info["name"] for info in cfg.weather_cities.values()))
    try:
        ensure_weather_table()
    except Exception as exc:
        logger.exception("初始化天气数据表失败: %s", exc)
        raise SystemExit(1) from exc
    update_weather(force_update=args.force)
    if args.once:
        return
    setup_scheduler()


if __name__ == "__main__":
    main()
