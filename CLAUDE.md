# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 무엇

Windows 전용 GUI 앱. 폴더 감시 → 새 파일에 날짜 헤더(YYMMDD) 추가, HWP→HWPX 변환, HWP/HWPX→PDF 변환. 한컴오피스 COM 의존.

전체 로직은 단일 파일 `file_monitor.py` (~1930줄)에 있음. 새 코드도 별도 파일 분리하지 말고 이 파일에 추가.

## 명령

```powershell
# 실행
python file_monitor.py

# 의존성 설치
pip install -r requirements.txt

# exe 빌드 (Nuitka, dist\FileMonitor.exe 생성)
.\build_exe.ps1
# 대안: PyInstaller (spec 유지 중)
python -m PyInstaller --noconfirm file_monitor.spec
```

빌드는 Windows에서만 가능. Nuitka 첫 빌드는 컴파일러 다운로드 + 컴파일로 수 분~십수 분 소요.
`sys._MEIPASS`는 PyInstaller 전용이므로 새 코드에서 쓰지 말 것 (Nuitka에 없음).

```bash
# 검증 (Windows/한컴 없이 Linux·macOS에서도 실행 가능)
python test_pdf_queue.py
```

`test_pdf_queue.py`가 유일한 테스트. 가짜 한컴 인스턴스로 큐 수명주기(인스턴스 재사용, 실패 시 교체,
유휴 판정, 생성 실패 복구)와 파일명 규칙을 검증한다. pytest 불필요.
UI·COM·HWPX 변환은 여전히 앱 직접 실행으로만 검증 가능.

## 실행 환경 제약 (중요)

- **Windows 전용.** `pywin32`(COM), 한컴오피스 설치, Hancom PDF 프린터에 의존. 다른 OS에선 PDF/HWPX 변환 동작 안 함.
- **Python 3.11–3.12 권장.** Pillow 13이 3.11 이상을 요구하고, `tkinterdnd2` 호환성 때문에 3.12 초과 주의.
- PDF 변환은 한컴오피스가 설치돼 있어야 동작. HWPX 변환은 `HwpxConverter.exe`(기본 `C:\Program Files (x86)\Hnc\HwpxConverter\HwpxConverter.exe`) 필요.

## 아키텍처 (단일 파일 내 클래스)

데이터 흐름: `FileMonitor`(watchdog Observer 래핑) → `FileMonitorHandler`(파일 이벤트) → `DateHeaderProcessor`(이름 변경) + `PDFConverterQueue`(PDF 변환 순차 큐).

- `ConfigManager` — `config.json` 읽기/쓰기. `DEFAULT_CONFIG` 보유. 저장은 `batch_update()` 하나뿐 (단일 키도 이걸로).
- `DateHeaderProcessor` — 파일명 날짜 접두사 로직. 패턴은 모듈 상수 `DATE_PREFIX_RULES` 테이블에 있음 — 새 형식은 여기 한 줄 추가. `rename_file_with_date`는 **바꿀 것이 없으면 `(None, None)`** 반환 (에러 아님).
- `HWPXConverter` — 외부 `HwpxConverter.exe`로 HWP→HWPX.
- `PDFConverter` — COM(pyhwpx)으로 HWP/HWPX→PDF. `convert_hwp_to_pdf(hwp, filepath, ...)` — **인스턴스를 주입받는다**. 생성/종료 금지, 변환 후 `_close_document()`로 문서만 닫음.
- `PDFConverterQueue` — 스레드 안전 순차 변환 큐. 한컴 인스턴스(`self.hwp`)를 소유하고 `HWP_IDLE_TIMEOUT`(10초) 유휴가 될 때까지 재사용. 변환 실패 시 인스턴스를 버리고 다음 건에서 재생성. 변환 시점에 config에서 프린터명 읽음.
- `FileMonitorHandler` — watchdog 핸들러. `_files_lock`으로 `processing_files`(set)/`processed_files`(경로→만료시각 dict) 보호.
- `MonitorApp(DnDCTk)` — 메인 CTk 창. 모든 UI.
- `SettingsWindow` — `CTkTabview` 3탭(기본/변환/기타) 설정 대화상자.

### 스레드/COM 주의

- COM은 변환 스레드에서 `pythoncom.CoInitialize()` 후 사용. `_initialize_com`은 "이미 초기화됨" 코드(`-2147221008`, `-2147417850`)와 실제 실패를 구분 — 이 구분 깨지 말 것. `_cleanup_com`은 스레드당 정확히 1회 (`com_initialized`를 내려 이중 `CoUninitialize` 방지).
- `PDFConverterQueue._process_queue` 종료: 인스턴스 **분리**는 `self.lock` 안, 실제 `Quit()`은 락 밖 (`_quit_hwp`). `add_task`는 Tk 메인 스레드에서 불리므로 락 안에서 sleep하면 UI가 멈춘다. `finally`의 정리는 지역 플래그 `handed_off`로 가드 — 정상 종료 후 다음 스레드가 만든 인스턴스를 죽이면 안 된다.
- `FileMonitorHandler` 파일 집합 접근은 항상 `_files_lock` 보호.
- **watchdog 디스패치 스레드에서 블로킹 금지.** `dispatch_events`가 옵저버 락을 잡은 채 핸들러를 호출하므로, 여기서 대기하면 `stop_monitoring()`이 그만큼 얼어붙는다. 파일 안정화 대기는 워커 스레드에서 하고, 동시 실행은 `_slots` 세마포어로 제한한다.
- 워커는 **데몬 스레드**여야 한다 (`ThreadPoolExecutor` 금지) — 종료 시 60초짜리 HWPX 변환을 기다리면 앱이 안 닫힌다.

### 드래그앤드롭 폴백

- `tkinterdnd2`(tkdnd) 있으면 `DnDCTk(ctk.CTk, TkinterDnD.DnDWrapper)`, 없으면 `DnDCTk = ctk.CTk` 폴백. `TKDND_AVAILABLE` 플래그로 분기.
- tkinterdnd2 패키지 경로는 모듈 상수 `TKDND_LIB_PATH` 한 곳에서만 계산 (`__file__` 기준 — 개발/PyInstaller/Nuitka 공통). 플랫폼별 tkdnd 하위 경로는 `_get_tkdnd_platform_dir()` 한 곳에서만 판정 — 중복 작성 금지.

## 로깅

- 개발자 로그: 모듈 레벨 `logger = logging.getLogger('FileMonitor')`. 기본 WARNING, `debug_mode` config로 DEBUG 전환.
- 사용자 로그: `MonitorApp.add_log(msg, level)` → UI deque + (`save_logs` 시) `file_logger` 핸들러. 레벨 문자열은 `LOG_COLORS` 키(`info`/`success`/`warning`/`error`)만 유효.
- `print()` 쓰지 말 것. 로그 textbox는 `MAX_LOG_LINES=1000`으로 트림.

## config.json 키

`monitor_folder`, `extensions`, `pdf_output_folder`, `hwpx_converter_path`, `hancom_pdf_printer`(기본 "Hancom PDF"), `auto_convert_pdf`, `save_logs`, `log_file_path`, `window_geometry`, `theme`, `debug_mode`. `config.json`은 gitignore됨.

## PDF 보안 경고 제거

한컴 오토메이션 Open 시 보안 경고 제거하려면 한컴 보안 모듈 DLL을 받아 레지스트리 `HKCU\Software\HNC\HwpAutomation\Modules\SecurityModule`에 등록 후, 인스턴스 생성 직후 `hwp.RegisterModule("FilePathCheckDLL", "SecurityModule")` 호출. 상세는 README 참고.
