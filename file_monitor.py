import os
import sys
import json
import re
import threading
import time
import subprocess
import logging
from collections import deque
from datetime import datetime
from typing import Optional, Callable, Tuple
import tkinter.messagebox as messagebox
import tkinter.filedialog as filedialog

import customtkinter as ctk

# 모듈 레벨 로거 설정 (debug_mode는 설정 파일 로드 후 업데이트 가능)
logger = logging.getLogger('FileMonitor')
if not logger.handlers:
    _log_handler = logging.StreamHandler()
    _log_handler.setFormatter(logging.Formatter('%(levelname)s [FileMonitor]: %(message)s'))
    logger.addHandler(_log_handler)
logger.setLevel(logging.WARNING)  # 기본값: WARNING 이상만 출력 (debug_mode=True시 DEBUG로 변경)

# 사용자용 로그 파일 전용 로거. 모듈 logger와 레벨/핸들러가 독립이라
# debug_mode를 켜고 끄는 것과 무관하게 UI 로그를 그대로 파일에 남긴다.
file_logger = logging.getLogger('FileMonitor.userlog')
file_logger.propagate = False
file_logger.setLevel(logging.INFO)

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    TKDND_AVAILABLE = True
    logger.debug("tkinterdnd2 import 성공")

    # tkinterdnd2 경로를 환경 변수에 추가 (PyInstaller 호환)
    try:
        import tkinterdnd2

        # 패키지 경로는 개발/PyInstaller/Nuitka 모두 __file__ 기준으로 동일하게 해석됨
        # (sys._MEIPASS는 PyInstaller 전용이라 Nuitka 빌드에서 AttributeError)
        TKDND_LIB_PATH = os.path.dirname(tkinterdnd2.__file__)

        if TKDND_LIB_PATH not in os.environ.get('PATH', ''):
            os.environ['PATH'] = TKDND_LIB_PATH + os.pathsep + os.environ.get('PATH', '')
        logger.debug("tkinterdnd2 라이브러리 경로: %s", TKDND_LIB_PATH)
    except Exception as e:
        TKDND_LIB_PATH = ""
        logger.warning("tkinterdnd2 경로 설정 오류: %s", e)

except Exception as e:
    logger.debug("tkinterdnd2 import 실패: %s (%s)", e, type(e).__name__)

    # Python 3.13 + tix 오류 확인
    python_version = sys.version_info
    if python_version.major == 3 and python_version.minor >= 13 and 'tix' in str(e):
        logger.warning(
            "Python %d.%d에서 tkinter.tix 모듈이 제거되어 tkinterdnd2가 작동하지 않습니다. "
            "'파일 선택' 버튼으로 모든 기능을 사용할 수 있습니다.",
            python_version.major, python_version.minor
        )
    else:
        logger.debug("tkinterdnd2 사용 불가 - '파일 선택' 버튼으로 모든 기능을 사용할 수 있습니다.")

    DND_FILES = None
    TkinterDnD = None
    TKDND_AVAILABLE = False
    TKDND_LIB_PATH = ""

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
import pystray
from PIL import Image, ImageDraw
import queue

# pyhwpx import (PyInstaller가 감지할 수 있도록 상단에서 import)
try:
    import pyhwpx
    PYHWPX_AVAILABLE = True
except ImportError:
    PYHWPX_AVAILABLE = False
    pyhwpx = None

# PyInstaller 호환 경로 설정
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ── 앱 폰트 ──────────────────────────────────────────────────────────
# Tk 초기화 후 MonitorApp.__init__ 에서 _init_app_font() 호출
_APP_FONT_FAMILY: str = "Malgun Gothic"

def _init_app_font() -> None:
    """Pretendard 설치 여부 확인 후 전역 폰트 패밀리 결정."""
    global _APP_FONT_FAMILY
    try:
        import tkinter.font as tkfont
        if "Pretendard" in tkfont.families():
            _APP_FONT_FAMILY = "Pretendard"
            return
    except Exception:
        pass
    _APP_FONT_FAMILY = "Malgun Gothic"

def _font(size: int, weight: str = "normal") -> "ctk.CTkFont":
    return ctk.CTkFont(family=_APP_FONT_FAMILY, size=size, weight=weight)

CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

# 날짜 헤더 관련 정규식 패턴
EXISTING_PREFIX_PATTERN = re.compile(r'^\d{6}[\s_\-]')
LONG_DATE_PREFIX_PATTERN = re.compile(r'^(\d{8})([\s_\-]*)(.*)')
PERIOD_DATE_PREFIX_PATTERN = re.compile(r'^(\d{4})([.\-_])(\d{2})\2(\d{2})([\s_\-]*)(.*)')
SHORT_PERIOD_DATE_PREFIX_PATTERN = re.compile(r'^(\d{2})([.\-_])(\d{2})\2(\d{2})([\s_\-]*)(.*)')
SIX_DIGIT_PREFIX_PATTERN = re.compile(r'^(\d{6})([\s_\-]+)(.*)')
EMPHASIS_PREFIX_PATTERN = re.compile(r'^([★☆]+)\s*(.*)', re.DOTALL)

# (패턴, match → YYMMDD, 나머지 이름의 그룹 번호). 앞에서부터 먼저 맞는 규칙을 쓴다.
DATE_PREFIX_RULES = (
    (LONG_DATE_PREFIX_PATTERN, lambda m: m.group(1)[2:], 3),
    (PERIOD_DATE_PREFIX_PATTERN, lambda m: m.group(1)[2:] + m.group(3) + m.group(4), 6),
    (SHORT_PERIOD_DATE_PREFIX_PATTERN, lambda m: m.group(1) + m.group(3) + m.group(4), 6),
    (SIX_DIGIT_PREFIX_PATTERN, lambda m: m.group(1), 3),
)

ALLOWED_EXTENSIONS = {'.pdf', '.hwp', '.hwpx', '.hwpm', '.doc', '.docx',
                      '.ppt', '.pptx', '.xls', '.xlsx', '.txt', '.zip'}

# PDF 변환 가능한 한글 확장자
HWP_EXTENSIONS = ('.hwp', '.hwpx')

# 기본 한컴 PDF 프린터 이름
DEFAULT_HANCOM_PDF_PRINTER = "Hancom PDF"

# 로그 텍스트박스 최대 라인 수
MAX_LOG_LINES = 1000

# 드롭 기능을 쓸 수 없을 때 드롭 영역에 표시할 안내
DROP_DISABLED_TEXT = "파일 선택 버튼을 사용하세요 (드롭 기능 비활성)"

# 로그 레벨별 텍스트 색상 (키 집합이 곧 유효한 로그 레벨)
LOG_COLORS = {
    "info": "#a0a0a0",
    "success": "#4caf50",
    "warning": "#ff9800",
    "error": "#f44336",
}

# 재시도 설정
MAX_FILE_RENAME_RETRIES = 10
MAX_HWP_INIT_RETRIES = 5
# 폴링 횟수 × FILE_SIZE_CHECK_WAIT = 총 대기시간
CONVERT_WAIT_RETRIES = 30    # 변환 결과 파일이 생성될 때까지 (3초)
FILE_READY_RETRIES = 50      # 감지된 파일이 안정될 때까지 (5초)

# 대기 시간 (초)
FILE_LOCK_WAIT = 0.3
HWP_QUIT_WAIT = 0.5
FILE_SIZE_CHECK_WAIT = 0.1

# 타임아웃
QUEUE_GET_TIMEOUT = 1.0
# 큐가 이만큼 비어 있어야 한컴 인스턴스를 종료한다. 모니터링 경로는 파일당
# HWPX 변환(최대 60초)을 거쳐 띄엄띄엄 들어오므로, 짧으면 인스턴스가 매번 재기동된다.
HWP_IDLE_TIMEOUT = 10.0

# 안정화 판정에 필요한 연속 동일 크기 횟수
FILE_STABLE_COUNT = 3

# 동시에 처리할 감지 파일 수 상한 (HwpxConverter.exe / COM 동시 실행 폭증 방지)
MAX_CONCURRENT_FILES = 4

# 처리 완료 파일 재감지 방지 유지 시간
PROCESSED_FILE_TIMEOUT = 30.0


def parse_dnd_files(drop_text: str) -> list:
    """드롭된 파일 경로 문자열 파싱"""
    if not drop_text:
        return []
    
    parts = re.findall(r'\{[^}]*\}|[^\s]+', drop_text)
    filepaths = []
    for part in parts:
        item = part.strip()
        if item.startswith("{") and item.endswith("}"):
            item = item[1:-1]
        if item:
            filepaths.append(item)
    return filepaths


def wait_for_stable_file(path: str, max_retries: int = CONVERT_WAIT_RETRIES,
                         stable_count: int = 1, check_open: bool = False) -> bool:
    """파일이 생성되고 크기가 안정화될 때까지 폴링.

    안정화됐거나, 안정화 확인은 못 했어도 파일이 존재하면 True (느린 디스크 대응).
    총 대기시간 = max_retries × FILE_SIZE_CHECK_WAIT.
    check_open=True면 다른 프로세스가 파일을 잡고 있지 않은지도 확인한다.
    """
    last_size = -1
    stable = 0
    for _ in range(max_retries):
        try:
            size = os.path.getsize(path)
            if check_open:
                with open(path, 'rb'):
                    pass
        except OSError:
            # 미생성이거나 다른 프로세스가 잡고 있음 — 정상 폴링과 같은 간격으로 재시도해야
            # max_retries가 곧 총 대기시간(= max_retries × FILE_SIZE_CHECK_WAIT)이 된다
            stable = 0
            time.sleep(FILE_SIZE_CHECK_WAIT)
            continue

        if size == last_size:
            stable += 1
            if stable >= stable_count:
                return True
        else:
            stable = 0
            last_size = size
        time.sleep(FILE_SIZE_CHECK_WAIT)
    return os.path.exists(path)


