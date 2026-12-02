"""
Float Monitor - Widget giám sát hệ thống nổi trên màn hình cho Windows.

Hiển thị CPU, RAM, Disk, Network và Nhiệt độ/GPU dưới dạng các vòng gauge
neon trong suốt, luôn nổi trên cùng, có thể kéo thả tự do.

Yêu cầu: Python 3.9+, PySide6, psutil
    pip install -r requirements.txt

Chạy:  pythonw float_monitor.py   (hoặc double-click run.bat)
"""

from __future__ import annotations

import json
import ctypes
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

try:
    import psutil
except ImportError:  # pragma: no cover
    sys.exit(
        "Thiếu thư viện 'psutil'. Chạy:  pip install -r requirements.txt"
    )

from PySide6.QtCore import Qt, QTimer, QPointF, QRectF
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QFont,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QMenu,
    QSystemTrayIcon,
    QWidget,
)


# --------------------------------------------------------------------------- #
#  Cấu hình & lưu trạng thái
# --------------------------------------------------------------------------- #
APP_NAME = "FloatMonitor"
IS_WINDOWS = sys.platform.startswith("win")


def mute_windows_error_dialogs() -> None:
    """Chặn hộp thoại 'Application Error' của Windows khi tiến trình con (vd
    nvidia-smi) lỗi khởi động. Tiến trình con kế thừa error-mode từ tiến trình
    này nên sẽ không bật popup nữa mà chỉ trả về mã lỗi."""
    if not IS_WINDOWS:
        return
    try:
        SEM_FAILCRITICALERRORS = 0x0001
        SEM_NOGPFAULTERRORBOX = 0x0002
        SEM_NOOPENFILEERRORBOX = 0x8000
        ctypes.windll.kernel32.SetErrorMode(
            SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX
            | SEM_NOOPENFILEERRORBOX
        )
    except Exception:
        pass


def config_dir() -> str:
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


CONFIG_PATH = os.path.join(config_dir(), "config.json")

# Các chỉ số vẽ dưới dạng vòng gauge (thứ tự hiển thị)
GAUGE_SPECS = [
    ("cpu", "CPU"),
    ("ram", "RAM"),
    ("disk", "DISK"),
    ("gpu", "GPU"),
    ("claude5h", "5H"),     # Claude usage: cửa sổ 5 giờ
    ("claude7d", "7D"),     # Claude usage: cửa sổ 7 ngày (tuần)
]
CLAUDE_KEYS = ("claude5h", "claude7d")

# Màu mặc định cho 2 vòng Claude (cam đất kiểu Claude) - dùng khi theme không định nghĩa
CLAUDE_COLORS = {"claude5h": "#E8875B", "claude7d": "#D4A27F"}

# Bảng màu chủ đề dựng sẵn: mỗi theme gán màu cho từng chỉ số + "net" (accent)
THEMES = {
    "cyber":  {"cpu": "#00E5FF", "ram": "#A78BFA", "disk": "#00E676",
               "gpu": "#FFB300", "net": "#00E5FF"},
    "aurora": {"cpu": "#00F5D4", "ram": "#7B61FF", "disk": "#4CC9F0",
               "gpu": "#F72585", "net": "#00F5D4"},
    "sunset": {"cpu": "#FF6B6B", "ram": "#FFD166", "disk": "#FF9F1C",
               "gpu": "#EF476F", "net": "#FFD166"},
    "matrix": {"cpu": "#39FF14", "ram": "#00E676", "disk": "#7CFC00",
               "gpu": "#B6FF00", "net": "#39FF14"},
    "ice":    {"cpu": "#E6EDF3", "ram": "#9FB3C8", "disk": "#6FA8DC",
               "gpu": "#B0BEC5", "net": "#8BD3FF"},
    "magma":  {"cpu": "#FF3D57", "ram": "#FF7A00", "disk": "#FFB300",
               "gpu": "#FF006E", "net": "#FF7A00"},
}

# Tên hiển thị tiếng Việt cho các theme
THEME_LABELS = {
    "cyber": "Cyber (xanh neon)",
    "aurora": "Aurora (cực quang)",
    "sunset": "Sunset (hoàng hôn)",
    "matrix": "Matrix (xanh lá)",
    "ice": "Ice (trắng bạc)",
    "magma": "Magma (đỏ cam)",
}

DEFAULT_CONFIG = {
    "pos_x": None,
    "pos_y": None,
    "layout": "horizontal",   # horizontal | vertical
    "locked": False,
    "panel_opacity": 0.72,     # độ mờ nền panel (0..1)
    "compact": False,
    "show_labels": True,
    "disk_mode": "usage",      # usage = dung lượng đã dùng | activity = hoạt động I/O
    "ram_mode": "percent",     # percent = % | used = dung lượng đang dùng (GB/MB)
    "gpu_enabled": True,       # bật/tắt đọc GPU qua nvidia-smi
    "claude_enabled": None,    # None = tự bật nếu tìm thấy đăng nhập Claude Code
    "theme": "cyber",          # tên theme dựng sẵn, hoặc "custom"
    "colors": dict(THEMES["cyber"]),  # màu thực tế đang dùng cho từng chỉ số
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg["colors"] = dict(DEFAULT_CONFIG["colors"])
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        colors = data.pop("colors", None)
        cfg.update(data)
        if isinstance(colors, dict):
            cfg["colors"].update(colors)  # giữ đủ khóa dù file cũ thiếu
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
#  Mức hoạt động ổ đĩa trên Windows qua Performance Counter (PDH)
#  Task Manager cũng dùng nguồn này: \PhysicalDisk(_Total)\% Idle Time
#  -> active% = 100 - idle%. psutil KHÔNG có busy_time trên Windows nên phải
#  đọc trực tiếp qua PDH bằng ctypes (không cần cài thêm thư viện).
# --------------------------------------------------------------------------- #
class _PdhFmtDouble(ctypes.Structure):
    _fields_ = [("CStatus", ctypes.c_ulong), ("doubleValue", ctypes.c_double)]


class _WindowsDiskPerf:
    PDH_FMT_DOUBLE = 0x00000200
    COUNTER = r"\PhysicalDisk(_Total)\% Idle Time"

    def __init__(self) -> None:
        self._pdh = ctypes.WinDLL("pdh")
        self._query = ctypes.c_void_p()
        self._counter = ctypes.c_void_p()

        self._pdh.PdhOpenQueryW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
        self._pdh.PdhOpenQueryW.restype = ctypes.c_long
        self._pdh.PdhAddEnglishCounterW.argtypes = [
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_void_p)]
        self._pdh.PdhAddEnglishCounterW.restype = ctypes.c_long
        self._pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
        self._pdh.PdhCollectQueryData.restype = ctypes.c_long
        self._pdh.PdhGetFormattedCounterValue.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(_PdhFmtDouble)]
        self._pdh.PdhGetFormattedCounterValue.restype = ctypes.c_long

        if self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query)) != 0:
            raise OSError("PdhOpenQuery thất bại")
        if self._pdh.PdhAddEnglishCounterW(
                self._query, self.COUNTER, 0, ctypes.byref(self._counter)) != 0:
            raise OSError("PdhAddEnglishCounter thất bại")
        self._pdh.PdhCollectQueryData(self._query)  # lấy mẫu mồi

    def read(self) -> float | None:
        """Trả về % thời gian ổ đĩa đang bận (0..100), hoặc None nếu chưa sẵn."""
        if self._pdh.PdhCollectQueryData(self._query) != 0:
            return None
        val = _PdhFmtDouble()
        if self._pdh.PdhGetFormattedCounterValue(
                self._counter, self.PDH_FMT_DOUBLE, None, ctypes.byref(val)) != 0:
            return None
        active = 100.0 - val.doubleValue
        return max(0.0, min(100.0, active))


