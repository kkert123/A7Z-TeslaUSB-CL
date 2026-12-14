"""
TeslaUSB Neo Web - 位置检测模块

从 TeslaMate 页面解析车辆位置，结合 WiFi SSID 验证，提供准确的位置状态判断。

Features:
    - TeslaMate HTML 解析
    - TeslaMate API 认证 (自定义服务)
    - Token 持久化缓存（减少登录推送）
    - WiFi SSID 辅助验证
    - 位置变化回调机制
    - 容错与降级策略
"""

import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

import requests
from bs4 import BeautifulSoup

from utils.ssid_match import matches

logger = logging.getLogger(__name__)


def _dedup_ordered(values):
    """去重并**保留原顺序**。

    历史实现用 `set(...)`：既让 `list(...)[0]`（当"要切换到的 SSID"用）随
    PYTHONHASHSEED 漂移、可能取到连接名而非 SSID，也丢掉了配置里的优先级顺序。
    """
    out = []
    for v in (values or []):
        if isinstance(v, str) and v.strip() and v.strip() not in out:
            out.append(v.strip())
    return out


class LocationState(Enum):
    """位置状态枚举"""
    HOME = "home"
    AWAY = "away"
    UNKNOWN = "unknown"


@dataclass
class LocationInfo:
    """位置信息数据类"""
    state: LocationState
    raw_location: str  # TeslaMate 返回的原始位置文本
    wifi_connected: str
    needs_wifi_switch: bool
    confidence: float  # 置信度 (0-1)
    location_source: str = field(default="")  # 位置来源: teslamate/wifi/unknown
    
    def to_dict(self) -> dict:
        """转换为字典格式"""
        return {
            "state": self.state.value,
            "raw_location": self.raw_location,
            "wifi_connected": self.wifi_connected,
            "needs_wifi_switch": self.needs_wifi_switch,
            "confidence": self.confidence,
            "location_source": self.location_source,
        }


class LocationDetectionError(Exception):
    """位置检测异常基类"""
    pass


class TeslaMateConnectionError(LocationDetectionError):
    """TeslaMate 连接失败"""
    pass


class WifiDetectionError(LocationDetectionError):
    """WiFi 检测失败"""
    pass