def resolve_pdf_output_dir(config: 'ConfigManager') -> Optional[str]:
    """설정된 PDF 출력 폴더 (비어 있으면 None = 원본 파일과 같은 폴더)"""
    return config.get("pdf_output_folder", "").strip() or None


def scan_files_by_extensions(folder_path: str, extensions) -> list:
    """폴더 내 파일 중 지정 확장자에 해당하는 경로 목록 반환 (확장자 대소문자 무시)"""
    exts = {ext.lower() for ext in extensions}
    target_files = []
    try:
        with os.scandir(folder_path) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                if os.path.splitext(entry.name)[1].lower() in exts:
                    target_files.append(entry.path)
    except OSError:
        pass
    return target_files


class ConfigManager:
    """설정 파일 관리 클래스"""
    
    DEFAULT_CONFIG = {
        "monitor_folder": "",
        "extensions": [".hwp", ".hwpx", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"],
        "pdf_output_folder": "",  # 빈 문자열이면 원본 파일과 같은 폴더에 저장
        "hwpx_converter_path": r"C:\Program Files (x86)\Hnc\HwpxConverter\HwpxConverter.exe",
        "hancom_pdf_printer": DEFAULT_HANCOM_PDF_PRINTER,  # 한컴 PDF 프린터 이름 (설정에서 변경 가능)
        "save_logs": False,
        "log_file_path": "monitor_log.txt",
        "window_geometry": "800x600",
        "theme": "dark",
        "debug_mode": False,
        "auto_convert_pdf": True
    }
    
    def __init__(self, config_path: str = CONFIG_PATH):
        self.config_path = config_path
        self.config = self.load_config()
    
    def load_config(self) -> dict:
        """설정 파일 로드"""
        try:
            if os.path.exists(self.config_path):
                with open(self.config_path, 'r', encoding='utf-8') as f:
                    # 저장된 값이 기본값을 덮어쓰되, 누락 키는 기본값으로 채워짐
                    return {**self.DEFAULT_CONFIG, **json.load(f)}
        except Exception as e:
            logger.error("설정 파일 로드 오류: %s", e)

        # 기본 설정 반환
        return self.DEFAULT_CONFIG.copy()
    
    def save_config(self):
        """설정 파일 저장"""
        try:
            with open(self.config_path, 'w', encoding='utf-8') as f:
                json.dump(self.config, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error("설정 파일 저장 오류: %s", e)
    
    def get(self, key: str, default=None):
        """설정 값 가져오기"""
        return self.config.get(key, default)
    
    def batch_update(self, updates: dict):
        """여러 설정을 한 번에 업데이트하고 저장 (파일 I/O 1회)"""
        self.config.update(updates)
        self.save_config()


class DateHeaderProcessor:
    """날짜 헤더 처리 클래스"""
    
    @staticmethod
    def _rename_with_retry(old_filepath: str, new_filepath: str) -> Tuple[Optional[str], Optional[str]]:
        """파일 이름 변경을 재시도와 함께 수행
        
        Args:
            old_filepath: 원본 파일 경로
            new_filepath: 새 파일 경로
            
        Returns:
            (새 파일명, 에러 메시지) 튜플
        """
        retry_count = 0
        while retry_count < MAX_FILE_RENAME_RETRIES:
            try:
                # 잠긴 파일은 rename이 PermissionError를 던지므로 사전 프로브가 필요 없다
                os.rename(old_filepath, new_filepath)
                return os.path.basename(new_filepath), None

            except (OSError, IOError, PermissionError) as e:
                retry_count += 1
                if retry_count >= MAX_FILE_RENAME_RETRIES:
                    return None, f"파일 이름 변경 실패: {str(e)}"
                time.sleep(FILE_LOCK_WAIT)
            except Exception as e:
                return None, f"예상치 못한 오류: {str(e)}"
    
    @staticmethod
    def shorten_date_prefix(filename: str) -> Optional[str]:
        """기존 날짜 헤더를 YYMMDD 형식으로 변환 (6자리 뒤 _, -는 공백으로 정규화)"""
        for pattern, to_yymmdd, rest_group in DATE_PREFIX_RULES:
            match = pattern.match(filename)
            if match:
                rest = match.group(rest_group).lstrip(' \t_-')
                return f"{to_yymmdd(match)} {rest}"
        return None
    
    @staticmethod
    def get_preferred_date(filepath: str) -> str:
        """파일의 생성/수정 시간 중 최신값을 YYMMDD 형식으로 반환"""
        st = os.stat(filepath)
        best_time = max(st.st_ctime, st.st_mtime)
        return datetime.fromtimestamp(best_time).strftime("%y%m%d")
    
    @staticmethod
    def add_date_prefix(filepath: str, filename: str) -> str:
        """파일명 앞에 날짜 접두사 추가"""
        date = DateHeaderProcessor.get_preferred_date(filepath)
        return f"{date} {filename}"
    
    @staticmethod
    def _strip_emphasis_prefix(filename: str) -> str:
        """파일명 앞의 강조 문자(★, ☆)를 제거"""
        match = EMPHASIS_PREFIX_PATTERN.match(filename)
        return match.group(2) if match else filename

    @staticmethod
    def rename_file_with_date(filepath: str) -> Tuple[Optional[str], Optional[str]]:
        """파일에 날짜 접두사 추가.

        Returns:
            (새 파일명, 에러 메시지). 바꿀 것이 없으면 (None, None) — 실패가 아니다.
        """
        original_filename = os.path.basename(filepath)

        if not os.path.isfile(filepath):
            return None, "파일이 아닙니다"

        ext = os.path.splitext(original_filename)[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            return None, f"지원하지 않는 확장자: {ext}"

        # 강조 문자(★, ☆) 제거
        filename = DateHeaderProcessor._strip_emphasis_prefix(original_filename)

        # 이미 날짜 접두사가 있는 경우 통일된 형식으로 변환
        if EXISTING_PREFIX_PATTERN.match(filename):
            new_filename = DateHeaderProcessor.shorten_date_prefix(filename)
            if new_filename and new_filename != original_filename:
                new_filepath = os.path.join(os.path.dirname(filepath), new_filename)
                return DateHeaderProcessor._rename_with_retry(filepath, new_filepath)
            return None, None  # 이미 원하는 형식 — 실패가 아님

        # 날짜 접두사 추가
        new_filename = DateHeaderProcessor.shorten_date_prefix(filename)
        if not new_filename:
            new_filename = DateHeaderProcessor.add_date_prefix(filepath, filename)

        if new_filename == original_filename:
            return None, None  # 바꿀 것이 없음 — 실패가 아님

        new_filepath = os.path.join(os.path.dirname(filepath), new_filename)
        return DateHeaderProcessor._rename_with_retry(filepath, new_filepath)


class HWPXConverter:
    """HWP → HWPX 변환 클래스"""
    
    @staticmethod
    def convert_hwp_to_hwpx(filepath: str, converter_path: str) -> Tuple[bool, Optional[str]]:
        """HWP 파일을 HWPX로 변환하고, 성공 시 원본 삭제

        Returns:
            (성공 여부, 성공 시 생성된 .hwpx 경로 / 실패 시 오류 메시지)
        """
        if not os.path.exists(filepath):
            return False, f"파일을 찾을 수 없습니다: {filepath}"

        if not filepath.lower().endswith('.hwp'):
            return False, f"HWP 파일이 아닙니다: {filepath}"

        filename = os.path.basename(filepath)
        name_wo_ext = os.path.splitext(filename)[0]
        hwpx_path = os.path.join(os.path.dirname(filepath), name_wo_ext + ".hwpx")
        
        try:
            subprocess.run([converter_path, filepath], capture_output=True, timeout=60)

            # 변환 결과 파일이 생성되고 크기가 안정화될 때까지 대기
            if wait_for_stable_file(hwpx_path):
                # 변환 성공 시 원본 삭제
                try:
                    os.remove(filepath)
                    return True, hwpx_path
                except (OSError, PermissionError) as e:
                    return False, f"원본 파일 삭제 실패 ({filepath}): {str(e)}"

            # 최대 재시도 초과 → 변환 실패
            return False, f"변환 실패: HWPX 파일이 생성되지 않았습니다 ({hwpx_path})"
                
        except subprocess.TimeoutExpired:
            return False, f"변환 시간 초과: {filepath}"
        except FileNotFoundError:
            return False, f"변환기 실행 파일을 찾을 수 없습니다: {converter_path}"
        except (OSError, IOError) as e:
            return False, f"파일 시스템 오류: {str(e)}"
        except Exception as e:
            return False, f"예상치 못한 변환 오류 ({filepath}): {str(e)}"


class PDFConverterQueue:
    """PDF 변환 작업 큐 관리 클래스 (순차 처리)"""
    
    def __init__(self, log_callback: Optional[Callable] = None, stats_callback: Optional[Callable] = None, config: Optional['ConfigManager'] = None):
        self.queue = queue.Queue()
        self.log_callback = log_callback
        self.stats_callback = stats_callback  # 통계 업데이트 콜백
        self.config = config  # 설정 참조 (프린터 이름 등 런타임 조회용)
        self.is_processing = False
        self.processing_thread = None
        self.lock = threading.Lock()  # 동시 접근 방지
        self.com_initialized = False
        self.hwp = None  # 한컴 인스턴스 (큐 스레드가 소유, 여러 건에 재사용)
        self.hwp_unavailable = False  # 인스턴스 생성이 끝내 실패하면 이후 건은 즉시 포기

    def _log(self, message: str, level: str = "info") -> None:
        if self.log_callback:
            self.log_callback(message, level)

    def _stat(self, result: str) -> None:
        if self.stats_callback:
            self.stats_callback(result)

    def add_task(self, filepath: str, output_dir: Optional[str], filename: str) -> None:
        """PDF 변환 작업을 큐에 추가
        
        Args:
            filepath: 변환할 파일 경로
            output_dir: PDF 출력 디렉토리 (None이면 원본 폴더)
            filename: 파일명 (로깅용)
        """
        self.queue.put((filepath, output_dir, filename))
        self._start_processing()
    
    def _start_processing(self):
        """처리 스레드 시작 (이미 실행 중이면 무시)"""
        with self.lock:
            if not self.is_processing:
                self.is_processing = True
                self.processing_thread = threading.Thread(target=self._process_queue, daemon=True)
                self.processing_thread.start()
    
    def _initialize_com(self) -> bool:
        """COM 초기화

        Returns:
            초기화 성공 여부
        """
        try:
            import pythoncom
            try:
                pythoncom.CoInitialize()
                return True
            except pythoncom.com_error as e:
                # 이미 초기화된 경우:
                #   CO_E_ALREADYINITIALIZED = -2147221008 (0x80040110) - 같은 스레드에서 재초기화
                #   RPC_E_CHANGED_MODE = -2147417850 (0x80010106) - 다른 스레드 모델로 이미 초기화
                # 두 경우 모두 COM은 정상 사용 가능
                ALREADY_INITIALIZED_CODES = {-2147221008, -2147417850}
                error_code = e.args[0] if hasattr(e, 'args') and e.args else None
                if error_code in ALREADY_INITIALIZED_CODES:
                    return True
                # 기타 COM 오류: 실제 초기화 실패
                self._log(f"COM 초기화 실패 (code={error_code}): {e}", "warning")
                return False
            except Exception:
                # COM 관련이 아닌 예외: 실패로 처리
                return False
        except Exception:
            return False  # pythoncom이 없거나(ImportError) 그 밖의 실패
    
    def _get_hwp(self):
        """한컴 인스턴스 반환 (없으면 생성). 큐가 유휴 상태가 될 때까지 재사용됨."""
        if self.hwp is not None:
            return self.hwp
        if self.hwp_unavailable:
            return None  # 한 번 확정된 실패는 큐 전체에 대해 재시도하지 않음
        if not PYHWPX_AVAILABLE or pyhwpx is None:
            self._log("pyhwpx 라이브러리가 설치되지 않았습니다", "error")
            self.hwp_unavailable = True
            return None
        if not self.com_initialized:
            self._log("COM 초기화에 실패하여 PDF 변환을 사용할 수 없습니다", "error")
            self.hwp_unavailable = True
            return None

        for attempt in range(MAX_HWP_INIT_RETRIES):
            try:
                self.hwp = pyhwpx.Hwp(new=True, visible=False)
                self._log("한컴오피스 인스턴스 시작", "info")
                return self.hwp
            except Exception as e:
                if attempt == MAX_HWP_INIT_RETRIES - 1:
                    self._log(f"한컴오피스 인스턴스 생성 실패: {str(e)}", "error")
                    self.hwp_unavailable = True
                    return None
                time.sleep(HWP_QUIT_WAIT)  # 이전 인스턴스가 완전히 종료될 때까지 대기
        return None

    @staticmethod
    def _quit_hwp(hwp) -> None:
        """떼어낸 인스턴스를 종료. self.lock을 잡지 않은 상태에서 호출할 것
        (Quit + 대기 동안 add_task를 호출한 Tk 메인 스레드가 멈추면 안 된다)."""
        if hwp is None:
            return
        try:
            hwp.Quit()
        except Exception:
            pass  # 종료 중 오류는 무시
        time.sleep(HWP_QUIT_WAIT)  # 한컴오피스가 완전히 종료될 때까지 대기 (중요!)

    def _release_hwp(self):
        """현재 인스턴스를 떼어내고 종료 (변환 실패로 상태가 의심될 때)"""
        hwp, self.hwp = self.hwp, None
        self._quit_hwp(hwp)

    def _cleanup_com(self):
        """COM 정리 (스레드당 1회, CoInitialize와 짝을 맞춘다)"""
        if self.com_initialized:
            self.com_initialized = False  # 이중 CoUninitialize 방지
            try:
                import pythoncom
                pythoncom.CoUninitialize()
            except Exception:
                pass
    
    def _process_queue(self):
        """큐의 작업을 순차적으로 처리"""
        # COM 초기화
        self.com_initialized = self._initialize_com()
        # 배치 단위로 재평가 — 한컴이 잠시 죽어 있었다고 앱 수명 내내 포기하면 안 된다
        self.hwp_unavailable = False
        last_task_at = time.monotonic()
        handed_off = False  # 정상 종료로 인스턴스를 이미 떼어냈는지 (지역 플래그 — 스레드 간 혼동 없음)

        try:
            while True:
                try:
                    filepath, output_dir, filename = self.queue.get(timeout=QUEUE_GET_TIMEOUT)
                    try:
                        self._log(f"PDF 변환 시작: {filename}", "info")

                        # 한컴 인스턴스 확보 (첫 건에서만 생성, 이후 재사용)
                        hwp = self._get_hwp()
                        if hwp is None:
                            self._log(f"PDF 변환 실패 ({filename}): 한컴오피스가 설치되지 않았거나 COM 접근이 불가능합니다", "error")
                            self._stat("failed")
                            continue

                        # PDF 변환 실행 (순차 처리 보장, 설정에서 프린터 이름 조회)
                        printer_name = self.config.get("hancom_pdf_printer", DEFAULT_HANCOM_PDF_PRINTER) if self.config else DEFAULT_HANCOM_PDF_PRINTER
                        success, result = PDFConverter.convert_hwp_to_pdf(hwp, filepath, output_dir, printer_name=printer_name)

                        if success:
                            self._log(f"PDF 변환 완료: {result} ({output_dir or '원본 폴더'})", "success")
                            self._stat("success")
                        else:
                            self._log(f"PDF 변환 실패 ({filename}): {result}", "error")
                            self._stat("failed")
                            # 인스턴스 상태가 깨졌을 수 있으므로 다음 건은 새 인스턴스로 처리
                            self._release_hwp()
                    finally:
                        self.queue.task_done()
                        # 유휴 판정은 "작업이 끝난 시점"부터 — 변환에 걸린 시간을
                        # 유휴로 세면 긴 변환마다 인스턴스가 재기동된다
                        last_task_at = time.monotonic()

                except queue.Empty:
                    # 유휴가 짧으면 인스턴스를 쥔 채 다음 작업을 기다린다 (재기동 방지)
                    if time.monotonic() - last_task_at < HWP_IDLE_TIMEOUT:
                        continue
                    # 인스턴스 분리는 lock 안에서 (add_task가 띄운 새 스레드가 물지 못하게),
                    # 실제 Quit은 lock 밖에서 (Tk 메인 스레드의 add_task를 막지 않게)
                    with self.lock:
                        if not self.queue.empty():
                            continue
                        idle_hwp, self.hwp = self.hwp, None
                        self.is_processing = False
                    self._quit_hwp(idle_hwp)
                    handed_off = True
                    break
                except Exception as e:
                    self._log(f"PDF 변환 큐 처리 오류: {str(e)}", "error")
                    self._stat("failed")
                    self._release_hwp()
        finally:
            # 예외로 빠져나온 경우에만 정리. 정상 종료 후 이미 다음 스레드가 만든
            # 인스턴스를 여기서 죽이면 안 되므로 지역 플래그로 판정한다.
            if not handed_off:
                with self.lock:
                    orphan, self.hwp = self.hwp, None
                    self.is_processing = False
                self._quit_hwp(orphan)
            self._cleanup_com()  # CoInitialize와 짝 — 스레드당 1회


class PDFConverter:
    """PDF 변환 클래스"""
    
    @staticmethod
    def convert_hwp_to_pdf(hwp, filepath: str, output_dir: Optional[str] = None, printer_name: str = DEFAULT_HANCOM_PDF_PRINTER) -> Tuple[bool, Optional[str]]:
        """HWP/HWPX 파일을 PDF로 변환

        hwp 인스턴스의 생성/종료는 호출 측 PDFConverterQueue가 관리한다.
        (여러 건 변환 시 인스턴스를 재사용하기 위함)
        """
        if output_dir is None:
            output_dir = os.path.dirname(filepath)
        else:
            try:
                os.makedirs(output_dir, exist_ok=True)
            except OSError as e:
                return False, f"출력 폴더 생성 실패: {str(e)}"

        output_filename = os.path.splitext(os.path.basename(filepath))[0] + ".pdf"
        output_path = os.path.join(output_dir, output_filename)
        
        try:
            hwp.Open(filepath)
            
            action = hwp.CreateAction("Print")
            pset = action.CreateSet()
            action.GetDefault(pset)
            
            pset.SetItem("PrintMethod", 0)
            pset.SetItem("PrinterName", printer_name)
            pset.SetItem("FileName", output_path)
            pset.SetItem("SaveToFile", True)
            
            action.Execute(pset)

            if wait_for_stable_file(output_path):
                return True, output_filename
            return False, "PDF 파일이 생성되지 않았습니다"


        except Exception as e:
            return False, str(e)
        finally:
            PDFConverter._close_document(hwp)

    @staticmethod
    def _close_document(hwp) -> None:
        """인스턴스는 유지한 채 현재 문서만 닫음 (저장 안 함, 대화상자 없음)"""
        # ponytail: pyhwpx 버전에 따라 Clear 노출이 달라 COM 원본 API로 폴백
        try:
            hwp.Clear(1)  # 1 = 저장하지 않고 버림
        except Exception:
            try:
                hwp.XHwpDocuments.Close(False)
            except Exception:
                pass


class FileMonitorHandler(FileSystemEventHandler):
    """파일 시스템 이벤트 핸들러"""
    
    # 크롬 등 브라우저의 임시 다운로드 파일 확장자
    TEMP_EXTENSIONS = {'.crdownload', '.tmp', '.part', '.download'}
    
    def __init__(self, callback: Callable, extensions: list):
        super().__init__()
        self.callback = callback
        self.extensions = [ext.lower() for ext in extensions]
        self.processing_files = set()  # 중복 처리 방지
        self.processed_files = {}  # 처리 완료된 파일 → 재감지 방지 만료 시각 (monotonic)
        self._files_lock = threading.Lock()  # processing_files/processed_files 스레드 안전성 보장
        # 동시 처리 상한. ThreadPoolExecutor 대신 데몬 스레드 + 세마포어를 쓰는 이유는
        # 종료 시 진행 중인 60초짜리 HWPX 변환을 기다리지 않기 위해서다.
        self._slots = threading.Semaphore(MAX_CONCURRENT_FILES)
    
    def _should_process_file(self, filepath: str) -> bool:
        """파일을 처리해야 하는지 확인"""
        # 문자열 판정을 먼저 (걸러질 이벤트에 stat 비용을 쓰지 않도록)
        filename = os.path.basename(filepath)

        # Office 임시 파일 무시 (~$로 시작하는 파일)
        if filename.startswith('~$'):
            return False

        ext = os.path.splitext(filepath)[1].lower()
        if ext in self.TEMP_EXTENSIONS:
            return False

        if ext not in self.extensions:
            return False

        # 이미 날짜 접두사가 있는 파일은 처리하지 않음 (재감지 방지)
        if EXISTING_PREFIX_PATTERN.match(filename):
            return False

        with self._files_lock:
            if filepath in self.processing_files:
                return False
            if self.processed_files.get(filepath, 0.0) > time.monotonic():
                return False

        return os.path.exists(filepath)

    def mark_processed(self, filepath: str):
        """처리 완료로 표시 (일정 시간 재감지 방지, 스레드 안전).

        만료 항목은 표시할 때마다 함께 청소해 무한정 커지지 않게 한다.
        """
        now = time.monotonic()
        with self._files_lock:
            self.processed_files = {p: exp for p, exp in self.processed_files.items() if exp > now}
            self.processed_files[filepath] = now + PROCESSED_FILE_TIMEOUT

    def _process_file(self, filepath: str):
        """파일 처리 (공통 로직).

        watchdog의 디스패치 스레드는 이벤트를 옵저버 락 안에서 처리하므로 여기서
        블로킹하면 stop()/unschedule까지 막힌다. 안정화 대기는 워커 스레드에서 한다.
        """
        if not self._should_process_file(filepath):
            return

        # 원자적 check-then-add로 중복 처리 방지 (스레드 안전)
        with self._files_lock:
            if filepath in self.processing_files:
                return
            self.processing_files.add(filepath)

        def callback_wrapper():
            try:
                with self._slots:  # 동시 처리 상한
                    # 파일이 완전히 준비될 때까지 대기
                    if not wait_for_stable_file(filepath, FILE_READY_RETRIES,
                                                FILE_STABLE_COUNT, check_open=True):
                        return
                    self.callback(filepath)
                    self.mark_processed(filepath)  # 재감지 방지
            finally:
                with self._files_lock:
                    self.processing_files.discard(filepath)

        threading.Thread(target=callback_wrapper, daemon=True).start()
    
    def on_created(self, event):
        """파일 생성 이벤트 처리"""
        if event.is_directory:
            return
        
        filepath = event.src_path
        self._process_file(filepath)
    
    def on_moved(self, event):
        """파일 이동/이름 변경 이벤트 처리 (크롬 다운로드 완료 시 발생)"""
        if event.is_directory:
            return
        
        # 크롬 등은 임시 파일(.crdownload)을 최종 파일명으로 변경
        # event.dest_path가 최종 파일 경로
        filepath = event.dest_path
        self._process_file(filepath)


class FileMonitor:
    """파일 모니터링 클래스"""
    
    def __init__(self, config: ConfigManager, log_callback: Optional[Callable] = None):
        self.config = config
        self.log_callback = log_callback
        self.observer: Optional[Observer] = None
        self.event_handler: Optional[FileMonitorHandler] = None
        self.is_monitoring = False
        self.stats = {"success": 0, "failed": 0}
        # PDF 변환 큐 초기화 (순차 처리)
        self.pdf_queue = PDFConverterQueue(
            log_callback=log_callback,
            stats_callback=self._update_stats,
            config=config
        )

    def _log(self, message: str, level: str = "info") -> None:
        if self.log_callback:
            self.log_callback(message, level)

    def _update_stats(self, result: str):
        """통계 업데이트 (PDF 변환 큐에서 호출)"""
        if result == "success":
            self.stats["success"] += 1
        elif result == "failed":
            self.stats["failed"] += 1
    
    def start_monitoring(self, folder_path: str) -> bool:
        """모니터링 시작
        
        Args:
            folder_path: 모니터링할 폴더 경로
            
        Returns:
            모니터링 시작 성공 여부
        """
        if self.is_monitoring:
            self.stop_monitoring()
        
        if not os.path.exists(folder_path):
            self._log(f"오류: 폴더를 찾을 수 없습니다: {folder_path}", "error")
            return False

        try:
            self.event_handler = FileMonitorHandler(
                callback=lambda fp: self.process_file(fp, auto_pdf=True),
                extensions=self.config.get("extensions", [])
            )

            self.observer = Observer()
            self.observer.schedule(self.event_handler, folder_path, recursive=False)
            self.observer.start()
            self.is_monitoring = True
            return True
        except Exception as e:
            self._log(f"모니터링 시작 실패: {str(e)}", "error")
            return False

    def stop_monitoring(self):
        """모니터링 중지"""
        if self.observer:
            self.observer.stop()
            self.observer.join()
            self.observer = None
        self.is_monitoring = False
        self._log("모니터링 중지", "info")
    
    def process_existing_files(self, folder_path: str):
        """기존 파일들을 1회 처리 (모니터링 없이)"""
        if not os.path.exists(folder_path):
            self._log(f"오류: 폴더를 찾을 수 없습니다: {folder_path}", "error")
            return

        try:
            target_files = scan_files_by_extensions(folder_path, self.config.get("extensions", []))

            if not target_files:
                self._log("처리할 파일이 없습니다.", "info")
                return

            self._log(f"총 {len(target_files)}개 파일 처리 시작", "info")

            for filepath in target_files:
                self.process_file(filepath)

            self._log(f"기존 파일 처리 완료: {len(target_files)}개 파일", "success")

        except Exception as e:
            self._log(f"기존 파일 처리 오류: {str(e)}", "error")
    
    def _enqueue_pdf(self, filepath: str):
        """파일을 PDF 변환 큐에 추가 (출력 폴더 설정 반영)"""
        filename = os.path.basename(filepath)
        self._log(f"PDF 자동 변환 예약: {filename}", "info")
        self.pdf_queue.add_task(filepath, resolve_pdf_output_dir(self.config), filename)

    def process_file(self, filepath: str, auto_pdf: bool = False):
        """파일 처리 (날짜 헤더 추가 + HWP→HWPX 변환).

        auto_pdf=True (모니터링 경로)이고 auto_convert_pdf 설정이 켜져 있으면
        HWP/HWPX 결과를 PDF 변환 큐에 추가한다. '1회 실행'은 auto_pdf=False.
        """
        filename = os.path.basename(filepath)
        ext = os.path.splitext(filepath)[1].lower()

        # 접두사 있는 파일을 여기서 거르지 않는다 — 감시 경로는 _should_process_file이
        # 이미 걸렀고, '1회 실행'은 기존 접두사를 6자리로 정규화해야 한다
        self._log(f"파일 감지: {filename}", "info")

        # 날짜 헤더 추가
        try:
            new_filename, error = DateHeaderProcessor.rename_file_with_date(filepath)
            if error:
                self._log(f"날짜 헤더 추가 실패 ({filename}): {error}", "warning")
            elif new_filename:
                self._log(f"날짜 헤더 추가 완료: {filename} → {new_filename}", "success")
                new_filepath = os.path.join(os.path.dirname(filepath), new_filename)
                # 변경된 경로를 처리 완료로 표시해 이름 변경 이벤트의 재감지를 막는다
                if self.event_handler:
                    self.event_handler.mark_processed(new_filepath)
                filepath = new_filepath
                filename = new_filename
                self._update_stats("success")
        except Exception as e:
            self._log(f"날짜 헤더 추가 오류 ({filename}): {str(e)}", "error")
            self._update_stats("failed")

        # HWP → HWPX 변환
        pdf_source: Optional[str] = None
        if ext == '.hwp':
            try:
                self._log(f"HWPX 변환 시작: {filename}", "info")

                converter_path = self.config.get("hwpx_converter_path", "")
                if not converter_path:
                    self._log(f"HWPX 변환 실패 ({filename}): 변환기 경로가 설정되지 않았습니다", "error")
                    self._update_stats("failed")
                    return

                success, result = HWPXConverter.convert_hwp_to_hwpx(filepath, converter_path)

                if success:
                    # 성공 시 result는 생성된 .hwpx 경로 (경로 규칙을 호출부가 다시 만들지 않도록)
                    self._log(f"HWPX 변환 완료: {filename} → {os.path.basename(result)}", "success")
                    self._update_stats("success")
                    pdf_source = result
                    if self.event_handler:
                        self.event_handler.mark_processed(pdf_source)
                else:
                    self._log(f"HWPX 변환 실패 ({filename}): {result}", "error")
                    self._update_stats("failed")
            except Exception as e:
                self._log(f"HWPX 변환 오류 ({filename}): {str(e)}", "error")
                self._update_stats("failed")
        elif ext == '.hwpx':
            pdf_source = filepath

        # 자동 PDF 변환 (모니터링 경로 + 설정 활성 시, HWP/HWPX 대상만)
        if pdf_source and auto_pdf and self.config.get("auto_convert_pdf", True):
            self._enqueue_pdf(pdf_source)


if TKDND_AVAILABLE:
    class DnDCTk(ctk.CTk, TkinterDnD.DnDWrapper):
        """드래그 앤 드롭을 지원하는 CTk 루트.

        DnDWrapper는 클래스 본문에서만 동작하고 __init__이 없다(object.__init__).
        tkdnd 실제 로드는 auto_path 설정 후 _ensure_tkdnd_loaded가 수행한다.
        """
else:
    DnDCTk = ctk.CTk  # 드래그 앤 드롭 비활성


class MonitorApp(DnDCTk):
    """메인 애플리케이션 클래스"""
    
    def __init__(self):
        super().__init__()
        _init_app_font()  # Tk 초기화 후 폰트 패밀리 결정

        # 설정
        self.config_manager = ConfigManager()
        # 디버그 모드 설정 적용 (config 로드 후)
        if self.config_manager.get("debug_mode", False):
            logger.setLevel(logging.DEBUG)
        ctk.set_appearance_mode(self.config_manager.get("theme", "dark"))
        ctk.set_default_color_theme("blue")
        
        # 상태
        self.monitor = None
        # (메시지, 레벨, 시각) — append/popleft가 원자적이라 락 불필요.
        # maxlen으로 상한을 둬 UI가 멈춰도 무한정 쌓이지 않게 한다.
        self.log_queue = deque(maxlen=MAX_LOG_LINES * 2)
        self.tray_icon = None
        self.tray_thread = None
        self._log_timer_id = None  # update_logs 타이머 ID (종료 시 cancel 용)
        self._last_stats = None  # stats_label 중복 갱신 방지용 캐시
        self._file_handler = None  # 로그 파일 핸들러 (save_logs 설정에 따라 부착)
        self._log_file_path = None
        self._sync_file_logging()

        # UI 초기화
        self.setup_ui()
        self.setup_tray()

        # 로그 업데이트 타이머
        self._log_timer_id = self.after(100, self.update_logs)
    
    def setup_ui(self):
        """UI 설정"""
        self.title("파일 모니터링 및 자동 처리")
        geometry = self.config_manager.get("window_geometry", "800x600")
        self.geometry(geometry)
        self.minsize(600, 400)
        
        # 메인 컨테이너
        main_container = ctk.CTkFrame(self)
        main_container.pack(fill="both", expand=True, padx=10, pady=10)
        
        # 상단: 상태 표시 영역
        status_frame = ctk.CTkFrame(main_container)
        status_frame.pack(fill="x", pady=(0, 10))
        
        # 첫 번째 줄: 상태 및 폴더 경로
        status_info_frame = ctk.CTkFrame(status_frame)
        status_info_frame.pack(fill="x", padx=5, pady=(5, 0))
        
        # 상태 표시
        self.status_label = ctk.CTkLabel(
            status_info_frame,
            text="● 중지됨",
            text_color="gray",
            font=_font(16, "bold")
        )
        self.status_label.pack(side="left", padx=10, pady=5)

        # 처리 통계 인라인 표시
        self.stats_label = ctk.CTkLabel(
            status_info_frame, text="", font=_font(12)
        )
        self.stats_label.pack(side="left", padx=10, pady=5)

        # 폴더 경로 표시 (줄바꿈 가능하도록 설정)
        self.folder_label = ctk.CTkLabel(
            status_info_frame,
            text="폴더: 미설정",
            font=_font(12),
            anchor="w",
            justify="left"
        )
        self.folder_label.pack(side="left", padx=10, pady=5, fill="x", expand=True)
        
        # 두 번째 줄: 버튼 영역
        button_frame = ctk.CTkFrame(status_frame)
        button_frame.pack(fill="x", padx=5, pady=(5, 5))
        
        # 버튼 영역 (오른쪽 정렬, 순서: 설정 - PDF 변환 - 1회 실행 - 시작)
        button_width = 100
        
        # 시작/중지 버튼
        self.toggle_button = ctk.CTkButton(
            button_frame,
            text="시작",
            command=self.toggle_monitoring,
            width=button_width
        )
        self.toggle_button.pack(side="right", padx=5, pady=5)
        
        # 1회 실행 버튼
        self.once_button = ctk.CTkButton(
            button_frame,
            text="1회 실행",
            command=self.process_existing_files_once,
            width=button_width,
            fg_color="gray",
            hover_color="darkgray"
        )
        self.once_button.pack(side="right", padx=5, pady=5)
        
        # PDF 변환 버튼
        self.pdf_button = ctk.CTkButton(
            button_frame,
            text="PDF 변환",
            command=self.process_pdf_conversion_once,
            width=button_width,
            fg_color="purple",
            hover_color="darkviolet"
        )
        self.pdf_button.pack(side="right", padx=5, pady=5)
        
        # 설정 버튼
        settings_button = ctk.CTkButton(
            button_frame,
            text="⚙️ 설정",
            command=self.open_settings,
            width=button_width
        )
        settings_button.pack(side="right", padx=5, pady=5)

        # 드롭 영역
        self.drop_frame = ctk.CTkFrame(
            main_container,
            border_width=2,
            border_color="gray50",
            fg_color=("gray90", "gray20")
        )
        self.drop_frame.pack(fill="x", pady=(0, 10))

        # 드롭 영역 레이블과 버튼을 담을 컨테이너
        drop_content_frame = ctk.CTkFrame(self.drop_frame, fg_color="transparent")
        drop_content_frame.pack(fill="x", padx=10, pady=20)
        
        self.drop_label = ctk.CTkLabel(
            drop_content_frame,
            text="파일 선택 버튼을 사용하거나 파일을 드롭하세요",
            font=_font(12, "bold")
        )
        self.drop_label.pack(side="left", fill="x", expand=True)
        
        # 파일 선택 버튼 추가 (drag-drop 대체)
        self.select_files_button = ctk.CTkButton(
            drop_content_frame,
            text="📁 파일 선택",
            command=self.select_files_for_pdf,
            width=120,
            fg_color="#2fa572",
            hover_color="#28a868"
        )
        self.select_files_button.pack(side="right", padx=(10, 0))
        
        # 드롭 타겟 설정 시도 (사용 가능한 경우)
        self.setup_drop_target()
        
        # 하단: 로그 패널
        log_frame = ctk.CTkFrame(main_container)
        log_frame.pack(fill="both", expand=True)
        
        # 로그 헤더
        log_header = ctk.CTkFrame(log_frame)
        log_header.pack(fill="x")
        
        log_title = ctk.CTkLabel(
            log_header,
            text="📋 로그",
            font=_font(14, "bold")
        )
        log_title.pack(side="left", padx=10, pady=5)
        
        self.log_toggle_button = ctk.CTkButton(
            log_header,
            text="접기",
            command=self.toggle_log_panel,
            width=60,
            height=25
        )
        self.log_toggle_button.pack(side="right", padx=10, pady=5)

        # 자동 스크롤 체크박스
        self.auto_scroll_var = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            log_header, text="자동 스크롤", variable=self.auto_scroll_var,
            width=90, height=25
        ).pack(side="right", padx=5, pady=5)

        # 지우기 버튼
        ctk.CTkButton(
            log_header, text="지우기", command=self.clear_log,
            width=55, height=25, fg_color="gray40", hover_color="gray30"
        ).pack(side="right", padx=3, pady=5)

        # 저장 버튼
        ctk.CTkButton(
            log_header, text="저장", command=self.save_log_to_file,
            width=55, height=25
        ).pack(side="right", padx=3, pady=5)

        # 로그 텍스트 박스
        self.log_textbox = ctk.CTkTextbox(
            log_frame,
            font=_font(11),
            wrap="word"
        )
        self.log_textbox.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.log_panel_visible = True
        
        # 로그 컬러 태그 설정
        for level, color in LOG_COLORS.items():
            self.log_textbox.tag_config(level, foreground=color)
        
        # 초기 로그
        self.add_log("애플리케이션이 시작되었습니다.", "info")
    
    def setup_tray(self):
        """시스템 트레이 설정"""
        try:
            image = Image.new('RGB', (64, 64), color='#1a73e8')
            draw = ImageDraw.Draw(image)
            # 폴더 아이콘 모양 그리기
            draw.rectangle([20, 20, 44, 44], fill='white', outline='#1a73e8', width=2)
            draw.rectangle([20, 20, 32, 28], fill='#1a73e8')
            
            # 트레이 메뉴 (메인 스레드에서 실행되도록 래핑)
            menu = pystray.Menu(
                pystray.MenuItem("창 표시", lambda: self.after(0, self.show_window)),
                pystray.MenuItem("시작/중지", lambda: self.after(0, self.toggle_monitoring)),
                pystray.MenuItem("설정", lambda: self.after(0, self.open_settings)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("종료", lambda: self.after(0, self.quit_app))
            )
            
            self.tray_icon = pystray.Icon("FileMonitor", image, "파일 모니터링", menu)
            
            # 트레이 스레드 시작
            self.tray_thread = threading.Thread(target=self.tray_icon.run, daemon=True)
            self.tray_thread.start()
        except Exception as e:
            logger.error("시스템 트레이 설정 오류: %s", e)
            self.tray_icon = None
    
    def _get_tkdnd_platform_dir(self, tkdnd_root: str) -> Optional[str]:
        """현재 플랫폼에 맞는 tkdnd 하위 경로 반환"""
        try:
            import platform
            system = sys.platform.lower()
            machine = platform.machine().lower()
            is_64bit = sys.maxsize > 2**32
            
            if system.startswith("win"):
                if "arm" in machine:
                    name = "win-arm64"
                elif is_64bit:
                    name = "win-x64"
                else:
                    name = "win-x86"
            elif system.startswith("linux"):
                name = "linux-arm64" if "arm" in machine else "linux-x64"
            elif system.startswith("darwin"):
                name = "osx-arm64" if "arm" in machine else "osx-x64"
            else:
                return None
            
            candidate = os.path.join(tkdnd_root, name)
            return candidate if os.path.isdir(candidate) else None
        except Exception:
            return None
    
    def _ensure_tkdnd_loaded(self) -> bool:
        """tkdnd 패키지 로드 시도 (플랫폼 맞춤 버전)"""
        if not TKDND_AVAILABLE:
            logger.warning("tkinterdnd2 라이브러리를 사용할 수 없습니다.")
            return False

        try:
            logger.debug("tkinterdnd2 설치 경로: %s", TKDND_LIB_PATH)

            # tkdnd 폴더 찾기
            tkdnd_root = None
            for item in os.listdir(TKDND_LIB_PATH):
                if item.lower().startswith('tkdnd'):
                    full_path = os.path.join(TKDND_LIB_PATH, item)
                    if os.path.isdir(full_path):
                        tkdnd_root = full_path
                        logger.debug("tkdnd 폴더 발견: %s", item)
                        break

            if not tkdnd_root:
                logger.error("tkdnd 폴더를 찾을 수 없습니다.")
                return False

            # _get_tkdnd_platform_dir로 플랫폼별 경로 결정 (중복 로직 제거)
            platform_path = self._get_tkdnd_platform_dir(tkdnd_root)
            if not platform_path:
                logger.error("현재 플랫폼에 맞는 tkdnd 경로를 찾을 수 없습니다.")
                return False

            logger.debug("tkdnd 플랫폼 경로: %s", platform_path)

            # Tcl auto_path에 플랫폼별 경로만 추가 (루트 경로는 추가하지 않음!)
            try:
                self.tk.call("lappend", "auto_path", platform_path)
            except Exception as e:
                logger.error("Tcl auto_path 추가 실패 (%s): %s", platform_path, e)
                return False

            # 방법 1: 일반 로드
            try:
                version = self.tk.eval("package require tkdnd")
                logger.debug("tkdnd 버전 %s 로드 성공 (방법 1)", version)
                return True
            except Exception as e:
                logger.debug("tkdnd 로드 방법 1 실패: %s", e)

            # 방법 2: pkgIndex.tcl을 올바른 컨텍스트에서 로드
            try:
                pkg_index_path = os.path.join(platform_path, "pkgIndex.tcl")
                if os.path.exists(pkg_index_path):
                    tcl_platform_path = platform_path.replace('\\', '/')
                    self.tk.eval(f'set dir "{tcl_platform_path}"')
                    tcl_pkg_index = pkg_index_path.replace('\\', '/')
                    self.tk.eval(f'source "{tcl_pkg_index}"')
                    version = self.tk.eval("package require tkdnd")
                    logger.debug("tkdnd 버전 %s 로드 성공 (방법 2: pkgIndex.tcl)", version)
                    return True
            except Exception as e:
                logger.debug("tkdnd 로드 방법 2 실패: %s", e)

            # 방법 3: DLL 직접 로드
            try:
                dll_path = os.path.join(platform_path, "libtkdnd2.9.4.dll")
                if os.path.exists(dll_path):
                    tcl_dll_path = dll_path.replace('\\', '/')
                    self.tk.eval(f'load "{tcl_dll_path}" tkdnd')
                    logger.debug("tkdnd 로드 성공 (방법 3: DLL 직접 로드)")
                    return True
            except Exception as e:
                logger.debug("tkdnd 로드 방법 3 실패: %s", e)

            logger.error("tkdnd 모든 로드 방법 실패")
            return False

        except Exception as e:
            logger.error("_ensure_tkdnd_loaded 전체 오류: %s", e)
            return False

    def setup_drop_target(self):
        """드롭 영역 등록"""
        logger.debug("setup_drop_target 시작")

        if not TKDND_AVAILABLE:
            logger.warning("tkinterdnd2를 import할 수 없습니다.")
            self.drop_label.configure(text=DROP_DISABLED_TEXT)
            return

        try:
            if not self._ensure_tkdnd_loaded():
                self.drop_label.configure(text=DROP_DISABLED_TEXT)
                self.add_log("드롭 기능이 비활성화되었습니다. tkdnd 패키지를 로드할 수 없습니다.", "warning")
                return

            # 루트 윈도우 전체를 드롭 타겟으로 등록
            self.drop_target_register(DND_FILES)
            self.dnd_bind("<<Drop>>", self.handle_drop)
            self.dnd_bind("<<DragEnter>>", self._on_drag_enter)
            self.dnd_bind("<<DragLeave>>", self._on_drag_leave)

            self.drop_label.configure(text="HWP/HWPX 파일을 여기로 드롭 (창 전체)")
            self.add_log("드롭 기능이 활성화되었습니다.", "success")
            logger.debug("드롭 기능 활성화 완료")

        except Exception as e:
            # 실패 시 명확한 오류 메시지
            self.drop_label.configure(text=DROP_DISABLED_TEXT)
            self.add_log(f"드롭 기능 초기화 실패: {str(e)}", "error")
            logger.error("드롭 초기화 실패: %s", e)
    
    def handle_drop(self, event):
        """드롭된 파일을 PDF 변환 큐에 추가"""
        filepaths = parse_dnd_files(getattr(event, "data", ""))
        self._on_drag_leave(event)
        if not filepaths:
            self.add_log("드롭된 파일이 없습니다.", "warning")
            return

        self._process_files_for_pdf(filepaths, source="드롭")
    
    def select_files_for_pdf(self):
        """파일 선택 다이얼로그를 열어 PDF 변환할 파일 선택"""
        filepaths = filedialog.askopenfilenames(
            title="PDF로 변환할 파일 선택",
            filetypes=[
                ("한글 파일", "*.hwp *.hwpx"),
                ("모든 파일", "*.*")
            ]
        )
        
        if not filepaths:
            return
        
        self._process_files_for_pdf(list(filepaths), source="선택")
    
    def _ensure_monitor(self) -> FileMonitor:
        """FileMonitor 인스턴스 확보 (없으면 생성)"""
        if not self.monitor:
            self.monitor = FileMonitor(self.config_manager, self.add_log)
        return self.monitor

    def _ready_monitor(self) -> Optional[str]:
        """모니터링 폴더를 검증하고 FileMonitor를 확보.

        Returns:
            폴더 경로. 폴더가 미설정/부재면 설정창을 열고 None.
        """
        folder_path = self.config_manager.get("monitor_folder", "")
        if not folder_path or not os.path.exists(folder_path):
            self.add_log("모니터링 폴더를 먼저 설정해주세요.", "error")
            self.open_settings()
            return None
        self._ensure_monitor()
        return folder_path

    def _process_files_for_pdf(self, filepaths: list, source: str):
        """파일 목록을 PDF 변환 큐에 추가 (드롭/선택/폴더 공통)"""
        monitor = self._ensure_monitor()
        output_dir = resolve_pdf_output_dir(self.config_manager)
        queued = 0

        for path in filepaths:
            # 공짜인 확장자 판정을 먼저 (폴더 일괄 경로는 이미 걸러진 목록이라 stat이 낭비)
            if os.path.splitext(path)[1].lower() not in HWP_EXTENSIONS:
                self.add_log(f"지원하지 않는 파일 형식: {os.path.basename(path)}", "warning")
            elif not os.path.isfile(path):
                self.add_log(f"파일을 찾을 수 없습니다: {path}", "warning")
            else:
                monitor.pdf_queue.add_task(path, output_dir, os.path.basename(path))
                queued += 1

        if queued:
            self.add_log(
                f"{source} PDF 변환 작업 {queued}개가 큐에 추가되었습니다. ({output_dir or '원본 폴더'})",
                "success")
        else:
            self.add_log("변환 가능한 HWP/HWPX 파일이 없습니다.", "warning")
    
    def _on_drag_enter(self, event):
        """드래그 진입 시 드롭 영역 색상 변경"""
        self.drop_frame.configure(
            fg_color=("lightblue", "#1a3a5c"),
            border_color="royalblue"
        )

    def _on_drag_leave(self, event=None):
        """드래그 이탈 시 드롭 영역 색상 복원"""
        self.drop_frame.configure(
            fg_color=("gray90", "gray20"),
            border_color="gray50"
        )

    def clear_log(self):
        """로그 내용 지우기"""
        self.log_textbox.configure(state="normal")
        self.log_textbox.delete("1.0", "end")
        self.log_textbox.configure(state="disabled")

    def save_log_to_file(self):
        """로그를 파일로 저장"""
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[("텍스트 파일", "*.txt"), ("모든 파일", "*.*")],
            title="로그 저장"
        )
        if path:
            try:
                content = self.log_textbox.get("1.0", "end")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
                self.add_log(f"로그 저장됨: {path}", "success")
            except OSError as e:
                self.add_log(f"로그 저장 실패: {str(e)}", "error")

    def show_window(self):
        """창 표시"""
        self.deiconify()
        self.lift()
        self.focus_force()
    
    def toggle_log_panel(self):
        """로그 패널 접기/펼치기"""
        if self.log_panel_visible:
            self.log_textbox.pack_forget()
            self.log_toggle_button.configure(text="펼치기")
            self.log_panel_visible = False
        else:
            self.log_textbox.pack(fill="both", expand=True, padx=10, pady=(0, 10))
            self.log_toggle_button.configure(text="접기")
            self.log_panel_visible = True
    
    def _sync_file_logging(self):
        """save_logs 설정에 맞춰 파일 핸들러를 붙이거나 뗀다.

        핸들 유지·스레드 안전한 쓰기는 logging이 해준다 (로그 1줄마다 open/close 하지 않음).
        """
        wanted = None
        if self.config_manager.get("save_logs", False):
            wanted = os.path.join(BASE_DIR, self.config_manager.get("log_file_path", "monitor_log.txt"))
        if wanted == self._log_file_path:
            return

        if self._file_handler:
            file_logger.removeHandler(self._file_handler)
            self._file_handler.close()
            self._file_handler = None
        if wanted:
            try:
                self._file_handler = logging.FileHandler(wanted, encoding='utf-8')
                self._file_handler.setFormatter(
                    logging.Formatter('[%(asctime)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
                file_logger.addHandler(self._file_handler)
            except OSError as e:
                logger.error("로그 파일 열기 실패: %s", e)
                wanted = None
        self._log_file_path = wanted

    def add_log(self, message: str, level: str = "info"):
        """로그 추가 (UI 큐 + 설정된 경우 파일)"""
        self.log_queue.append((message, level, datetime.now()))
        handler = self._file_handler  # 지역 참조 — 설정창이 중간에 떼어내도 안전
        if handler:
            file_logger.info("[%s] %s", level.upper(), message)

    def update_logs(self):
        """로그 업데이트 (주기적 호출)"""
        try:
            logs = [self.log_queue.popleft() for _ in range(len(self.log_queue))]
            for message, level, timestamp in logs:
                timestamp_str = timestamp.strftime("%H:%M:%S")
                full_message = f"[{timestamp_str}] {message}\n"
                self.log_textbox.insert("end", full_message, level)

            if logs and self.auto_scroll_var.get():
                self.log_textbox.see("end")

            # 최대 라인 수 초과 시 상단 잘라내기
            if logs:
                line_count = int(self.log_textbox.index('end-1c').split('.')[0])
                if line_count > MAX_LOG_LINES:
                    trim_to = line_count - MAX_LOG_LINES
                    self.log_textbox.delete('1.0', f'{trim_to + 1}.0')

            # 통계 인라인 업데이트 (값이 바뀐 경우에만 위젯 갱신)
            if self.monitor:
                stats = (self.monitor.stats['success'], self.monitor.stats['failed'])
                if stats != self._last_stats:
                    self._last_stats = stats
                    self.stats_label.configure(text=f"✅ {stats[0]}  ❌ {stats[1]}")

        except Exception:
            # 앱 종료 중 위젯 파괴 등으로 발생하는 예외 무시
            pass
        finally:
            # 예약은 예외와 무관하게 — try 안에 두면 일시적 Tcl 오류 한 번에
            # 로그 펌프가 영구 정지한다. 종료 시엔 quit_app이 after_cancel로 끊는다.
            if self.winfo_exists():
                self._log_timer_id = self.after(100, self.update_logs)
    
    def toggle_monitoring(self):
        """모니터링 시작/중지"""
        if self.monitor and self.monitor.is_monitoring:
            self.monitor.stop_monitoring()
            self.status_label.configure(text="● 중지됨", text_color="gray")
            self.toggle_button.configure(text="시작")
            self.stats_label.configure(text="")
            self._last_stats = None
            self.title("파일 모니터링 및 자동 처리")
            self.add_log("모니터링이 중지되었습니다.", "info")
        else:
            folder_path = self._ready_monitor()
            if not folder_path:
                return

            if self.monitor.start_monitoring(folder_path):
                self.status_label.configure(text="● 모니터링 중", text_color="green")
                self.toggle_button.configure(text="중지")
                self.folder_label.configure(text=f"폴더: {folder_path}")
                self.title("파일 모니터링 - 모니터링 중")
                self.add_log(f"모니터링 시작: {folder_path}", "success")
            else:
                self.add_log("모니터링 시작에 실패했습니다.", "error")
    
    def process_existing_files_once(self):
        """기존 파일들을 1회 처리 (모니터링 없이)"""
        folder_path = self._ready_monitor()
        if not folder_path:
            return

        # UI 블로킹 방지
        threading.Thread(target=self.monitor.process_existing_files,
                         args=(folder_path,), daemon=True).start()
        self.add_log(f"기존 파일 처리 시작: {folder_path}", "info")
    
    def process_pdf_conversion_once(self):
        """모니터링 폴더의 모든 HWP/HWPX 파일을 PDF로 변환 (수동 실행)"""
        folder_path = self._ready_monitor()
        if not folder_path:
            return

        # UI 블로킹 방지
        def run_pdf_conversion():
            try:
                # 모니터링 확장자 중 HWP/HWPX에 해당하는 것만 대상
                enabled = {ext.lower() for ext in self.config_manager.get("extensions", [])}
                hwp_files = scan_files_by_extensions(
                    folder_path, [ext for ext in HWP_EXTENSIONS if ext in enabled])
                self._process_files_for_pdf(hwp_files, source="폴더")
            except Exception as e:
                self.add_log(f"PDF 변환 오류: {str(e)}", "error")

        threading.Thread(target=run_pdf_conversion, daemon=True).start()
    
    def _watch_target(self) -> tuple:
        """감시 대상을 결정하는 설정값 (변경 시에만 모니터링 재시작하기 위함)"""
        return (self.config_manager.get("monitor_folder", ""),
                tuple(self.config_manager.get("extensions", [])))

    def open_settings(self):
        """설정 창 열기"""
        before = self._watch_target()

        settings_window = SettingsWindow(self, self.config_manager)
        settings_window.grab_set()
        self.wait_window(settings_window)

        self._sync_file_logging()

        folder_path = self.config_manager.get("monitor_folder", "")
        if folder_path:
            self.folder_label.configure(text=f"폴더: {folder_path}")

        # 감시 대상이 실제로 바뀐 경우에만 재시작. 무조건 재시작하면 Observer가
        # 재생성되며 재감지 방지 상태(processed_files)가 통째로 사라진다.
        if before != self._watch_target() and self.monitor and self.monitor.is_monitoring:
            self.toggle_monitoring()
            self.after(500, self.toggle_monitoring)
    
    def on_closing(self):
        """창 닫기 이벤트"""
        if self.monitor:
            self.monitor.stop_monitoring()

        self.config_manager.batch_update({"window_geometry": self.geometry()})

        # 창 숨기기 (트레이에만 표시)
        self.withdraw()
    
    def quit_app(self):
        """애플리케이션 종료"""
        # 로그 업데이트 타이머 취소
        if self._log_timer_id:
            self.after_cancel(self._log_timer_id)
            self._log_timer_id = None

        if self.monitor:
            self.monitor.stop_monitoring()

        if self.tray_icon:
            self.tray_icon.stop()

        self.quit()
        self.destroy()


class SettingsWindow(ctk.CTkToplevel):
    """설정 창"""
    
    def __init__(self, parent, config_manager: ConfigManager):
        super().__init__(parent)

        self.config_manager = config_manager
        self.title("설정")
        self.geometry("580x680")
        self.transient(parent)

        # ── 탭 뷰 ──
        tabview = ctk.CTkTabview(self)
        tabview.pack(fill="both", expand=True, padx=20, pady=(20, 0))

        tab_basic = tabview.add("기본")
        tab_convert = tabview.add("변환")
        tab_other = tabview.add("기타")

        # ══════════════════════════════
        # 탭 1: 기본
        # ══════════════════════════════
        basic_scroll = ctk.CTkScrollableFrame(tab_basic)
        basic_scroll.pack(fill="both", expand=True)

        # 모니터링 폴더
        ctk.CTkLabel(
            basic_scroll,
            text="모니터링 폴더",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        folder_input_frame = ctk.CTkFrame(basic_scroll)
        folder_input_frame.pack(fill="x", padx=10, pady=(0, 10))

        self.folder_entry = ctk.CTkEntry(folder_input_frame)
        self.folder_entry.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.folder_entry.insert(0, config_manager.get("monitor_folder", ""))

        ctk.CTkButton(
            folder_input_frame, text="찾기", width=80,
            command=lambda: self._browse_into(self.folder_entry, "모니터링 폴더 선택")
        ).pack(side="right")

        # 처리할 확장자 (그룹별)
        ctk.CTkLabel(
            basic_scroll,
            text="처리할 확장자",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        self.extension_vars = {}
        current_extensions = config_manager.get("extensions", [])

        ext_groups = [
            ("── 한글 ──", list(HWP_EXTENSIONS)),
            ("── MS Office ──", [".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"]),
            ("── 기타 ──", [".pdf"]),
        ]
        for group_label, exts in ext_groups:
            ctk.CTkLabel(
                basic_scroll,
                text=group_label,
                font=_font(11),
                text_color="gray"
            ).pack(anchor="w", padx=15, pady=(8, 2))
            for ext in exts:
                var = ctk.BooleanVar(value=ext in current_extensions)
                self.extension_vars[ext] = var
                ctk.CTkCheckBox(basic_scroll, text=ext, variable=var).pack(
                    anchor="w", padx=25, pady=2
                )

        # ══════════════════════════════
        # 탭 2: 변환
        # ══════════════════════════════
        convert_scroll = ctk.CTkScrollableFrame(tab_convert)
        convert_scroll.pack(fill="both", expand=True)

        # 자동 PDF 변환 스위치
        ctk.CTkLabel(
            convert_scroll,
            text="자동 PDF 변환",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        self.auto_convert_var = ctk.BooleanVar(
            value=config_manager.get("auto_convert_pdf", True)
        )
        ctk.CTkSwitch(
            convert_scroll,
            text="모니터링 중 자동으로 PDF 변환",
            variable=self.auto_convert_var,
            onvalue=True,
            offvalue=False
        ).pack(anchor="w", padx=20, pady=(0, 10))

        # PDF 출력 폴더
        ctk.CTkLabel(
            convert_scroll,
            text="PDF 출력 폴더",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        ctk.CTkLabel(
            convert_scroll,
            text="비워두면 원본 파일과 같은 폴더에 저장",
            font=_font(11),
            text_color="gray"
        ).pack(anchor="w", padx=15, pady=(0, 5))

        pdf_out_input = ctk.CTkFrame(convert_scroll)
        pdf_out_input.pack(fill="x", padx=10, pady=(0, 10))

        self.pdf_output_entry = ctk.CTkEntry(pdf_out_input)
        self.pdf_output_entry.pack(side="left", fill="x", expand=True, padx=(0, 10))
        pdf_output_folder = config_manager.get("pdf_output_folder", "")
        if pdf_output_folder:
            self.pdf_output_entry.insert(0, pdf_output_folder)

        ctk.CTkButton(
            pdf_out_input, text="찾기", width=80,
            command=lambda: self._browse_into(self.pdf_output_entry, "PDF 출력 폴더 선택")
        ).pack(side="right")

        # Hancom PDF 프린터 이름
        ctk.CTkLabel(
            convert_scroll,
            text="Hancom PDF 프린터 이름",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        self.printer_entry = ctk.CTkEntry(convert_scroll)
        self.printer_entry.pack(fill="x", padx=10, pady=(0, 10))
        self.printer_entry.insert(0, config_manager.get("hancom_pdf_printer", DEFAULT_HANCOM_PDF_PRINTER))

        # HWPX 변환기 경로
        ctk.CTkLabel(
            convert_scroll,
            text="HWPX 변환기 경로",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        hwpx_input_frame = ctk.CTkFrame(convert_scroll)
        hwpx_input_frame.pack(fill="x", padx=10, pady=(0, 10))

        self.hwpx_entry = ctk.CTkEntry(hwpx_input_frame)
        self.hwpx_entry.pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.hwpx_entry.insert(0, config_manager.get("hwpx_converter_path", ""))

        ctk.CTkButton(
            hwpx_input_frame, text="찾기", width=80,
            command=lambda: self._browse_into(
                self.hwpx_entry, "HWPX 변환기 선택", filedialog.askopenfilename,
                filetypes=[("실행 파일", "*.exe"), ("모든 파일", "*.*")])
        ).pack(side="right")

        # ══════════════════════════════
        # 탭 3: 기타
        # ══════════════════════════════
        other_scroll = ctk.CTkScrollableFrame(tab_other)
        other_scroll.pack(fill="both", expand=True)

        # 로그 파일 저장 스위치
        ctk.CTkLabel(
            other_scroll,
            text="로그 파일",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        self.save_logs_var = ctk.BooleanVar(value=config_manager.get("save_logs", False))
        ctk.CTkSwitch(
            other_scroll,
            text="로그 파일 저장",
            variable=self.save_logs_var,
            onvalue=True,
            offvalue=False,
            command=self._toggle_log_path_state
        ).pack(anchor="w", padx=20, pady=(0, 5))

        log_path_frame = ctk.CTkFrame(other_scroll)
        log_path_frame.pack(fill="x", padx=10, pady=(0, 10))

        ctk.CTkLabel(log_path_frame, text="로그 파일 경로:").pack(
            side="left", padx=(0, 10)
        )
        self.log_path_entry = ctk.CTkEntry(log_path_frame)
        self.log_path_entry.pack(side="left", fill="x", expand=True)
        self.log_path_entry.insert(0, config_manager.get("log_file_path", "monitor_log.txt"))

        # 테마
        ctk.CTkLabel(
            other_scroll,
            text="테마",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        self.theme_var = ctk.StringVar(value=config_manager.get("theme", "dark"))
        ctk.CTkRadioButton(
            other_scroll, text="다크", variable=self.theme_var, value="dark"
        ).pack(anchor="w", padx=20, pady=2)
        ctk.CTkRadioButton(
            other_scroll, text="라이트", variable=self.theme_var, value="light"
        ).pack(anchor="w", padx=20, pady=2)

        # 디버그 모드
        ctk.CTkLabel(
            other_scroll,
            text="개발자",
            font=_font(14, "bold")
        ).pack(anchor="w", padx=10, pady=(10, 5))

        self.debug_mode_var = ctk.BooleanVar(
            value=config_manager.get("debug_mode", False)
        )
        ctk.CTkCheckBox(
            other_scroll, text="디버그 모드", variable=self.debug_mode_var
        ).pack(anchor="w", padx=20, pady=(0, 10))

        self._toggle_log_path_state()

        # ── 저장/취소 버튼 (탭 밖 하단 고정) ──
        button_frame = ctk.CTkFrame(self)
        button_frame.pack(fill="x", padx=20, pady=(5, 20))

        ctk.CTkButton(
            button_frame, text="저장", command=self.save_settings, width=100
        ).pack(side="right", padx=10)

        ctk.CTkButton(
            button_frame, text="취소", command=self.destroy, width=100
        ).pack(side="right")
    
    def _toggle_log_path_state(self):
        """로그 저장 스위치 상태에 따라 경로 입력 활성/비활성"""
        state = "normal" if self.save_logs_var.get() else "disabled"
        self.log_path_entry.configure(state=state)

    def _browse_into(self, entry, title: str, chooser=filedialog.askdirectory, **kwargs):
        """다이얼로그로 고른 경로를 입력란에 채움 (취소 시 그대로 둠)"""
        path = chooser(title=title, **kwargs)
        if path:
            entry.delete(0, "end")
            entry.insert(0, path)

    def save_settings(self):
        """설정 저장"""
        # 폴더 경로 유효성 검사
        folder_path = self.folder_entry.get().strip()
        if folder_path and not os.path.exists(folder_path):
            messagebox.showerror("오류", "폴더를 찾을 수 없습니다.")
            return

        # PDF 출력 폴더 유효성 검사
        pdf_output_folder = self.pdf_output_entry.get().strip()
        if pdf_output_folder and not os.path.exists(pdf_output_folder):
            messagebox.showerror("오류", "PDF 출력 폴더를 찾을 수 없습니다.")
            return

        # 모든 설정을 한 번에 저장 (파일 I/O 1회)
        theme = self.theme_var.get()
        self.config_manager.batch_update({
            "monitor_folder": folder_path,
            "extensions": [ext for ext, var in self.extension_vars.items() if var.get()],
            "pdf_output_folder": pdf_output_folder,
            "hancom_pdf_printer": self.printer_entry.get().strip() or DEFAULT_HANCOM_PDF_PRINTER,
            "hwpx_converter_path": self.hwpx_entry.get().strip(),
            "save_logs": self.save_logs_var.get(),
            "log_file_path": self.log_path_entry.get().strip(),
            "theme": theme,
            "auto_convert_pdf": self.auto_convert_var.get(),
            "debug_mode": self.debug_mode_var.get(),
        })

        ctk.set_appearance_mode(theme)
        messagebox.showinfo("저장 완료", "설정이 저장되었습니다.")
        self.destroy()


def main():
    """메인 함수"""
    app = MonitorApp()
    app.protocol("WM_DELETE_WINDOW", app.on_closing)
    app.mainloop()


if __name__ == "__main__":
    main()

