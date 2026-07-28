"""PDF 변환 큐 + 파일명 처리 검증 (한컴/Windows 불필요, 가짜 인스턴스 사용)

실행: python test_pdf_queue.py
"""
import os
import sys
import tempfile
import threading
import time

os.environ.setdefault("PYSTRAY_BACKEND", "dummy")  # 헤드리스 환경에서 pystray import 허용
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import file_monitor as fm


class FakeHwp:
    """pyhwpx.Hwp 대역. 변환에 쓰이는 COM 호출만 흉내낸다."""

    def __init__(self, fail_on=(), convert_seconds=0.0, on_converted=None):
        self.fail_on = set(fail_on)
        self.convert_seconds = convert_seconds
        self.on_converted = on_converted
        self.opened = []
        self.clear_count = 0
        self.quit_count = 0
        self._pset = {}

    def Open(self, filepath):
        if os.path.basename(filepath) in self.fail_on:
            raise RuntimeError("열기 실패 (의도된 테스트 오류)")
        self.opened.append(filepath)

    def CreateAction(self, name):
        assert name == "Print"
        return self

    def CreateSet(self):
        self._pset = {}
        return self

    def GetDefault(self, pset):
        pass

    def SetItem(self, key, value):
        self._pset[key] = value

    def Execute(self, pset):
        time.sleep(self.convert_seconds)  # 변환에 걸리는 시간 흉내
        with open(self._pset["FileName"], "wb") as f:
            f.write(b"%PDF-1.4 fake")

    def Clear(self, option):
        assert option == 1
        self.clear_count += 1
        if self.on_converted:
            self.on_converted()

    def Quit(self):
        self.quit_count += 1


class QueueHarness:
    """모듈 전역을 패치한 상태에서 PDFConverterQueue를 돌리는 컨텍스트"""

    def __init__(self, fail_on=(), convert_seconds=0.0, idle_timeout=0.0,
                 create_fails=0, on_converted=None):
        self.created = []
        self.logs = []
        self.fail_on = fail_on
        self.convert_seconds = convert_seconds
        self.idle_timeout = idle_timeout
        self.create_fails = create_fails
        self.on_converted = on_converted
        self.tmp = None

    def _hwp_factory(self, new=True, visible=False):
        if self.create_fails > 0:
            self.create_fails -= 1
            raise RuntimeError("인스턴스 생성 실패 (의도된 테스트 오류)")
        hwp = FakeHwp(self.fail_on, self.convert_seconds, self.on_converted)
        self.created.append(hwp)
        return hwp

    def __enter__(self):
        self._saved = (fm.pyhwpx, fm.PYHWPX_AVAILABLE, fm.PDFConverterQueue._initialize_com,
                       fm.HWP_IDLE_TIMEOUT, fm.HWP_QUIT_WAIT, fm.QUEUE_GET_TIMEOUT,
                       fm.MAX_HWP_INIT_RETRIES)
        fm.pyhwpx = type("FakePyhwpx", (), {"Hwp": staticmethod(self._hwp_factory)})
        fm.PYHWPX_AVAILABLE = True
        fm.PDFConverterQueue._initialize_com = lambda self: True  # pythoncom 없는 환경 우회
        fm.HWP_IDLE_TIMEOUT = self.idle_timeout
        fm.HWP_QUIT_WAIT = 0
        fm.QUEUE_GET_TIMEOUT = 0.05
        fm.MAX_HWP_INIT_RETRIES = 2

        self.tmp = tempfile.TemporaryDirectory()
        self.queue = fm.PDFConverterQueue(
            log_callback=lambda m, lvl="info": self.logs.append((lvl, m)))
        return self

    def __exit__(self, *exc):
        self.drain()
        (fm.pyhwpx, fm.PYHWPX_AVAILABLE, fm.PDFConverterQueue._initialize_com,
         fm.HWP_IDLE_TIMEOUT, fm.HWP_QUIT_WAIT, fm.QUEUE_GET_TIMEOUT,
         fm.MAX_HWP_INIT_RETRIES) = self._saved
        self.tmp.cleanup()

    def submit(self, *names):
        """파일을 만들고 큐에 넣는다"""
        for name in names:
            path = os.path.join(self.tmp.name, name)
            with open(path, "wb") as f:
                f.write(b"hwp")
            self.queue.add_task(path, self.tmp.name, name)

    def drain(self, timeout=30):
        thread = self.queue.processing_thread
        if thread:
            thread.join(timeout=timeout)
            assert not thread.is_alive(), "큐 스레드가 종료되지 않음"

    def count(self, level):
        return sum(1 for lvl, _ in self.logs if lvl == level)