# --------------------------------------------------------------------------- #
#  Usage của Claude (gói Pro/Max): cửa sổ 5 giờ và 7 ngày
#  Dùng đúng nguồn mà lệnh /usage của Claude Code dùng: endpoint OAuth usage,
#  xác thực bằng access token Claude Code lưu ở ~/.claude/.credentials.json.
#  Widget CHỈ ĐỌC token, không tự làm mới (refresh) để không đụng tới phiên
#  đăng nhập của Claude Code; Claude Code tự làm mới token khi bạn dùng nó.
# --------------------------------------------------------------------------- #
class ClaudeUsage:
    URL = "https://api.anthropic.com/api/oauth/usage"
    INTERVAL = 180          # giây giữa 2 lần gọi (tránh bị giới hạn tần suất)
    BACKOFF_MAX = 1800

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict = {"status": "loading"}
        self._next_at = 0.0
        self._backoff = self.INTERVAL
        self._busy = False

    # -- Đường dẫn file đăng nhập ----------------------------------------- #
    @staticmethod
    def credentials_path() -> str:
        base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(
            os.path.expanduser("~"), ".claude")
        return os.path.join(base, ".credentials.json")

    @classmethod
    def credentials_exist(cls) -> bool:
        return os.path.isfile(cls.credentials_path())

    @classmethod
    def _read_token(cls) -> tuple[str | None, str | None]:
        """Trả về (token, lỗi)."""
        try:
            with open(cls.credentials_path(), "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return None, "Chưa đăng nhập Claude Code"
        except (OSError, ValueError):
            return None, "Không đọc được file đăng nhập"
        oauth = data.get("claudeAiOauth") or {}
        token = oauth.get("accessToken")
        if not token:
            return None, "Chưa đăng nhập Claude Code"
        exp = oauth.get("expiresAt")
        if isinstance(exp, (int, float)) and exp / 1000 < time.time():
            return None, "Token hết hạn - mở Claude Code"
        return token, None

    # -- Gọi API (chạy ở luồng nền) --------------------------------------- #
    @staticmethod
    def _parse_window(raw) -> dict | None:
        if not isinstance(raw, dict) or raw.get("utilization") is None:
            return None
        resets = None
        if raw.get("resets_at"):
            try:
                resets = datetime.fromisoformat(
                    str(raw["resets_at"]).replace("Z", "+00:00"))
                if resets.tzinfo is None:
                    resets = resets.replace(tzinfo=timezone.utc)
            except ValueError:
                resets = None
        return {"pct": float(raw["utilization"]), "resets_at": resets}

    def _fetch(self) -> None:
        token, err = self._read_token()
        state: dict
        if err:
            state = {"status": "error", "error": err}
        else:
            req = urllib.request.Request(self.URL, headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "Accept": "application/json",
                "User-Agent": "FloatMonitor",
            })
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                state = {
                    "status": "ok",
                    "five_hour": self._parse_window(data.get("five_hour")),
                    "seven_day": self._parse_window(data.get("seven_day")),
                    "seven_day_opus": self._parse_window(
                        data.get("seven_day_opus")),
                    "seven_day_sonnet": self._parse_window(
                        data.get("seven_day_sonnet")),
                    "updated": time.time(),
                }
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    msg = "Token hết hạn - mở Claude Code"
                elif e.code == 429:
                    msg = "Bị giới hạn tần suất, thử lại sau"
                else:
                    msg = f"Lỗi API {e.code}"
                state = {"status": "error", "error": msg}
            except Exception:
                state = {"status": "error", "error": "Không kết nối được"}

        with self._lock:
            if state["status"] == "ok":
                self._backoff = self.INTERVAL
                self._state = state
            else:
                # Giữ số liệu cũ (nếu có) và kèm thông báo lỗi
                prev = self._state if self._state.get("status") in (
                    "ok", "stale") else None
                if prev:
                    state = dict(prev, status="stale", error=state["error"])
                self._state = state
                self._backoff = min(self._backoff * 2, self.BACKOFF_MAX)
            self._next_at = time.monotonic() + self._backoff
            self._busy = False

    # -- API cho UI -------------------------------------------------------- #
    def maybe_refresh(self, force: bool = False) -> None:
        """Gọi mỗi giây từ UI; chỉ bắn request khi tới hạn (không chặn UI)."""
        with self._lock:
            if self._busy or (not force and time.monotonic() < self._next_at):
                return
            self._busy = True
        threading.Thread(target=self._fetch, daemon=True).start()

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state)


def fmt_reset(dt: datetime | None, short: bool = False) -> str:
    """Định dạng giờ reset theo giờ máy, vd '14:30' hoặc 'T5 09:00'."""
    if dt is None:
        return "—"
    local = dt.astimezone()
    now = datetime.now().astimezone()
    days = ["T2", "T3", "T4", "T5", "T6", "T7", "CN"]
    if local.date() == now.date():
        txt = local.strftime("%H:%M")
    else:
        txt = f"{days[local.weekday()]} {local.strftime('%H:%M')}"
    if short:
        return txt
    left = fmt_left(dt)
    return f"{txt} ({left})" if left else txt