class TeslaMateCustomAPI:
    """
    TeslaMate 自定义服务 API 封装
    
    支持通过 /login 获取 token，然后访问 /msg 获取车辆位置数据。
    Token 支持持久化缓存，减少频繁登录导致的微信推送。
    """
    
    # Token 默认有效期（秒），用于本地缓存判断
    TOKEN_CACHE_DURATION = 3600 * 23  # 23 小时，避免 JWT 24h 过期
    
    def __init__(self, base_url: str, password: str, token_cache_path: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.password = password
        self._token: Optional[str] = None
        self._token_expiry: float = 0.0
        
        # Token 缓存路径
        if token_cache_path:
            self._token_cache_path = Path(token_cache_path)
        else:
            # 默认保存到 /opt/teslausb-web/data/
            self._token_cache_path = Path("/opt/teslausb-web/data/.teslamate_token.json")
        
        # 尝试从缓存加载 token
        self._load_token_from_cache()
    
    def _get_cache_key(self) -> str:
        """生成缓存 key（基于 URL 和密码哈希）"""
        import hashlib
        key_data = f"{self.base_url}:{self.password}"
        return hashlib.sha256(key_data.encode()).hexdigest()[:16]
    
    # ── v0.3.1.67 / M114：token 缓存的并发安全 ─────────────────────
    # 现实约束：app.py / sentry_service / bg_preview_generator / notify-retry
    # （每次运行一个一次性进程）都会各自 init_location_detector()，
    # **多进程共享同一个缓存文件**，而旧实现是 open('w') + json.dump 直接写：
    # 'w' 先截断再从 offset 0 写，两个进程同时写时，后写的短内容盖不掉先写的尾巴，
    # 文件里就残留一个 '}' → 之后每次 json.load 都抛
    # "Extra data: line 8 column 1 (char 254)" → 认定"无缓存" → 每 30 秒重新登录
    # TeslaMate → TeslaMate 侧登录提醒刷屏（2026-11-03 真实事故）。
    # 修法：写用同目录 tmp + os.replace（原子替换，读者永远看不到半截文件）；
    #       读遇到坏文件则隔离留证后自愈，不再让它永久拖累每次登录。

    def _quarantine_cache(self, reason: Exception) -> None:
        """把损坏的缓存文件重命名留证，避免它继续拖累后续每次登录。

        隔离前二次校验：本进程读到坏内容之后，别的进程可能已经用原子替换
        写好了新文件——这时把好的文件也隔离走，会白白丢掉一个有效 token。
        """
        try:
            with open(self._token_cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                logger.info("token 缓存已被其他进程修复，跳过隔离")
                return
        except Exception:
            pass
        try:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bad = self._token_cache_path.with_name(
                f"{self._token_cache_path.name}.corrupt-{stamp}")
            os.replace(self._token_cache_path, bad)
            logger.warning(f"token 缓存文件已损坏（{reason}），已隔离为 {bad.name}")
        except Exception as e:
            logger.warning(f"token 缓存文件已损坏（{reason}），隔离失败: {e}")
            try:
                os.unlink(self._token_cache_path)
            except OSError:
                pass

    def _read_cache_dict(self) -> dict:
        """读取缓存字典；文件不存在或损坏一律返回 {}，损坏时隔离留证。"""
        if not self._token_cache_path.exists():
            return {}
        try:
            with open(self._token_cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"缓存根节点应为 dict，实际为 {type(data).__name__}")
            return data
        except (json.JSONDecodeError, ValueError) as e:
            self._quarantine_cache(e)
            return {}
        except OSError as e:
            logger.warning(f"读取 token 缓存失败: {e}")
            return {}

    def _write_cache_dict(self, cache: dict) -> None:
        """原子写缓存：同目录 mkstemp + os.replace，权限固定 0600。

        tmp 名必须全局唯一：**不能用 pid 拼接**——同进程内多个线程共享同一个
        pid，会互相截断同一个临时文件，等于把并发问题从进程间搬到线程间。
        """
        import tempfile

        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._token_cache_path.parent),
            prefix=self._token_cache_path.name + ".tmp.")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cache, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            # Linux 上 os.replace 原子且不受"目标被打开"影响；
            # Windows 上目标被并发读时会抛 PermissionError，故做几次短重试
            # （生产环境是 Debian，不会走到重试分支）。
            last_err = None
            for attempt in range(5):
                try:
                    os.replace(tmp, self._token_cache_path)
                    last_err = None
                    break
                except OSError as e:
                    last_err = e
                    time.sleep(0.01 * (attempt + 1))
            if last_err is not None:
                raise last_err
            os.chmod(self._token_cache_path, 0o600)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _load_token_from_cache(self) -> bool:
        """
        从本地缓存加载 token
        
        Returns:
            成功加载返回 True
        """
        try:
            if not self._token_cache_path.exists():
                return False
            
            cache = self._read_cache_dict()
            
            cache_key = self._get_cache_key()
            if cache_key not in cache:
                return False
            
            entry = cache[cache_key]
            expiry = entry.get('expiry', 0)
            
            # 检查 token 是否过期
            if time.time() < expiry:
                self._token = entry.get('token')
                self._token_expiry = expiry
                logger.debug(f"从缓存加载 TeslaMate token，有效期至 {time.ctime(expiry)}")
                return True
            else:
                logger.debug("缓存的 token 已过期")
                return False
                
        except Exception as e:
            logger.debug(f"加载 token 缓存失败: {e}")
            return False
    
    def _save_token_to_cache(self) -> bool:
        """
        保存 token 到本地缓存
        
        Returns:
            成功保存返回 True
        """
        try:
            # 确保目录存在
            self._token_cache_path.parent.mkdir(parents=True, exist_ok=True)
            
            cache = self._read_cache_dict()
            cache_key = self._get_cache_key()
            cache[cache_key] = {
                "token": self._token,
                "expiry": self._token_expiry,
                "created": time.time(),
            }
            self._write_cache_dict(cache)
            logger.debug("TeslaMate token 已缓存")
            return True
            
        except Exception as e:
            logger.warning(f"保存 token 缓存失败: {e}")
            return False
    
    def _clear_token_cache(self) -> None:
        """清除当前 token 缓存"""
        try:
            cache = self._read_cache_dict()
            cache_key = self._get_cache_key()
            if cache_key in cache:
                del cache[cache_key]
                self._write_cache_dict(cache)
                logger.debug("已清除 token 缓存")
        except Exception as e:
            logger.warning(f"清除 token 缓存失败: {e}")
    
    def login(self, force: bool = False) -> bool:
        """
        登录获取 JWT token
        
        如果缓存中有未过期的 token，会直接使用缓存，除非指定 force=True。
        
        Args:
            force: 强制重新登录，忽略缓存
            
        Returns:
            成功返回 True，失败返回 False
        """
        # 检查缓存的 token 是否仍有效
        if not force and self._token and time.time() < self._token_expiry:
            logger.debug("使用缓存的 token（未过期）")
            return True
        
        try:
            url = f"{self.base_url}/login"
            data = {
                "password": self.password,
                "publicIp": "127.0.0.1"  # 兼容自定义服务
            }
            
            resp = requests.post(url, json=data, timeout=10)
            if resp.status_code == 200:
                result = resp.json()
                self._token = result.get("token")
                if self._token:
                    # 设置 token 过期时间（23 小时后）
                    self._token_expiry = time.time() + self.TOKEN_CACHE_DURATION
                    # 保存到缓存
                    self._save_token_to_cache()
                    if force:
                        logger.info("TeslaMate 重新登录成功")
                    else:
                        logger.info("TeslaMate 登录成功（token 已缓存）")
                    return True
            else:
                logger.warning(f"登录失败: {resp.status_code} - {resp.text[:200]}")
                
        except Exception as e:
            logger.error(f"登录请求失败: {e}")
        
        return False
    
    def get_token(self, force_refresh: bool = False) -> Optional[str]:
        """
        获取有效的 token
        
        Args:
            force_refresh: 强制刷新 token
            
        Returns:
            有效的 token 字符串，失败返回 None
        """
        if force_refresh or not self._token or time.time() >= self._token_expiry:
            if not self.login(force=force_refresh):
                return None
        return self._token
    
    def get_vehicle_data(self) -> Optional[dict]:
        """
        获取车辆实时数据（包含位置）
        
        使用 /msg 端点获取 raw_data，其中包含 ui_current_address。
        自动处理 token 过期和刷新。
        
        Returns:
            raw_data 字典，失败返回 None
        """
        # 获取有效 token（优先使用缓存）
        token = self.get_token()
        if not token:
            return None
        
        try:
            url = f"{self.base_url}/msg"
            headers = {"Authorization": f"Bearer {token}"}
            
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code == 200:
                data = resp.json()
                # 返回 raw_data，其中包含位置信息
                raw = data.get("raw_data")
                if raw is None:
                    # 服务端响应结构变更时留线索，避免静默失效（M62）
                    logger.warning(f"/msg 返回 200 但无 raw_data，顶层键: {sorted(data.keys())}")
                return raw
            elif resp.status_code == 401:
                # Token 过期，清除缓存并重新登录
                logger.warning("Token 无效，清除缓存并重新登录...")
                self._token = None
                self._clear_token_cache()
                # 递归重试一次
                token = self.get_token(force_refresh=True)
                if token:
                    headers = {"Authorization": f"Bearer {token}"}
                    resp = requests.get(url, headers=headers, timeout=10)
                    if resp.status_code == 200:
                        data = resp.json()
                        raw = data.get("raw_data")
                        if raw is None:
                            logger.warning(f"/msg 返回 200 但无 raw_data，顶层键: {sorted(data.keys())}")
                        return raw
            else:
                logger.warning(f"获取车辆数据失败: {resp.status_code}")
                
        except Exception as e:
            logger.error(f"获取车辆数据失败: {e}")
        
        return None
    
    @staticmethod
    def _clean_value(v):
        """服务端会把 nil 序列化为字符串 'nil'，统一视为空"""
        if v is None:
            return None
        if isinstance(v, str):
            v = v.strip()
            if not v or v.lower() == "nil":
                return None
        return v

    def get_location(self) -> Optional[str]:
        """
        获取车辆当前位置地址

        取数优先级（M62，2026-09-05 实测）：
        1. /msg raw_data.ui_current_address —— 服务端历史字段，恢复时优先
        2. /api/dashboard drives_list[0] 上次行程终点 —— 服务端已不下发地址时的主来源，
           围栏内为围栏名、围栏外为 TeslaMate 逆地理的实际地址
        3. /msg 坐标兜底（GPS:lat,lng）—— 仅作展示，check_location 不做关键词判定

        Returns:
            位置地址字符串，失败返回 None
        """
        raw_data = self.get_vehicle_data()

        # 1) 服务端地址字段
        address = self._clean_value(raw_data.get("ui_current_address")) if isinstance(raw_data, dict) else None
        if address:
            return address

        # 2) 上次行程终点
        trip_end = self.get_last_trip_end()
        if trip_end:
            return trip_end

        # 3) 坐标兜底（location 可能是 JSON 字符串而非 dict）
        if isinstance(raw_data, dict):
            location = raw_data.get("location")
            if isinstance(location, str):
                try:
                    location = json.loads(location)
                except (ValueError, TypeError):
                    location = None
            if isinstance(location, dict):
                lat = self._clean_value(location.get("latitude"))
                lng = self._clean_value(location.get("longitude"))
                if lat and lng:
                    return f"GPS:{lat},{lng}"
            lat = self._clean_value(raw_data.get("latitude"))
            lng = self._clean_value(raw_data.get("longitude"))
            if lat and lng:
                return f"GPS:{lat},{lng}"

        return None

    def get_last_trip_end(self) -> Optional[str]:
        """
        从 /api/dashboard 的 drives_list[0].desc 提取上次行程终点作为车辆位置

        desc 格式为"起点 → 终点"（围栏内为围栏名，围栏外为实际地址）。
        复用 get_token() 的缓存 token，不额外触发登录。

        Returns:
            终点位置文本，无行程/格式异常返回 None
        """
        token = self.get_token()
        if not token:
            return None

        try:
            url = f"{self.base_url}/api/dashboard"
            headers = {"Authorization": f"Bearer {token}"}
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code != 200:
                logger.debug(f"/api/dashboard 返回 {resp.status_code}，跳过行程终点")
                return None
            data = (resp.json() or {}).get("data") or {}
            drives = data.get("drives_list") or []
            if not drives:
                return None
            desc = drives[0].get("desc") or ""
            if "→" not in desc:
                return None
            end = desc.split("→")[-1].strip()
            return end or None
        except Exception as e:
            logger.debug(f"获取上次行程终点失败: {e}")
            return None
    
    def get_states(self) -> Optional[dict]:
        """
        获取服务配置状态（兼容性保留）
        
        Returns:
            状态字典，失败返回 None
        """
        token = self.get_token()
        if not token:
            return None
        
        try:
            url = f"{self.base_url}/states"
            headers = {"Authorization": f"Bearer {token}"}
            
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code == 200:
                return resp.json()
            elif resp.status_code == 401:
                # Token 过期，清除缓存并刷新
                self._token = None
                self._clear_token_cache()
                token = self.get_token(force_refresh=True)
                if token:
                    headers = {"Authorization": f"Bearer {token}"}
                    resp = requests.get(url, headers=headers, timeout=10)
                    if resp.status_code == 200:
                        return resp.json()
            else:
                logger.warning(f"获取状态失败: {resp.status_code}")
                
        except Exception as e:
            logger.error(f"获取状态失败: {e}")
        
        return None
    
    def get_location_from_states(self, states: dict) -> Optional[str]:
        """
        从 states 数据中解析位置信息（兼容性保留）
        
        注意：此服务的 states 端点不包含位置信息，
        请使用 get_location() 方法获取位置。
        
        Returns:
            位置字符串，未找到返回 None
        """
        # states 端点不包含位置信息
        return None