def test_instance_is_reused_across_files():
    with QueueHarness() as h:
        h.submit("a.hwp", "b.hwp", "c.hwp")
        h.drain()

    assert len(h.created) == 1, f"파일마다 인스턴스를 새로 만들고 있음 (생성 {len(h.created)}회)"
    hwp = h.created[0]
    assert len(hwp.opened) == 3, f"열린 파일 수 {len(hwp.opened)}"
    assert hwp.clear_count == 3, f"문서 닫기 {hwp.clear_count}회 (파일당 1회여야 함)"
    assert hwp.quit_count == 1, f"Quit {hwp.quit_count}회 (큐 소진 시 1회여야 함)"
    assert h.count("success") == 3


def test_broken_instance_is_replaced_after_failure():
    # b.hwp 변환이 실패하면 인스턴스를 버리고 c.hwp는 새 인스턴스로 처리해야 한다
    with QueueHarness(fail_on={"b.hwp"}) as h:
        h.submit("a.hwp", "b.hwp", "c.hwp")
        h.drain()

    assert len(h.created) == 2, f"실패 후 인스턴스를 교체하지 않음 (생성 {len(h.created)}회)"
    assert h.created[0].quit_count == 1, "실패한 인스턴스가 종료되지 않음"
    assert [os.path.basename(p) for p in h.created[1].opened] == ["c.hwp"]
    assert h.count("error") == 1
    assert h.count("success") == 2


def test_instance_survives_a_conversion_longer_than_idle_timeout():
    """유휴 판정은 '작업이 끝난 시점'부터여야 한다.

    변환에 걸린 시간을 유휴로 세면, 유휴 한계보다 오래 걸리는 변환마다
    인스턴스가 종료돼 재사용이 통째로 무효가 된다.
    """
    converted = threading.Event()
    # 변환 0.8초 > 유휴 한계 0.4초 — 유휴를 작업 시작부터 재면 첫 변환 직후 인스턴스를 버린다
    with QueueHarness(convert_seconds=0.8, idle_timeout=0.4,
                      on_converted=converted.set) as h:
        h.submit("first.hwp")
        assert converted.wait(timeout=10), "첫 변환이 끝나지 않음"
        # queue.Empty 경로를 반드시 한 번 타되(> QUEUE_GET_TIMEOUT),
        # 유휴 한계 안에는 도착하도록(< idle_timeout) 간격을 둔다
        time.sleep(0.15)
        h.submit("second.hwp")
        h.drain()

    assert len(h.created) == 1, (
        f"긴 변환 뒤 인스턴스가 폐기됨 (생성 {len(h.created)}회) — "
        "유휴 시작 시각을 작업 완료가 아니라 시작 시점으로 재고 있음")
    assert h.created[0].clear_count == 2


def test_creation_failure_does_not_disable_conversion_forever():
    """인스턴스 생성 실패는 배치 단위로만 포기해야 한다 (앱 재시작 없이 복구 가능)."""
    with QueueHarness(create_fails=fm.MAX_HWP_INIT_RETRIES + 5) as h:
        h.submit("a.hwp")
        h.drain()
        assert h.count("error") >= 1
        assert not h.created, "생성이 실패했는데 인스턴스가 만들어짐"

        h.create_fails = 0  # 한컴이 복구된 상황
        h.submit("b.hwp")
        h.drain()

    assert len(h.created) == 1, "한 번 실패한 뒤 영구히 포기하고 있음 (hwp_unavailable 미초기화)"
    assert [os.path.basename(p) for p in h.created[0].opened] == ["b.hwp"]


def test_rename_reports_no_op_as_success_not_error():
    """'바꿀 것이 없음'은 (None, None) — 에러 메시지 문자열로 신호하지 않는다."""
    rename = fm.DateHeaderProcessor.rename_file_with_date
    with tempfile.TemporaryDirectory() as tmp:
        def make(name):
            path = os.path.join(tmp, name)
            with open(path, "wb") as f:
                f.write(b"x")
            return path

        # 이미 원하는 형식 → 변경 없음, 에러도 없음
        assert rename(make("240115 보고서.hwp")) == (None, None)

        # 구분자가 언더스코어면 공백으로 정규화
        new_name, error = rename(make("240116_보고서.hwp"))
        assert (new_name, error) == ("240116 보고서.hwp", None), (new_name, error)

        # 8자리 날짜는 6자리로 축약
        new_name, error = rename(make("20240117 보고서.hwp"))
        assert (new_name, error) == ("240117 보고서.hwp", None), (new_name, error)

        # 지원하지 않는 확장자는 진짜 에러
        new_name, error = rename(make("메모.xyz"))
        assert new_name is None and error and "확장자" in error, (new_name, error)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"  ✓ {name}")
    print("전체 통과")