def fmt_left(dt: datetime | None) -> str:
    """Thời gian còn lại tới lúc reset, vd 'còn 3h20p', 'còn 3 ngày 5h'."""
    if dt is None:
        return ""
    secs = int((dt - datetime.now(timezone.utc)).total_seconds())
    if secs <= 0:
        return "sắp reset"
    mins = (secs + 59) // 60          # làm tròn lên để không hiện 'còn 0p'
    d, rem = divmod(mins, 24 * 60)
    h, m = divmod(rem, 60)
    if d:
        return f"còn {d} ngày {h}h" if h else f"còn {d} ngày"
    if h:
        return f"còn {h}h{m:02d}p"
    return f"còn {m}p"


# --------------------------------------------------------------------------- #
#  Thu thập chỉ số hệ thống
# --------------------------------------------------------------------------- #
class SystemMetrics:
    """Đọc các chỉ số hệ thống. An toàn khi một số chỉ số không khả dụng."""

    def __init__(self, gpu_enabled: bool = True) -> None:
        mute_windows_error_dialogs()  # tránh popup nếu nvidia-smi lỗi khởi động
        self._last_net = psutil.net_io_counters()
        self._last_disk_io = self._safe_disk_io()
        self._last_time = time.monotonic()
        self.gpu_enabled = gpu_enabled
        self._gpu_available = self._detect_nvidia() if gpu_enabled else False

        # Nguồn mức hoạt động ổ đĩa: Windows dùng PDH, nơi khác dùng busy_time
        self._win_disk = None
        if IS_WINDOWS:
            try:
                self._win_disk = _WindowsDiskPerf()
            except Exception:
                self._win_disk = None
        self._disk_activity_ok = (
            self._win_disk is not None
            or getattr(self._last_disk_io, "busy_time", None) is not None
        )

        # "mồi" cpu_percent để lần đọc đầu không trả về 0.0
        psutil.cpu_percent(interval=None)

    @staticmethod
    def _safe_disk_io():
        try:
            return psutil.disk_io_counters()
        except Exception:
            return None

    # -- GPU (NVIDIA) ------------------------------------------------------- #
    @staticmethod
    def _detect_nvidia() -> bool:
        try:
            SystemMetrics._nvidia_smi(["--help"])
            return True
        except Exception:
            return False

    @staticmethod
    def _nvidia_smi(args: list[str]) -> str:
        flags = 0x08000000 if IS_WINDOWS else 0  # CREATE_NO_WINDOW
        out = subprocess.run(
            ["nvidia-smi", *args],
            capture_output=True,
            text=True,
            timeout=2,
            creationflags=flags,
        )
        if out.returncode != 0:
            raise RuntimeError(out.stderr)
        return out.stdout

    def set_gpu_enabled(self, on: bool) -> None:
        self.gpu_enabled = on
        if on and not self._gpu_available:
            self._gpu_available = self._detect_nvidia()

    def _read_gpu(self) -> tuple[float | None, float | None]:
        """Trả về (gpu_util_%, gpu_temp_°C) hoặc (None, None)."""
        if not self.gpu_enabled or not self._gpu_available:
            return None, None
        try:
            raw = self._nvidia_smi([
                "--query-gpu=utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ])
            first = raw.strip().splitlines()[0]
            util_s, temp_s = (p.strip() for p in first.split(","))
            return float(util_s), float(temp_s)
        except Exception:
            self._gpu_available = False
            return None, None

    # -- Nhiệt độ CPU ------------------------------------------------------- #
    @staticmethod
    def _read_cpu_temp() -> float | None:
        fn = getattr(psutil, "sensors_temperatures", None)
        if fn is None:
            return None
        try:
            temps = fn()
        except Exception:
            return None
        if not temps:
            return None
        # Ưu tiên các cảm biến hay gặp
        for key in ("coretemp", "k10temp", "cpu_thermal", "acpitz"):
            if key in temps and temps[key]:
                return float(temps[key][0].current)
        # Không có key ưu tiên -> lấy cảm biến đầu tiên có giá trị
        for entries in temps.values():
            if entries:
                return float(entries[0].current)
        return None

    # -- API chính ---------------------------------------------------------- #
    def poll(self) -> dict:
        now = time.monotonic()
        elapsed = max(now - self._last_time, 1e-6)

        cpu = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        ram = vm.percent
        ram_used = vm.total - vm.available   # khớp với % đang hiển thị
        disk_usage = psutil.disk_usage(os.path.abspath(os.sep)).percent

        net = psutil.net_io_counters()
        down = (net.bytes_recv - self._last_net.bytes_recv) / elapsed
        up = (net.bytes_sent - self._last_net.bytes_sent) / elapsed
        self._last_net = net

        # Mức hoạt động ổ đĩa (% thời gian bận I/O).
        disk_activity = None
        if self._win_disk is not None:
            # Windows: đọc trực tiếp Performance Counter (giống Task Manager)
            try:
                disk_activity = self._win_disk.read()
            except Exception:
                disk_activity = None
        else:
            # Linux/khác: suy ra từ busy_time (mili-giây bận)
            io = self._safe_disk_io()
            if io is not None and self._last_disk_io is not None:
                last_busy = getattr(self._last_disk_io, "busy_time", None)
                busy = getattr(io, "busy_time", None)
                if last_busy is not None and busy is not None:
                    delta = busy - last_busy
                    disk_activity = max(0.0, min(100.0,
                                                 delta / (elapsed * 1000) * 100))
            self._last_disk_io = io

        self._last_time = now

        gpu_util, gpu_temp = self._read_gpu()
        cpu_temp = self._read_cpu_temp()

        return {
            "cpu": cpu,
            "ram": ram,
            "ram_used": ram_used,            # bytes RAM đang dùng
            "disk_usage": disk_usage,        # % dung lượng đã dùng
            "disk_activity": disk_activity,  # % hoạt động I/O hoặc None
            "net_down": down,        # bytes/s
            "net_up": up,            # bytes/s
            "gpu": gpu_util,         # % hoặc None
            "gpu_temp": gpu_temp,    # °C hoặc None
            "cpu_temp": cpu_temp,    # °C hoặc None
        }

    def disk_activity_supported(self) -> bool:
        return self._disk_activity_ok

    @property
    def gpu_available(self) -> bool:
        return self._gpu_available


def human_speed(bytes_per_sec: float) -> str:
    b = bytes_per_sec
    if b < 1024:
        return f"{b:4.0f} B/s"
    kb = b / 1024
    if kb < 1024:
        return f"{kb:5.1f} KB/s"
    mb = kb / 1024
    if mb < 1024:
        return f"{mb:5.1f} MB/s"
    return f"{mb / 1024:5.2f} GB/s"


def human_mem(nbytes: float) -> tuple[str, str]:
    """Trả về (số, đơn vị) cho dung lượng bộ nhớ, vd ('9.8', 'GB')."""
    gb = nbytes / (1024 ** 3)
    if gb >= 1:
        return f"{gb:.1f}", "GB"
    mb = nbytes / (1024 ** 2)
    return f"{mb:.0f}", "MB"


# --------------------------------------------------------------------------- #
#  Mô hình một gauge
# --------------------------------------------------------------------------- #
class Gauge:
    def __init__(self, key: str, label: str, color: str):
        self.key = key
        self.label = label
        self.base_color = QColor(color)
        self.target = 0.0       # giá trị mục tiêu (0..100) - dùng vẽ vòng
        self.display = 0.0      # giá trị đang hiển thị (animation)
        # Nếu đặt center_text, số ở giữa dùng chuỗi này thay vì phần trăm
        self.center_text = None   # str hoặc None
        self.suffix = "%"          # đơn vị nhỏ bên cạnh số

    def set_target(self, value: float) -> None:
        self.target = max(0.0, min(100.0, float(value)))

    def step(self, factor: float = 0.18) -> None:
        self.display += (self.target - self.display) * factor
        if abs(self.target - self.display) < 0.05:
            self.display = self.target

    def current_color(self) -> QColor:
        """Chuyển dần sang đỏ khi tải cao (>70%)."""
        v = self.display
        if v <= 70:
            return QColor(self.base_color)
        t = min((v - 70) / 30.0, 1.0)
        hot = QColor("#FF3D57")
        c = self.base_color
        return QColor(
            int(c.red() + (hot.red() - c.red()) * t),
            int(c.green() + (hot.green() - c.green()) * t),
            int(c.blue() + (hot.blue() - c.blue()) * t),
        )


# --------------------------------------------------------------------------- #
#  Widget chính
# --------------------------------------------------------------------------- #
class MonitorWidget(QWidget):
    # kích thước
    RING = 96          # đường kính vòng
    RING_COMPACT = 68
    GAP = 16           # khoảng cách giữa các vòng
    MARGIN = 18        # lề panel
    FOOTER = 30        # chiều cao dải network/nhiệt độ
    SUB = 12           # dòng thời gian còn lại dưới vòng Claude

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg
        self.metrics = SystemMetrics(gpu_enabled=cfg.get("gpu_enabled", True))
        self._drag_offset = None
        self._data = {}
        self._has_temp = False   # có cảm biến nhiệt độ hay không (dành chỗ footer)

        # Usage Claude: lần đầu chạy tự bật nếu máy đã đăng nhập Claude Code
        if cfg.get("claude_enabled") is None:
            cfg["claude_enabled"] = ClaudeUsage.credentials_exist()
            save_config(cfg)
        self.claude = ClaudeUsage()
        self._claude: dict = {}

        self._build_gauges()

        self._init_window()
        self._build_menu()
        self._layout_window()

        # Timer đọc dữ liệu (1s) và timer animation (~60fps)
        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._poll)
        self.poll_timer.start(1000)

        self.anim_timer = QTimer(self)
        self.anim_timer.timeout.connect(self._animate)
        self.anim_timer.start(16)

        self._poll()

    def _build_gauges(self) -> None:
        """Dựng danh sách gauge theo config (ẩn GPU nếu tắt hoặc không có)."""
        show_gpu = self.cfg.get("gpu_enabled", True) and self.metrics.gpu_available
        self.gauges = []
        for key, label in GAUGE_SPECS:
            if key == "gpu" and not show_gpu:
                continue
            if key in CLAUDE_KEYS and not self._claude_on():
                continue
            self.gauges.append(Gauge(key, label, self._color_for(key)))

    def _claude_on(self) -> bool:
        return bool(self.cfg.get("claude_enabled"))

    # -- Thiết lập cửa sổ --------------------------------------------------- #
    def _init_window(self) -> None:
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setWindowTitle(APP_NAME)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_menu)

    def _ring_size(self) -> int:
        return self.RING_COMPACT if self.cfg["compact"] else self.RING

    def _layout_window(self) -> None:
        ring = self._ring_size()
        n = len(self.gauges)

        if self.cfg["layout"] == "vertical":
            width = self.MARGIN * 2 + ring
            height = self.MARGIN * 2 + n * ring + (n - 1) * self.GAP
        else:
            width = self.MARGIN * 2 + n * ring + (n - 1) * self.GAP
            height = self.MARGIN * 2 + ring

        height += self._footer_height()  # dải network (+ nhiệt độ)
        if self._claude_on():
            height += self.SUB          # dòng "còn ..." dưới vòng Claude

        self.resize(width, height)

        # Vị trí: dùng lại vị trí đã lưu, nếu chưa có thì góc trên phải
        x, y = self.cfg.get("pos_x"), self.cfg.get("pos_y")
        if x is None or y is None:
            screen = QGuiApplication.primaryScreen().availableGeometry()
            x = screen.right() - width - 40
            y = screen.top() + 60
        self.move(int(x), int(y))

    # -- Menu chuột phải ---------------------------------------------------- #
    def _build_menu(self) -> None:
        self.menu = QMenu(self)
        self.menu.setStyleSheet(
            "QMenu{background:#141922;color:#E6EDF3;border:1px solid #2A3444;"
            "border-radius:8px;padding:6px;}"
            "QMenu::item{padding:6px 22px;border-radius:6px;}"
            "QMenu::item:selected{background:#1F6FEB;}"
            "QMenu::separator{height:1px;background:#2A3444;margin:6px 4px;}"
        )

        self.act_lock = QAction("Khóa vị trí", self, checkable=True)
        self.act_lock.setChecked(self.cfg["locked"])
        self.act_lock.triggered.connect(self._toggle_lock)

        self.act_layout = QAction("Xoay dọc / ngang", self)
        self.act_layout.triggered.connect(self._toggle_layout)

        self.act_compact = QAction("Thu gọn", self, checkable=True)
        self.act_compact.setChecked(self.cfg["compact"])
        self.act_compact.triggered.connect(self._toggle_compact)

        self.act_labels = QAction("Hiện nhãn", self, checkable=True)
        self.act_labels.setChecked(self.cfg["show_labels"])
        self.act_labels.triggered.connect(self._toggle_labels)

        op_menu = QMenu("Độ trong suốt", self.menu)
        op_menu.setStyleSheet(self.menu.styleSheet())
        for pct in (40, 55, 70, 85, 100):
            a = QAction(f"{pct}%", op_menu)
            a.triggered.connect(lambda _=False, p=pct: self._set_opacity(p / 100))
            op_menu.addAction(a)

        # Submenu chọn màu: theme dựng sẵn + tùy chỉnh từng chỉ số
        color_menu = QMenu("Màu sắc", self.menu)
        color_menu.setStyleSheet(self.menu.styleSheet())
        self.theme_group = QActionGroup(self)
        self.theme_group.setExclusive(True)
        for name, label in THEME_LABELS.items():
            a = QAction(label, color_menu, checkable=True)
            a.setChecked(self.cfg.get("theme") == name)
            a.triggered.connect(lambda _=False, n=name: self._set_theme(n))
            self.theme_group.addAction(a)
            color_menu.addAction(a)
        color_menu.addSeparator()
        for key, label in GAUGE_SPECS:
            if key == "gpu" and not self.metrics.gpu_available:
                continue
            if key in CLAUDE_KEYS:
                label = f"Claude {label}"
            a = QAction(f"Tùy chỉnh màu {label}…", color_menu)
            a.triggered.connect(lambda _=False, k=key: self._pick_color(k))
            color_menu.addAction(a)
        a_net = QAction("Tùy chỉnh màu Mạng/nhấn…", color_menu)
        a_net.triggered.connect(lambda _=False: self._pick_color("net"))
        color_menu.addAction(a_net)
        self.color_menu = color_menu

        # Submenu hiển thị ổ cứng: dung lượng đã dùng | mức hoạt động I/O
        disk_menu = QMenu("Ổ cứng", self.menu)
        disk_menu.setStyleSheet(self.menu.styleSheet())
        self.disk_group = QActionGroup(self)
        self.disk_group.setExclusive(True)
        act_disk_usage = QAction("Dung lượng đã dùng (%)", disk_menu, checkable=True)
        act_disk_usage.setChecked(self.cfg.get("disk_mode", "usage") == "usage")
        act_disk_usage.triggered.connect(lambda: self._set_disk_mode("usage"))
        act_disk_act = QAction("Mức hoạt động I/O (%)", disk_menu, checkable=True)
        act_disk_act.setChecked(self.cfg.get("disk_mode") == "activity")
        act_disk_act.triggered.connect(lambda: self._set_disk_mode("activity"))
        if not self.metrics.disk_activity_supported():
            act_disk_act.setText("Mức hoạt động I/O (không hỗ trợ)")
            act_disk_act.setEnabled(False)
        self.disk_group.addAction(act_disk_usage)
        self.disk_group.addAction(act_disk_act)
        disk_menu.addAction(act_disk_usage)
        disk_menu.addAction(act_disk_act)

        # Submenu hiển thị RAM: phần trăm | dung lượng đang dùng
        ram_menu = QMenu("RAM", self.menu)
        ram_menu.setStyleSheet(self.menu.styleSheet())
        self.ram_group = QActionGroup(self)
        self.ram_group.setExclusive(True)
        act_ram_pct = QAction("Phần trăm (%)", ram_menu, checkable=True)
        act_ram_pct.setChecked(self.cfg.get("ram_mode", "percent") == "percent")
        act_ram_pct.triggered.connect(lambda: self._set_ram_mode("percent"))
        act_ram_used = QAction("Dung lượng đang dùng (GB/MB)", ram_menu, checkable=True)
        act_ram_used.setChecked(self.cfg.get("ram_mode") == "used")
        act_ram_used.triggered.connect(lambda: self._set_ram_mode("used"))
        self.ram_group.addAction(act_ram_pct)
        self.ram_group.addAction(act_ram_used)
        ram_menu.addAction(act_ram_pct)
        ram_menu.addAction(act_ram_used)

        self.act_gpu = QAction("Hiển thị GPU (nvidia-smi)", self, checkable=True)
        self.act_gpu.setChecked(self.cfg.get("gpu_enabled", True))
        self.act_gpu.triggered.connect(self._toggle_gpu)

        self.act_claude = QAction("Hiển thị usage Claude (5h / tuần)", self,
                                  checkable=True)
        self.act_claude.setChecked(self._claude_on())
        self.act_claude.triggered.connect(self._toggle_claude)

        self.act_claude_refresh = QAction("Làm mới usage Claude", self)
        self.act_claude_refresh.triggered.connect(
            lambda: self.claude.maybe_refresh(force=True))

        self.act_autostart = QAction("Khởi động cùng Windows", self, checkable=True)
        self.act_autostart.setChecked(self._is_autostart())
        self.act_autostart.triggered.connect(self._toggle_autostart)
        self.act_autostart.setEnabled(IS_WINDOWS)

        act_quit = QAction("Thoát", self)
        act_quit.triggered.connect(self._quit)

        self.menu.addAction(self.act_lock)
        self.menu.addAction(self.act_layout)
        self.menu.addAction(self.act_compact)
        self.menu.addAction(self.act_labels)
        self.menu.addMenu(ram_menu)
        self.menu.addMenu(disk_menu)
        self.menu.addMenu(op_menu)
        self.menu.addMenu(color_menu)
        self.menu.addSeparator()
        self.menu.addAction(self.act_gpu)
        self.menu.addAction(self.act_claude)
        self.menu.addAction(self.act_claude_refresh)
        self.menu.addAction(self.act_autostart)
        self.menu.addSeparator()
        self.menu.addAction(act_quit)

    def _show_menu(self, pos) -> None:
        self.menu.exec(self.mapToGlobal(pos))

    # -- Các hành động trong menu ------------------------------------------ #
    def _toggle_lock(self) -> None:
        self.cfg["locked"] = self.act_lock.isChecked()
        save_config(self.cfg)

    def _toggle_layout(self) -> None:
        self.cfg["layout"] = (
            "vertical" if self.cfg["layout"] == "horizontal" else "horizontal"
        )
        self._layout_window()
        self.update()
        save_config(self.cfg)

    def _toggle_compact(self) -> None:
        self.cfg["compact"] = self.act_compact.isChecked()
        self._layout_window()
        self.update()
        save_config(self.cfg)

    def _toggle_labels(self) -> None:
        self.cfg["show_labels"] = self.act_labels.isChecked()
        self.update()
        save_config(self.cfg)

    def _set_opacity(self, value: float) -> None:
        self.cfg["panel_opacity"] = value
        self.update()
        save_config(self.cfg)

    def _set_disk_mode(self, mode: str) -> None:
        self.cfg["disk_mode"] = mode
        if self._data:                 # cập nhật ngay nhãn & giá trị gauge ổ đĩa
            for g in self.gauges:
                if g.key == "disk":
                    val, label = self._disk_value_label()
                    g.label = label
                    g.set_target(val)
        self.update()
        save_config(self.cfg)

    def _set_ram_mode(self, mode: str) -> None:
        self.cfg["ram_mode"] = mode
        if self._data:                 # cập nhật ngay số hiển thị vòng RAM
            for g in self.gauges:
                if g.key == "ram":
                    self._apply_ram_text(g)
        self.update()
        save_config(self.cfg)

    def _toggle_gpu(self) -> None:
        on = self.act_gpu.isChecked()
        self.cfg["gpu_enabled"] = on
        self.metrics.set_gpu_enabled(on)
        self._build_gauges()           # thêm/bớt vòng GPU
        self._layout_window()          # đổi kích thước cửa sổ
        self._poll()
        self.update()
        save_config(self.cfg)

    def _toggle_claude(self) -> None:
        self.cfg["claude_enabled"] = self.act_claude.isChecked()
        self._build_gauges()           # thêm/bớt 2 vòng 5H / 7D
        self._layout_window()
        self._poll()
        self.update()
        save_config(self.cfg)

    # -- Màu sắc ------------------------------------------------------------ #
    def _color_for(self, key: str) -> str:
        colors = self.cfg.get("colors") or {}
        return (colors.get(key) or THEMES["cyber"].get(key)
                or CLAUDE_COLORS.get(key, "#00E5FF"))

    def _accent_color(self, alpha: int = 255) -> QColor:
        c = QColor(self._color_for("net"))
        c.setAlpha(alpha)
        return c

    def _apply_colors(self) -> None:
        for g in self.gauges:
            g.base_color = QColor(self._color_for(g.key))
        self.update()

    def _set_theme(self, name: str) -> None:
        if name not in THEMES:
            return
        self.cfg["theme"] = name
        self.cfg["colors"] = dict(THEMES[name])
        self._apply_colors()
        save_config(self.cfg)

    def _pick_color(self, key: str) -> None:
        current = QColor(self._color_for(key))
        col = QColorDialog.getColor(current, self, "Chọn màu hiển thị")
        if not col.isValid():
            return
        self.cfg.setdefault("colors", {})[key] = col.name()
        self.cfg["theme"] = "custom"
        for a in self.theme_group.actions():   # bỏ chọn các theme dựng sẵn
            a.setChecked(False)
        self._apply_colors()
        save_config(self.cfg)

    # -- Tự khởi động cùng Windows ----------------------------------------- #
    def _autostart_command(self) -> str:
        pyw = sys.executable
        if pyw.lower().endswith("python.exe"):
            cand = pyw[:-len("python.exe")] + "pythonw.exe"
            if os.path.exists(cand):
                pyw = cand
        script = os.path.abspath(__file__)
        return f'"{pyw}" "{script}"'

    def _is_autostart(self) -> bool:
        if not IS_WINDOWS:
            return False
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
            )
            winreg.QueryValueEx(key, APP_NAME)
            winreg.CloseKey(key)
            return True
        except OSError:
            return False

    def _toggle_autostart(self) -> None:
        if not IS_WINDOWS:
            return
        import winreg
        run_key = r"Software\Microsoft\Windows\CurrentVersion\Run"
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, run_key, 0, winreg.KEY_SET_VALUE
            )
            if self.act_autostart.isChecked():
                winreg.SetValueEx(
                    key, APP_NAME, 0, winreg.REG_SZ, self._autostart_command()
                )
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except OSError:
                    pass
            winreg.CloseKey(key)
        except OSError:
            self.act_autostart.setChecked(self._is_autostart())

    def _quit(self) -> None:
        self._save_position()
        QApplication.quit()

    # -- Kéo thả ------------------------------------------------------------ #
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and not self.cfg["locked"]:
            self._drag_offset = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if self._drag_offset is not None:
            self._drag_offset = None
            self._save_position()

    def mouseDoubleClickEvent(self, event) -> None:
        # Nháy đúp để bật/tắt thu gọn nhanh
        self.act_compact.toggle()
        self._toggle_compact()

    def _save_position(self) -> None:
        self.cfg["pos_x"] = self.x()
        self.cfg["pos_y"] = self.y()
        save_config(self.cfg)

    # -- Cập nhật dữ liệu --------------------------------------------------- #
    def _disk_value_label(self) -> tuple[float, str]:
        """Trả về (giá trị %, nhãn) cho gauge ổ đĩa theo chế độ đang chọn."""
        if self.cfg.get("disk_mode") == "activity":
            act = self._data.get("disk_activity")
            if act is not None:
                return act, "I/O"
        return self._data.get("disk_usage", 0.0), "DISK"

    def _poll(self) -> None:
        self._data = self.metrics.poll()
        # Nếu lần đầu phát hiện có nhiệt độ, mở rộng footer (chỉ 1 lần)
        if not self._has_temp and self._current_temp()[0] is not None:
            self._has_temp = True
            self._layout_window()
        for g in self.gauges:
            if g.key == "disk":
                val, label = self._disk_value_label()
                g.label = label
                g.set_target(val)
                continue
            if g.key == "ram":
                g.set_target(self._data.get("ram", 0.0))
                self._apply_ram_text(g)
                continue
            if g.key in CLAUDE_KEYS:
                continue
            val = self._data.get(g.key)
            if val is not None:
                g.set_target(val)
        self._poll_claude()

    def _poll_claude(self) -> None:
        if not self._claude_on():
            self._claude = {}
            self.setToolTip("")
            return
        self.claude.maybe_refresh()
        snap = self.claude.snapshot()
        self._claude = snap
        for g in self.gauges:
            if g.key not in CLAUDE_KEYS:
                continue
            win = snap.get("five_hour" if g.key == "claude5h" else "seven_day")
            if win:
                g.set_target(win["pct"])
                g.center_text = None
                g.suffix = "%"
            else:
                g.set_target(0)
                g.center_text = "--"
                g.suffix = ""
        self.setToolTip(self._claude_tooltip())
        self.update()   # đếm ngược "còn ..." thay đổi theo thời gian

    def _claude_tooltip(self) -> str:
        s = self._claude
        lines = ["Claude usage"]
        names = [("five_hour", "5 giờ"), ("seven_day", "Tuần (7 ngày)"),
                 ("seven_day_opus", "Tuần - Opus"),
                 ("seven_day_sonnet", "Tuần - Sonnet")]
        for key, name in names:
            w = s.get(key)
            if w:
                lines.append(f"{name}: {w['pct']:.0f}% · reset "
                             f"{fmt_reset(w['resets_at'])}")
        if s.get("updated"):
            lines.append("Cập nhật lúc "
                         + datetime.fromtimestamp(s["updated"]).strftime("%H:%M:%S"))
        if s.get("error"):
            lines.append("⚠ " + s["error"])
        elif s.get("status") == "loading":
            lines.append("Đang tải…")
        return "\n".join(lines)

    def _apply_ram_text(self, g: "Gauge") -> None:
        """Đặt số hiển thị cho vòng RAM theo chế độ % hoặc dung lượng thực."""
        if self.cfg.get("ram_mode") == "used":
            used = self._data.get("ram_used")
            if used is not None:
                num, unit = human_mem(used)
                g.center_text = num
                g.suffix = unit
                return
        g.center_text = None   # về mặc định: hiển thị %
        g.suffix = "%"

    def _animate(self) -> None:
        moved = False
        for g in self.gauges:
            before = g.display
            g.step()
            if abs(before - g.display) > 0.01:
                moved = True
        if moved:
            self.update()

    # -- Vẽ ----------------------------------------------------------------- #
    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        rect = QRectF(0, 0, self.width(), self.height())
        self._draw_panel(p, rect)

        ring = self._ring_size()
        for i, g in enumerate(self.gauges):
            if self.cfg["layout"] == "vertical":
                x = self.MARGIN
                y = self.MARGIN + i * (ring + self.GAP)
            else:
                x = self.MARGIN + i * (ring + self.GAP)
                y = self.MARGIN
            box = QRectF(x, y, ring, ring)
            self._draw_ring(p, g, box)
            if g.key in CLAUDE_KEYS:
                self._draw_countdown(p, g, box)

        self._draw_footer(p)
        p.end()

    def _draw_countdown(self, p: QPainter, g: Gauge, box: QRectF) -> None:
        """Vẽ 'còn 3h20p' / 'còn 3 ngày' ngay dưới vòng 5H / 7D."""
        win = self._claude.get(
            "five_hour" if g.key == "claude5h" else "seven_day")
        text = fmt_left(win["resets_at"]) if win else ""
        if not text:
            return
        font = QFont("Segoe UI", 8, QFont.DemiBold)
        p.setFont(font)
        col = g.current_color()
        p.setPen(QColor(col.red(), col.green(), col.blue(), 235))
        w = box.width() + self.GAP          # cho phép tràn nhẹ sang khe hở
        p.drawText(
            QRectF(box.center().x() - w / 2, box.bottom() - 4, w, self.SUB + 4),
            Qt.AlignHCenter | Qt.AlignVCenter, text,
        )

    def _draw_panel(self, p: QPainter, rect: QRectF) -> None:
        alpha = int(self.cfg["panel_opacity"] * 255)
        radius = 22.0
        path = QPainterPath()
        path.addRoundedRect(rect.adjusted(1, 1, -1, -1), radius, radius)

        # Nền tối chuyển sắc nhẹ
        p.fillPath(path, QColor(11, 15, 22, alpha))
        # Viền phát sáng mờ
        p.setPen(QPen(QColor(90, 130, 180, 60), 1.4))
        p.drawPath(path)
        # Đường accent mảnh phía trên
        p.setPen(QPen(self._accent_color(70), 1.2))
        p.drawLine(
            QPointF(rect.left() + 20, rect.top() + 8),
            QPointF(rect.right() - 20, rect.top() + 8),
        )

    def _draw_ring(self, p: QPainter, g: Gauge, box: QRectF) -> None:
        pad = box.width() * 0.14
        arc_box = box.adjusted(pad, pad, -pad, -pad)
        thickness = box.width() * 0.085
        color = g.current_color()

        # Track nền
        track = QPen(QColor(255, 255, 255, 28), thickness)
        track.setCapStyle(Qt.RoundCap)
        p.setPen(track)
        p.drawArc(arc_box, 0, 360 * 16)

        frac = g.display / 100.0
        span = int(-frac * 360 * 16)
        start = 90 * 16  # bắt đầu từ đỉnh

        if frac > 0.001:
            # Lớp glow rộng, mờ
            glow = QPen(QColor(color.red(), color.green(), color.blue(), 70),
                        thickness * 2.1)
            glow.setCapStyle(Qt.RoundCap)
            p.setPen(glow)
            p.drawArc(arc_box, start, span)
            # Lớp chính sáng
            main = QPen(color, thickness)
            main.setCapStyle(Qt.RoundCap)
            p.setPen(main)
            p.drawArc(arc_box, start, span)

        # Con số ở giữa (mặc định là %, hoặc chuỗi tùy biến vd '9.8')
        cx, cy = box.center().x(), box.center().y()
        value_text = (g.center_text if g.center_text is not None
                      else f"{int(round(g.display))}")
        suffix = g.suffix

        # Thu nhỏ chữ số khi chuỗi dài (vd '15.7 GB') để không tràn vòng
        factor = 0.30 if not self.cfg["compact"] else 0.34
        if len(value_text) >= 4:
            factor *= 0.72
        elif len(value_text) == 3 and any(c in value_text for c in ".,"):
            factor *= 0.86
        big = box.width() * factor
        num_font = QFont("Segoe UI", max(6, int(big)), QFont.DemiBold)
        num_font.setStyleStrategy(QFont.PreferAntialias)

        p.setFont(num_font)
        p.setPen(QColor(240, 248, 255))
        offset = -box.height() * 0.06 if self.cfg["show_labels"] else 0
        num_rect = QRectF(box.left(), box.top() + offset,
                          box.width(), box.height())
        p.drawText(num_rect, Qt.AlignCenter, value_text)

        # đơn vị nhỏ (%, GB, MB) đặt cạnh phải con số
        if suffix:
            small = QFont("Segoe UI", int(box.width() * 0.10))
            p.setFont(num_font)
            num_w = p.fontMetrics().horizontalAdvance(value_text)
            p.setFont(small)
            p.setPen(QColor(150, 170, 190))
            p.drawText(
                QRectF(cx + num_w / 2 + 2, cy + offset - box.height() * 0.10,
                       box.width() * 0.4, box.height() * 0.3),
                Qt.AlignLeft | Qt.AlignVCenter, suffix,
            )

        # Nhãn
        if self.cfg["show_labels"]:
            lbl_font = QFont("Segoe UI", int(box.width() * 0.095), QFont.Bold)
            lbl_font.setLetterSpacing(QFont.AbsoluteSpacing, 2.0)
            p.setFont(lbl_font)
            p.setPen(QColor(color.red(), color.green(), color.blue(), 220))
            lbl_rect = QRectF(box.left(), cy + box.height() * 0.16,
                              box.width(), box.height() * 0.3)
            p.drawText(lbl_rect, Qt.AlignHCenter | Qt.AlignTop, g.label)

    # -- Footer (network + nhiệt độ) --------------------------------------- #
    def _current_temp(self) -> tuple[float | None, str]:
        """Nhiệt độ hiển thị: CPU ưu tiên, không có thì GPU."""
        temp = self._data.get("cpu_temp")
        if temp is not None:
            return temp, "CPU"
        return self._data.get("gpu_temp"), "GPU"

    def _footer_height(self) -> int:
        claude = self._claude_on()
        if self.cfg["layout"] == "vertical":
            lines = 2 + (1 if self._has_temp else 0)  # ↓, ↑ (+ nhiệt độ)
            lines += 2 if claude else 0               # reset 5H, reset 7D
            return 10 + lines * 16
        return self.FOOTER + (18 if claude else 0)

    def _claude_rows(self) -> list[str]:
        """Dòng chữ thông tin reset của Claude cho footer."""
        s = self._claude
        five, week = s.get("five_hour"), s.get("seven_day")
        if not five and not week:
            if s.get("error"):
                return [f"Claude: {s['error']}"]
            return ["Claude: đang tải…"]
        return [
            "5H ↻ " + fmt_reset(five["resets_at"] if five else None),
            "7D ↻ " + fmt_reset(week["resets_at"] if week else None),
        ]

    def _footer_font(self, p: QPainter) -> QFont:
        font = QFont("Consolas", 9)
        if not font.exactMatch():
            font = QFont("Segoe UI", 9)
        return font

    def _draw_footer(self, p: QPainter) -> None:
        d = self._data
        fh = self._footer_height()
        y = self.height() - fh
        rect = QRectF(self.MARGIN, y, self.width() - self.MARGIN * 2, fh)

        # đường phân cách mảnh
        p.setPen(QPen(QColor(255, 255, 255, 22), 1))
        p.drawLine(QPointF(rect.left(), y + 3), QPointF(rect.right(), y + 3))

        p.setFont(self._footer_font(p))
        down = human_speed(d.get("net_down", 0.0)).strip()
        up = human_speed(d.get("net_up", 0.0)).strip()
        temp, temp_lbl = self._current_temp()
        accent = self._accent_color(235)
        tcol = None
        if temp is not None:
            tcol = QColor("#00E676") if temp < 70 else QColor("#FF3D57")

        if self.cfg["layout"] == "vertical":
            # Xếp chồng, canh giữa: mỗi chỉ số 1 dòng
            line_h = 16
            top = y + 8
            rows = [(f"↓ {down}", accent), (f"↑ {up}", accent)]
            if temp is not None:
                rows.append((f"{temp_lbl} {int(round(temp))}°C", tcol))
            if self._claude_on():
                ccol = QColor(self._color_for("claude5h"))
                crow = self._claude_rows()
                if len(crow) == 2:   # bản rút gọn cho cột hẹp: chỉ giờ reset
                    s = self._claude
                    crow = [
                        f"{k} ↻ " + fmt_reset((s.get(w) or {}).get("resets_at"),
                                              short=True)
                        for k, w in (("5H", "five_hour"), ("7D", "seven_day"))
                    ]
                rows += [(t, ccol) for t in crow][:2]
            for i, (text, col) in enumerate(rows):
                p.setPen(col)
                p.drawText(
                    QRectF(rect.left(), top + i * line_h, rect.width(), line_h),
                    Qt.AlignHCenter | Qt.AlignVCenter, text,
                )
        else:
            # Ngang: network bên trái, nhiệt độ bên phải (+ dòng Claude bên dưới)
            if self._claude_on():
                fh -= 18
                stale = " ⚠" if self._claude.get("status") == "stale" else ""
                p.setPen(QColor(self._color_for("claude5h")))
                p.drawText(
                    QRectF(rect.left(), y + 4 + fh - 6, rect.width(), 18),
                    Qt.AlignLeft | Qt.AlignVCenter,
                    "   ".join(self._claude_rows()) + stale,
                )
            p.setPen(accent)
            p.drawText(
                QRectF(rect.left(), y + 4, rect.width() * 0.62, fh - 6),
                Qt.AlignLeft | Qt.AlignVCenter,
                f"↓ {down}   ↑ {up}",
            )
            if temp is not None:
                p.setPen(tcol)
                p.drawText(
                    QRectF(rect.left() + rect.width() * 0.62, y + 4,
                           rect.width() * 0.38, fh - 6),
                    Qt.AlignRight | Qt.AlignVCenter,
                    f"{temp_lbl} {int(round(temp))}°C",
                )


