# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 무엇

Windows 전용 GUI 앱. 폴더 감시 → 새 파일에 날짜 헤더(YYMMDD) 추가, HWP→HWPX 변환, HWP/HWPX→PDF 변환. 한컴오피스 COM 의존.

전체 로직은 단일 파일 `file_monitor.py` (~2100줄)에 있음. 새 코드도 별도 파일 분리하지 말고 이 파일에 추가.

## 명령

```powershell
# 실행
python file_monitor.py

# 의존성 설치
pip install -r requirements.txt

# exe 빌드 (dist\FileMonitor.exe 생성)
.\build_exe.ps1
# 또는
python -m PyInstaller --noconfirm file_monitor.spec
```

테스트 스위트 없음. 검증은 앱 직접 실행으로 수행.

## 실행 환경 제약 (중요)

- **Windows 전용.** `pywin32`(COM), 한컴오피스 설치, Hancom PDF 프린터에 의존. 다른 OS에선 PDF/HWPX 변환 동작 안 함.
- **Python 3.10–3.12 권장.** `tkinterdnd2` 호환성 때문에 3.12 초과 주의.
- PDF 변환은 한컴오피스가 설치돼 있어야 동작. HWPX 변환은 `HwpxConverter.exe`(기본 `C:\Program Files (x86)\Hnc\HwpxConverter\HwpxConverter.exe`) 필요.

## 아키텍처 (단일 파일 내 클래스)

데이터 흐름: `FileMonitor`(watchdog Observer 래핑) → `FileMonitorHandler`(파일 이벤트) → `DateHeaderProcessor`(이름 변경) + `PDFConverterQueue`(PDF 변환 순차 큐).

- `ConfigManager` — `config.json` 읽기/쓰기. `DEFAULT_CONFIG` 보유. 다중 키 저장은 `batch_update()`(1회 파일 I/O) 사용 — 개별 set 반복 금지.
- `DateHeaderProcessor` — 파일명 날짜 접두사 로직. 기존 YYYYMMDD/YYYY.MM.DD 등도 6자리로 통일.
- `HWPXConverter` — 외부 `HwpxConverter.exe`로 HWP→HWPX.
- `PDFConverter` — COM(pyhwpx)으로 HWP/HWPX→PDF. `convert_hwp_to_pdf(printer_name=...)`.
- `PDFConverterQueue` — 스레드 안전 순차 변환 큐. 변환 시점에 config에서 프린터명 읽음.
- `FileMonitorHandler` — watchdog 핸들러. `_files_lock`으로 `processing_files`/`processed_files` 원자적 check-then-add.
- `MonitorApp(DnDCTk)` — 메인 CTk 창. 모든 UI.
- `SettingsWindow` — `CTkTabview` 3탭(기본/변환/기타) 설정 대화상자.

### 스레드/COM 주의

- COM은 변환 스레드에서 `pythoncom.CoInitialize()` 후 사용. `_initialize_com`은 "이미 초기화됨" 코드(`-2147221008`, `-2147417850`)와 실제 실패를 구분 — 이 구분 깨지 말 것.
- `PDFConverterQueue._process_queue`의 `is_processing=False`는 `self.lock` 안에서 `queue.empty()` 확인 후 설정 (race 방지).
- `FileMonitorHandler` 파일 집합 접근은 항상 `_files_lock` 보호.

### 드래그앤드롭 폴백

- `tkinterdnd2`(tkdnd) 있으면 `DnDCTk(ctk.CTk, TkinterDnD.DnDWrapper)`, 없으면 `DnDCTk = ctk.CTk` 폴백. `TKDND_AVAILABLE` 플래그로 분기.
- PyInstaller 빌드 시 tkdnd 경로는 `sys._MEIPASS` 기준으로 처리됨. 플랫폼별 tkdnd 경로는 `_get_tkdnd_platform_dir()` 한 곳에서만 판정 — 중복 작성 금지.

## 로깅

모듈 레벨 `logger = logging.getLogger('FileMonitor')` 사용. `print()` 쓰지 말 것. 기본 레벨 WARNING, 디버그 모드 config로 전환. 로그 textbox는 `MAX_LOG_LINES=1000`으로 트림.

## config.json 키

`monitor_folder`, `extensions`, `pdf_output_folder`, `hwpx_converter_path`, `hancom_pdf_printer`(기본 "Hancom PDF"), `auto_convert_pdf`, `save_logs`, `log_file_path`, `window_geometry`, `theme`, `debug_mode`. `config.json`은 gitignore됨.

## PDF 보안 경고 제거

한컴 오토메이션 Open 시 보안 경고 제거하려면 한컴 보안 모듈 DLL을 받아 레지스트리 `HKCU\Software\HNC\HwpAutomation\Modules\SecurityModule`에 등록 후, 인스턴스 생성 직후 `hwp.RegisterModule("FilePathCheckDLL", "SecurityModule")` 호출. 상세는 README 참고.
