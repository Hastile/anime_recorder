"""OBS WebSocket(v5) 제어. OBS가 꺼져 있어도 서버가 죽지 않도록 감싼다."""

from __future__ import annotations

import base64
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)


class ObsError(RuntimeError):
    pass


@dataclass
class ObsStatus:
    connected: bool
    recording: bool = False
    paused: bool = False
    duration_ms: int = 0
    bytes: int = 0
    error: str | None = None

    def as_dict(self) -> dict:
        return self.__dict__.copy()


class ObsController:
    def __init__(self, host: str, port: int, password: str, timeout: float = 3.0):
        self._args = dict(host=host, port=port, password=password, timeout=timeout)
        self._client = None
        self._lock = threading.Lock()

    def _get(self):
        if self._client is None:
            import obsws_python as obs  # 지연 import: 테스트/데모 모드에서는 불필요

            try:
                self._client = obs.ReqClient(**self._args)
            except Exception as e:  # 연결 거부, 비밀번호 오류 등
                raise ObsError(f"OBS에 연결할 수 없습니다: {e}") from e
        return self._client

    def _call(self, name: str, *args):
        with self._lock:
            client = self._get()
            try:
                return getattr(client, name)(*args)
            except Exception as e:
                # 연결이 끊긴 경우 다음 호출에서 다시 연결
                try:
                    client.disconnect()
                except Exception:
                    pass
                self._client = None
                raise ObsError(str(e)) from e

    def status(self) -> ObsStatus:
        try:
            r = self._call("get_record_status")
        except ObsError as e:
            return ObsStatus(connected=False, error=str(e))
        return ObsStatus(
            connected=True,
            recording=bool(r.output_active),
            paused=bool(getattr(r, "output_paused", False)),
            duration_ms=int(getattr(r, "output_duration", 0) or 0),
            bytes=int(getattr(r, "output_bytes", 0) or 0),
        )

    def start(self) -> None:
        self._call("start_record")

    def stop(self) -> str | None:
        r = self._call("stop_record")
        return getattr(r, "output_path", None)

    def pause(self) -> None:
        self._call("pause_record")

    def resume(self) -> None:
        self._call("resume_record")

    def record_directory(self) -> str | None:
        try:
            return self._call("get_record_directory").record_directory
        except ObsError:
            return None

    def scene_name(self) -> str:
        scene = self._call("get_current_program_scene")
        return getattr(scene, "scene_name", None) or scene.current_program_scene_name

    def scenes(self) -> list[str]:
        r = self._call("get_scene_list")
        return [x.get("sceneName") for x in getattr(r, "scenes", []) if x.get("sceneName")]

    def set_scene(self, name: str) -> None:
        self._call("set_current_program_scene", name)

    def scene_items(self, scene: str | None = None) -> list[dict]:
        return list(self._call("get_scene_item_list", scene or self.scene_name()).scene_items)

    def inputs(self) -> list[dict]:
        return list(self._call("get_input_list").inputs)

    def is_muted(self, name: str) -> bool:
        return bool(self._call("get_input_mute", name).input_muted)

    def window(self, name: str):
        return self._call("get_input_settings", name).input_settings.get("window")

    def monitor(self, name: str):
        return self._call("get_input_audio_monitor_type", name).monitor_type

    def set_window(self, input_name: str, window: str, *, capture: bool = False) -> None:
        """윈도우 캡처 / 응용 프로그램 오디오 캡처 소스가 잡을 창을 지정.

        capture=True면 영상 소스용으로 캡처 방식까지 고정한다.
        method: 0 자동, 1 BitBlt, 2 WGC. Chromium 계열은 BitBlt에서
        검은 화면이 되므로 WGC(2)를 강제한다.
        priority: 0 클래스, 1 제목, 2 실행파일. 실행파일 우선이면 평소 쓰는
        같은 브라우저 창을 잡을 수 있어 제목 일치(1)로 고정하고, 제목이
        바뀌면 서버가 다시 바인딩한다.
        """
        settings = {"window": window}
        if capture:
            settings.update(method=2, priority=1)
        self._call("set_input_settings", input_name, settings, True)

    def input_settings(self, name: str) -> dict:
        return dict(self._call("get_input_settings", name).input_settings or {})

    def video_settings(self) -> dict:
        r = self._call("get_video_settings")
        return {"base_width": getattr(r, "base_width", None),
                "base_height": getattr(r, "base_height", None)}

    def set_scene_item_transform(self, scene: str, item_id: int, transform: dict) -> None:
        self._call("set_scene_item_transform", scene, item_id, transform)

    def screenshot(self, width: int = 640, name: str | None = None) -> bytes | None:
        name = name or self.scene_name()
        height = max(8, width * 9 // 16)
        r = self._call("get_source_screenshot", name, "jpg", width, height, 70)
        data = r.image_data
        if "," in data:
            data = data.split(",", 1)[1]
        return base64.b64decode(data)


class FakeObs:
    """--demo 모드와 테스트용 가짜 OBS."""

    def __init__(self, record_dir: str | Path = "."):
        self.recording = False
        self.paused = False
        self._started = 0.0
        self._paused_total = 0.0
        self._paused_at = 0.0
        self.record_dir = str(record_dir)
        self.output_path: str | None = None
        self.clock = time.monotonic
        self.items = [{"sourceName": "브라우저", "inputKind": "window_capture", "sceneItemEnabled": True}]
        self.input_list = [{"inputName": "브라우저", "inputKind": "window_capture"},
                           {"inputName": "브라우저 소리", "inputKind": "wasapi_process_output_capture"}]
        self.muted: dict[str, bool] = {}
        self.windows: dict[str, str] = {}
        self.settings: dict[str, dict] = {}
        self.transforms: dict[tuple, dict] = {}
        self.shot: bytes | None = None  # 소스 스크린샷 재현용
        self.scene = "테스트"
        self.scene_items_by_scene: dict[str, list[dict]] = {}
        self.start_ignored = False  # start_record가 조용히 무시되는 상황 재현용

    def _elapsed(self) -> float:
        if not self.recording:
            return 0.0
        end = self._paused_at if self.paused else self.clock()
        return end - self._started - self._paused_total

    def status(self) -> ObsStatus:
        return ObsStatus(
            connected=True,
            recording=self.recording,
            paused=self.paused,
            duration_ms=int(self._elapsed() * 1000),
            bytes=int(self._elapsed() * 1_500_000),
        )

    def start(self) -> None:
        if self.recording:
            raise ObsError("이미 녹화 중입니다")
        if self.start_ignored:
            return
        self.recording, self.paused = True, False
        self._started, self._paused_total = self.clock(), 0.0

    def stop(self) -> str | None:
        if not self.recording:
            raise ObsError("녹화 중이 아닙니다")
        self.recording = False
        return self.output_path

    def pause(self) -> None:
        self.paused, self._paused_at = True, self.clock()

    def resume(self) -> None:
        self._paused_total += self.clock() - self._paused_at
        self.paused = False

    def record_directory(self) -> str | None:
        return self.record_dir

    def scenes(self) -> list[str]:
        return list(self.scene_items_by_scene) or [self.scene]

    def set_scene(self, name: str) -> None:
        self.scene = name

    def scene_items(self, scene: str | None = None) -> list[dict]:
        return self.scene_items_by_scene.get(scene or self.scene, self.items)

    def inputs(self) -> list[dict]:
        return self.input_list

    def is_muted(self, name: str) -> bool:
        return self.muted.get(name, False)

    def scene_name(self):
        return self.scene

    def window(self, name):
        return self.windows.get(name)

    def monitor(self, name):
        return "OBS_MONITORING_TYPE_NONE"

    def set_window(self, input_name: str, window: str, *, capture: bool = False) -> None:
        self.windows[input_name] = window
        st = self.settings.setdefault(input_name, {})
        st["window"] = window
        if capture:
            st.update(method=2, priority=1)

    def input_settings(self, name: str) -> dict:
        return dict(self.settings.get(name, {}))

    def video_settings(self) -> dict:
        return {"base_width": 1920, "base_height": 1080}

    def set_scene_item_transform(self, scene: str, item_id: int, transform: dict) -> None:
        self.transforms[(scene, item_id)] = transform

    def screenshot(self, width: int = 640, name: str | None = None) -> bytes | None:
        return self.shot