# --------------------------------------------------------------------------- #
#  Khay hệ thống
# --------------------------------------------------------------------------- #
def make_tray_icon() -> QIcon:
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor("#00E5FF"), 7)
    pen.setCapStyle(Qt.RoundCap)
    p.setPen(pen)
    p.drawArc(QRectF(10, 10, 44, 44), 90 * 16, -250 * 16)
    p.end()
    return QIcon(pix)


def setup_tray(app: QApplication, widget: MonitorWidget) -> QSystemTrayIcon | None:
    if not QSystemTrayIcon.isSystemTrayAvailable():
        return None
    tray = QSystemTrayIcon(make_tray_icon(), app)
    tray.setToolTip("Float Monitor")

    menu = QMenu()
    menu.setStyleSheet(widget.menu.styleSheet())

    act_show = QAction("Ẩn / Hiện", menu)
    act_show.triggered.connect(
        lambda: widget.setVisible(not widget.isVisible())
    )
    act_quit = QAction("Thoát", menu)
    act_quit.triggered.connect(widget._quit)

    menu.addAction(act_show)
    menu.addSeparator()
    menu.addAction(act_quit)
    tray.setContextMenu(menu)
    tray.activated.connect(
        lambda reason: widget.setVisible(not widget.isVisible())
        if reason == QSystemTrayIcon.Trigger else None
    )
    tray.show()
    return tray


# --------------------------------------------------------------------------- #
#  main
# --------------------------------------------------------------------------- #
def main() -> None:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    cfg = load_config()
    widget = MonitorWidget(cfg)
    widget.show()

    # giữ tham chiếu để tray không bị thu gom
    widget._tray = setup_tray(app, widget)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