class LocationDetector:
    """
    位置检测器 - 基于 TeslaMate API（主） + WiFi 验证（辅）
    
    优先使用 TeslaMate API 获取实时位置，WiFi SSID 作为辅助验证。
    
    Args:
        teslamate_url: TeslaMate 页面地址
        home_location: 家的位置标识（用于关键词匹配）
        home_wifi_ssids: 家庭 WiFi SSID 列表（辅助验证）
        hotspot_ssids: 热点 SSID 列表（可选）
        wifi_interface: WiFi 接口名（默认 wlan0）
        poll_interval: 轮询间隔（秒，默认 60）
        auth_password: TeslaMate 认证密码（用于自定义服务的 /login）
        use_custom_api: 是否使用自定义 TeslaMate API（默认 True）
        token_cache_path: Token 缓存文件路径（默认 /opt/teslausb-web/data/.teslamate_token.json）
    """
    
    DEFAULT_TIMEOUT = 10  # TeslaMate 请求超时
    WIFI_RETRY_COUNT = 3  # WiFi 检测重试次数
    
    def __init__(
        self,
        teslamate_url: str = "http://100.64.0.11:7777/",
        home_location: str = "家",
        home_wifi_ssids: Optional[list[str]] = None,
        hotspot_ssids: Optional[list[str]] = None,
        wifi_interface: str = "wlan0",
        poll_interval: int = 60,
        auth_password: Optional[str] = None,
        use_custom_api: bool = True,
        token_cache_path: Optional[str] = None,
    ):
        self.teslamate_url = teslamate_url.rstrip("/")
        self.home_location = home_location
        self.home_wifi_ssids = _dedup_ordered(home_wifi_ssids)
        self.hotspot_ssids = _dedup_ordered(hotspot_ssids)
        self.wifi_interface = wifi_interface
        self.poll_interval = poll_interval
        self.auth_password = auth_password
        self.use_custom_api = use_custom_api
        self.token_cache_path = token_cache_path
        
        self._session: Optional[requests.Session] = None
        self._custom_api: Optional[TeslaMateCustomAPI] = None
        self._last_location: Optional[LocationInfo] = None
        self._on_location_change: Optional[Callable[[LocationInfo, LocationInfo], None]] = None
        self._on_wifi_switch_needed: Optional[Callable[[str, str], None]] = None
        # v0.3.1.101 / M170：「建议切换」日志去重（同一 state+当前SSID 10 分钟一条）。
        # 此前每 30s 一条 → 2026-12-14 实测 489 条/天，且没有任何消费者（纯噪音）。
        self._switch_log_last: dict = {}
        
        # 初始化自定义 API（如果启用）
        if self.use_custom_api and self.auth_password:
            self._custom_api = TeslaMateCustomAPI(
                self.teslamate_url, 
                self.auth_password,
                token_cache_path=self.token_cache_path
            )
    
    def set_callbacks(
        self,
        on_location_change: Optional[Callable[[LocationInfo, LocationInfo], None]] = None,
        on_wifi_switch_needed: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        """
        设置回调函数
        
        Args:
            on_location_change: 位置变化回调 (新位置, 旧位置)
            on_wifi_switch_needed: 需要切换 WiFi 回调 (目标 SSID, 当前 SSID)
        """
        self._on_location_change = on_location_change
        self._on_wifi_switch_needed = on_wifi_switch_needed
    
    def _get_session(self) -> requests.Session:
        """获取带认证的 session（传统 HTML 解析方式）"""
        if self._session is None:
            self._session = requests.Session()
            
            # 如果需要认证（传统方式）
            if self.auth_password and not self.use_custom_api:
                logger.debug("尝试 TeslaMate 传统认证...")
                try:
                    # TeslaMate 使用表单登录
                    login_url = f"{self.teslamate_url}/signin"
                    auth_url = f"{self.teslamate_url}/api/authenticate"
                    
                    # 首先获取登录页面，提取 CSRF token（如果有）
                    login_page = self._session.get(
                        login_url,
                        timeout=self.DEFAULT_TIMEOUT,
                    )
                    
                    # 尝试表单登录
                    response = self._session.post(
                        login_url,
                        data={
                            "_csrf_token": "",
                            "password": self.auth_password,
                        },
                        timeout=self.DEFAULT_TIMEOUT,
                        allow_redirects=True,
                    )
                    
                    # 检查登录是否成功（页面重定向到主页或没有登录表单）
                    if response.status_code == 200:
                        if self._is_authenticated(response.text):
                            logger.info("TeslaMate 表单认证成功")
                        else:
                            # 尝试 JSON API 认证
                            response = self._session.post(
                                auth_url,
                                json={"password": self.auth_password},
                                timeout=self.DEFAULT_TIMEOUT,
                            )
                            if response.status_code in [200, 201, 204]:
                                logger.info("TeslaMate API 认证成功")
                            else:
                                logger.warning(f"TeslaMate 认证失败: {response.status_code}")
                    else:
                        logger.warning(f"TeslaMate 认证请求失败: {response.status_code}")
                        
                except Exception as e:
                    logger.warning(f"TeslaMate 认证请求失败: {e}")
        
        return self._session
    
    def _is_authenticated(self, response_text: str) -> bool:
        """检查响应是否表示已认证（没有登录表单，而非简单关键词匹配）。
        
        仅检测登录表单/页面特征，避免把页面中正常的 CSS/JS 含 "password" 
        字样误判为未认证。
        """
        # 明确的登录表单特征（不是泛关键词）
        login_form_indicators = [
            '<form action="/signin"',
            '<form action="/login"',
            'name="password"',
            'id="password"',
            'placeholder="密码"',
            'placeholder="Password"',
        ]
        for indicator in login_form_indicators:
            if indicator.lower() in response_text.lower():
                return False
        return True
    
    def fetch_location_from_teslamate(self) -> str:
        """
        从 TeslaMate 获取位置信息
        
        策略顺序：
        1. Custom API（/login + /msg）
        2. 无认证直连（页面可能不需要密码）
        3. 表单认证 + HTML 解析
        4. 全部失败 → 返回 "unknown"，WiFi 接管
        
        Returns:
            位置文本或 "unknown"
        """
        # ── 策略 1: Custom API ──
        if self.use_custom_api and self._custom_api:
            try:
                location = self._custom_api.get_location()
                if location:
                    logger.info(f"TeslaMate API 位置: '{location}'")
                    return location
                logger.debug("TeslaMate API 未返回位置")
            except Exception as e:
                logger.info(f"TeslaMate API 不可用: {e}，尝试其他方式")
        
        # ── 策略 2: 无认证直连（很多 TeslaMate 实例不需要密码） ──
        try:
            session = requests.Session()
            response = session.get(
                self.teslamate_url,
                timeout=self.DEFAULT_TIMEOUT,
                headers={"Accept": "text/html"},
                allow_redirects=True,
            )
            response.raise_for_status()
            html_text = response.text
            
            # 如果页面不需要登录，直接解析位置
            if self._is_authenticated(html_text):
                location = self._parse_location_html(html_text)
                if location:
                    logger.info(f"TeslaMate 无认证直连成功: '{location}'")
                    return location
            
            # 需要登录 → 尝试认证
            logger.info("TeslaMate 需要登录认证，尝试认证...")
        except requests.RequestException as e:
            logger.info(f"TeslaMate 直连失败: {e}，尝试认证...")
        
        # ── 策略 3: 表单认证 + HTML 解析 ──
        try:
            session = self._get_session()
            if session is None:
                logger.warning("无法创建 TeslaMate 认证 session")
                return "unknown"
            
            response = session.get(
                self.teslamate_url,
                timeout=self.DEFAULT_TIMEOUT,
                headers={"Accept": "text/html"},
            )
            response.raise_for_status()
            html_text = response.text
            
            if self._is_authenticated(html_text):
                location = self._parse_location_html(html_text)
                if location:
                    logger.info(f"TeslaMate 认证后位置: '{location}'")
                    return location
                logger.warning("TeslaMate 认证成功但未找到位置信息")
                return "unknown"
            
            # 如果有密码，再试一次重认证
            if self.auth_password:
                self._session = None
                session = self._get_session()
                response = session.get(
                    self.teslamate_url,
                    timeout=self.DEFAULT_TIMEOUT,
                    headers={"Accept": "text/html"},
                )
                html_text = response.text
                if self._is_authenticated(html_text):
                    location = self._parse_location_html(html_text)
                    if location:
                        logger.info(f"TeslaMate 重认证后位置: '{location}'")
                        return location
            
            logger.warning("TeslaMate 页面认证或地址解析失败，将使用 WiFi 定位")
        except requests.RequestException as e:
            logger.warning(f"TeslaMate 认证请求失败: {e}")
        except Exception as e:
            logger.error(f"TeslaMate 认证异常: {e}")
        
        return "unknown"
    
    def _parse_location_html(self, html_text: str) -> Optional[str]:
        """从 TeslaMate HTML 页面解析位置文本"""
        # 正则匹配 "停放位置：xxx"
        match = re.search(r"停放位置[：:]\s*([^<\n,]+)", html_text, re.U)
        if match:
            return match.group(1).strip()
        
        # BeautifulSoup 解析
        try:
            soup = BeautifulSoup(html_text, "html.parser")
            for elem in soup.find_all(string=re.compile("停放位置")):
                parent = elem.parent
                if parent:
                    text = parent.get_text(strip=True)
                    m = re.search(r"停放位置[：:]\s*(.+)", text)
                    if m:
                        return m.group(1).strip()[:50]
        except Exception:
            pass
        
        return None
    
    def get_current_wifi(self) -> str:
        """
        获取当前连接的 WiFi SSID
        
        Returns:
            SSID 名称，未连接返回空字符串
            
        Raises:
            WifiDetectionError: WiFi 检测失败
        """
        for attempt in range(self.WIFI_RETRY_COUNT):
            try:
                # 方法 1: 使用 nmcli
                result = subprocess.run(
                    ["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                
                if result.returncode == 0:
                    for line in result.stdout.splitlines():
                        parts = line.split(":")
                        if len(parts) >= 2 and parts[0] == "yes":
                            ssid = parts[1].strip()
                            if ssid:
                                logger.debug(f"当前 WiFi (nmcli): '{ssid}'")
                                return ssid
                
                # 方法 2: 使用 iw
                result = subprocess.run(
                    ["iw", "dev", self.wifi_interface, "link"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                
                if result.returncode == 0:
                    match = re.search(r"SSID:\s*(.+)", result.stdout)
                    if match:
                        ssid = match.group(1).strip()
                        logger.debug(f"当前 WiFi (iw): '{ssid}'")
                        return ssid
                
                # 方法 3: 使用 wpa_cli
                result = subprocess.run(
                    ["wpa_cli", "-i", self.wifi_interface, "status"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                
                if result.returncode == 0:
                    match = re.search(r"^ssid=(.+)$", result.stdout, re.MULTILINE)
                    if match:
                        ssid = match.group(1).strip()
                        logger.debug(f"当前 WiFi (wpa_cli): '{ssid}'")
                        return ssid
                
                if attempt < self.WIFI_RETRY_COUNT - 1:
                    logger.debug(f"WiFi 检测重试 {attempt + 1}/{self.WIFI_RETRY_COUNT}")
                    import time
                    time.sleep(0.5)
                    
            except subprocess.TimeoutExpired:
                logger.warning(f"WiFi 检测超时 (尝试 {attempt + 1})")
            except Exception as e:
                logger.warning(f"WiFi 检测异常 (尝试 {attempt + 1}): {e}")
        
        raise WifiDetectionError(f"无法检测当前 WiFi（已重试 {self.WIFI_RETRY_COUNT} 次）")
    
    def check_location(self) -> LocationInfo:
        """
        检查当前位置状态
        
        优先使用 TeslaMate API 获取位置，WiFi SSID 作为辅助验证。
        TeslaMate 为主，WiFi 为辅。
        
        Returns:
            LocationInfo 位置信息对象
        """
        # 获取 TeslaMate 位置（主检测）
        raw_location = "unknown"
        teslamate_available = False
        location_source = "unknown"
        
        # 仅当 TeslaMate URL 已配置且非默认地址时才尝试
        if self.teslamate_url and self.teslamate_url.startswith('http'):
            try:
                raw_location = self.fetch_location_from_teslamate()
                teslamate_available = raw_location != "unknown"
                location_source = "teslamate" if teslamate_available else "unknown"
            except TeslaMateConnectionError:
                raw_location = "unknown"
                teslamate_available = False
                location_source = "unknown"
                logger.warning("TeslaMate 不可用，降级到 WiFi 检测")
        
        # 获取当前 WiFi（辅助验证）
        try:
            current_wifi = self.get_current_wifi()
        except WifiDetectionError:
            current_wifi = ""
            logger.warning("WiFi 检测失败，位置判断可能不准确")
        
        # 判断位置状态（TeslaMate 为主）
        is_home = False
        confidence = 0.5
        # GPS 坐标文本不参与家关键词判定（坐标在自家院内也会被判"外出"），
        # 交由 WiFi SSID 仲裁（M62）
        gps_only = teslamate_available and raw_location.startswith("GPS:")

        # 优先判断：TeslaMate 位置包含家关键词
        if teslamate_available and not gps_only:
            # 从配置的 home_location 中拆分多关键词（逗号分隔）；保留硬编码作为兜底
            config_keywords = [kw.strip() for kw in self.home_location.split(",") if kw.strip()]
            home_keywords = config_keywords + ["家", "乐清", "象阳", "高园村"]
            # 去重保序
            seen = set()
            home_keywords = [kw for kw in home_keywords if not (kw in seen or seen.add(kw))]
            if any(kw in raw_location for kw in home_keywords if kw):
                is_home = True
                confidence = 0.9
                logger.info(f"TeslaMate 判定在家: '{raw_location}'")
            else:
                # TeslaMate 显示外出
                is_home = False
                confidence = 0.9
                logger.info(f"TeslaMate 判定外出: '{raw_location}'")
        elif gps_only:
            logger.info(f"TeslaMate 仅提供坐标，位置判定交由 WiFi 仲裁: '{raw_location}'")
        
        # WiFi 辅助验证
        if matches([current_wifi], self.home_wifi_ssids):
            if is_home:
                confidence = 1.0  # TeslaMate + WiFi 都确认在家
                location_source = "teslamate+wifi"
            elif not teslamate_available or gps_only:
                # TeslaMate 不可用或仅有坐标，使用 WiFi 判断
                is_home = True
                confidence = 0.7
                location_source = "wifi"
                logger.info("WiFi 确认在家 (TeslaMate 无地址)")
            else:
                # TeslaMate 显示外出但连了家里 WiFi（可能是 TeslaMate 延迟）
                logger.info("WiFi 确认在家，但 TeslaMate 位置不匹配（可能延迟）")
        elif matches([current_wifi], self.hotspot_ssids):
            if not is_home:
                confidence = 0.8  # 使用热点，大概率外出
                if not teslamate_available:
                    location_source = "wifi"
        
        # 确定状态
        if is_home:
            state = LocationState.HOME
        elif (raw_location != "unknown" and not gps_only) or current_wifi:
            # 仅坐标不足以判定外出（在家/在外坐标无法区分），无 WiFi 证据时保持 UNKNOWN
            state = LocationState.AWAY
        else:
            state = LocationState.UNKNOWN
            confidence = 0.0
            location_source = "unknown"
        
        # 判断是否需要切换 WiFi
        needs_switch = False
        if state == LocationState.HOME and not matches([current_wifi], self.home_wifi_ssids):
            if self.home_wifi_ssids:  # 有配置家庭 WiFi
                needs_switch = True
                self._log_switch_suggest(
                    "在家但连接了非家庭 WiFi '%s'，建议切换" % current_wifi,
                    key=("home", current_wifi))
        elif state == LocationState.AWAY and matches([current_wifi], self.home_wifi_ssids):
            if self.hotspot_ssids:  # 有配置热点
                needs_switch = True
                self._log_switch_suggest(
                    "外出但连接了家庭 WiFi '%s'，建议切换到热点" % current_wifi,
                    key=("away", current_wifi))
        
        location_info = LocationInfo(
            state=state,
            raw_location=raw_location,
            wifi_connected=current_wifi,
            needs_wifi_switch=needs_switch,
            confidence=confidence,
            location_source=location_source,
        )
        
        # 触发位置变化回调
        if self._last_location and self._last_location.state != state:
            logger.info(f"位置变化: {self._last_location.state.value} -> {state.value}")
            if self._on_location_change:
                try:
                    self._on_location_change(location_info, self._last_location)
                except Exception as e:
                    logger.error(f"位置变化回调异常: {e}", exc_info=True)
        
        # 触发 WiFi 切换回调
        if needs_switch and self._on_wifi_switch_needed:
            target_ssid = (
                self.home_wifi_ssids[0] if state == LocationState.HOME and self.home_wifi_ssids
                else self.hotspot_ssids[0] if self.hotspot_ssids
                else ""
            )
            if target_ssid:
                try:
                    self._on_wifi_switch_needed(target_ssid, current_wifi)
                except Exception as e:
                    logger.error(f"WiFi 切换回调异常: {e}", exc_info=True)
        
        self._last_location = location_info
        self._persist_location_state(location_info)
        return location_info
    
    def _log_switch_suggest(self, msg: str, key: tuple, window: float = 600.0) -> None:
        """「建议切换」日志去重（v0.3.1.101 / M170）。

        本字段（`needs_wifi_switch`）当前**没有消费者**，实际切换由 `wifi_service`
        按 `data/location_state.json` 自己决定；所以这里逐轮打印毫无价值，只会
        把日志刷到 489 条/天。同一 (状态, 当前 SSID) 组合 window 秒内只打一条。
        """
        now = time.time()
        last = self._switch_log_last.get(key, 0.0)
        if now - last < window:
            return
        self._switch_log_last[key] = now
        logger.info(msg)

    def _persist_location_state(self, info) -> None:
        """位置状态落盘（M69）：供 wifi_service 等独立进程读取，
        免去它们各自直连 TeslaMate 的开销与登录副作用。"""
        try:
            state_file = Path("/opt/radxa_data/teslausb/data/location_state.json")
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps({
                "state": info.state.value if hasattr(info.state, "value") else str(info.state),
                "raw_location": info.raw_location or "",
                "wifi_connected": info.wifi_connected or "",
                "ts": int(time.time()),
            }, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            logger.debug(f"位置状态落盘失败: {e}")

    def get_recommended_wifi(self) -> Optional[str]:
        """
        获取推荐的 WiFi SSID
        
        根据当前位置返回应该连接的 WiFi。
        
        Returns:
            推荐的 SSID，如无推荐返回 None
        """
        if not self._last_location:
            return None
        
        if self._last_location.state == LocationState.HOME:
            return self.home_wifi_ssids[0] if self.home_wifi_ssids else None
        elif self._last_location.state == LocationState.AWAY:
            return self.hotspot_ssids[0] if self.hotspot_ssids else None
        
        return None


# 单例实例（便于全局使用）
_location_detector: Optional["LocationDetector"] = None


def get_location_detector() -> "LocationDetector":
    """获取全局位置检测器实例"""
    global _location_detector
    if _location_detector is None:
        _location_detector = LocationDetector()
    return _location_detector


def init_location_detector(config: dict) -> "LocationDetector":
    """
    使用配置初始化位置检测器
    
    Args:
        config: 配置字典，包含 teslamate_url, home_location, home_wifi_ssids 等
        
    Returns:
        LocationDetector 实例
    """
    global _location_detector
    _location_detector = LocationDetector(
        teslamate_url=config.get("teslamate_url", "http://100.64.0.11:7777/"),
        home_location=config.get("home_location", "家"),
        home_wifi_ssids=config.get("home_wifi_ssids", []),
        hotspot_ssids=config.get("hotspot_ssids", []),
        wifi_interface=config.get("wifi_interface", "wlan0"),
        poll_interval=config.get("location_poll_interval", 60),
        auth_password=config.get("teslamate_password"),
        token_cache_path=config.get("token_cache_path"),
    )
    return _location_detector


def clear_token_cache(cache_path: str = "/opt/teslausb-web/data/.teslamate_token.json") -> bool:
    """
    清除 TeslaMate token 缓存
    
    用于手动清除缓存或调试。
    
    Args:
        cache_path: token 缓存文件路径
        
    Returns:
        成功清除返回 True
    """
    try:
        path = Path(cache_path)
        if path.exists():
            path.unlink()
            logger.info(f"Token 缓存已清除: {cache_path}")
            return True
        return False
    except Exception as e:
        logger.error(f"清除 token 缓存失败: {e}")
        return False
