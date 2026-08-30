#!/usr/bin/env python3
"""
OAK-D SR RTSP 스트리머

라즈베리파이(Ubuntu)에서 OAK-D SR 카메라의 중앙 컬러(RGB) 카메라를 1080p로 구동하고,
온보드 VPU가 하드웨어 H.264 인코딩한 비트스트림을 FFmpeg(-c copy, 재인코딩 없음)로
AWS EC2의 MediaMTX(RTSP)로 실시간 push 한다.

  OAK-D SR VPU(H.264) --USB--> FFmpeg(-c copy) --RTSP/TCP--> MediaMTX --> Android 뷰어

라파 CPU는 인코딩된 바이트를 relay 만 하므로 CPU 점유가 매우 낮다.

설정 주입 우선순위: CLI 인자 > 환경변수(SERVER_IP, ROBOT_ID) > 기본값
RTSP URL 규칙: rtsp://[SERVER_IP]:8554/{robot_id}_stream
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from typing import List, Optional

# ---------------------------------------------------------------------------
# 상수 / 기본값
# ---------------------------------------------------------------------------
DEFAULT_PORT = 8554
DEFAULT_ROBOT_ID = "oakd"
DEFAULT_FPS = 30
DEFAULT_BITRATE = 4_000_000  # 4 Mbps
DEFAULT_PROFILE = "h264"

# FFmpeg 프로세스 단계적 종료 대기 시간(초)
FFMPEG_TERM_TIMEOUT = 5

# 자동 재시작 백오프 (초): 연속 실패 시 점진 증가
RESTART_BACKOFF_START = 1.0
RESTART_BACKOFF_MAX = 15.0


# ---------------------------------------------------------------------------
# Task 1: 설정 주입 + URL 구성 (하드웨어 무관)
# ---------------------------------------------------------------------------
def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """
    CLI 인자를 파싱한다. --server-ip / --robot-id 는 지정되지 않으면
    각각 환경변수 SERVER_IP / ROBOT_ID 로 폴백한다.

    server_ip 가 끝까지 결정되지 않으면 명확한 에러로 종료한다.
    """
    parser = argparse.ArgumentParser(
        description="OAK-D SR RTSP 스트리머 (VPU H.264 -> MediaMTX)"
    )
    # 기본값을 argparse default로 두지 않고 None으로 받아, 환경변수 폴백을 명시적으로 처리한다.
    parser.add_argument("--server-ip", default=None,
                        help="MediaMTX 서버 IP (미지정 시 환경변수 SERVER_IP 사용). "
                             "# TODO: 한이음 계정 발급 후 실제 고정 IP로 교체")
    parser.add_argument("--robot-id", default=None,
                        help=f"로봇 ID, 스트림 경로 {{robot_id}}_stream 구성 "
                             f"(미지정 시 환경변수 ROBOT_ID, 기본값 '{DEFAULT_ROBOT_ID}')")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"RTSP 포트 (기본 {DEFAULT_PORT})")
    parser.add_argument("--fps", type=int, default=DEFAULT_FPS,
                        help=f"프레임레이트 (기본 {DEFAULT_FPS})")
    parser.add_argument("--bitrate", type=int, default=DEFAULT_BITRATE,
                        help=f"H.264 비트레이트 bps (기본 {DEFAULT_BITRATE})")
    parser.add_argument("--profile", default=DEFAULT_PROFILE,
                        help=f"인코딩 프로파일 (기본 {DEFAULT_PROFILE})")
    parser.add_argument("--no-restart", action="store_true",
                        help="스트림 끊김 시 자동 재시작 비활성화 (기본: 자동 재시작 ON)")
    parser.add_argument("--dry-run", action="store_true",
                        help="카메라/전송 없이 구성된 RTSP URL과 FFmpeg 커맨드만 출력")
    args = parser.parse_args(argv)

    # 환경변수 폴백
    if args.server_ip is None:
        args.server_ip = os.environ.get("SERVER_IP")
    if args.robot_id is None:
        args.robot_id = os.environ.get("ROBOT_ID", DEFAULT_ROBOT_ID)

    # server_ip 는 필수
    if not args.server_ip:
        parser.error(
            "server_ip가 필요합니다. --server-ip 인자 또는 SERVER_IP 환경변수로 지정하세요. "
            "# TODO: 한이음 계정 발급 후 실제 고정 IP로 교체"
        )

    # 자동 재시작은 기본 ON (--no-restart 로만 끔)
    args.auto_restart = not args.no_restart
    return args


def build_stream_path(robot_id: str) -> str:
    """robot_id -> '{robot_id}_stream'"""
    return f"{robot_id}_stream"


def build_rtsp_url(server_ip: str, port: int, robot_id: str) -> str:
    """
    MediaMTX RTSP URL을 구성한다. 인증 파라미터는 사용하지 않는다(현재 환경 무인증).
    형식: rtsp://[SERVER_IP]:[PORT]/{robot_id}_stream
    """
    return f"rtsp://{server_ip}:{port}/{build_stream_path(robot_id)}"


# ---------------------------------------------------------------------------
# Task 2: FFmpeg 커맨드 빌더 + 프로세스 관리 (하드웨어 무관)
# ---------------------------------------------------------------------------
def build_ffmpeg_cmd(rtsp_url: str) -> List[str]:
    """
    stdin(raw H.264 elementary stream)을 재인코딩 없이(-c:v copy) RTSP로 push 하는
    FFmpeg 커맨드를 구성한다. TCP 전송(-rtsp_transport tcp).
    """
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "warning",
        "-fflags", "+genpts",       # stdin raw h264에 PTS 생성
        "-f", "h264",               # 입력은 raw H.264 elementary stream
        "-i", "pipe:0",             # stdin
        "-c:v", "copy",             # 재인코딩 없음 (CPU 최소화 핵심)
        "-f", "rtsp",
        "-rtsp_transport", "tcp",   # TCP push
        rtsp_url,
    ]


def start_ffmpeg(rtsp_url: str) -> subprocess.Popen:
    """FFmpeg 프로세스를 stdin=PIPE로 실행한다."""
    cmd = build_ffmpeg_cmd(rtsp_url)
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)


def cleanup_ffmpeg(proc: Optional[subprocess.Popen],
                   timeout: float = FFMPEG_TERM_TIMEOUT) -> None:
    """
    FFmpeg를 단계적으로 안전 종료한다:
      stdin.close() -> terminate() -> wait(timeout) -> (미종료 시) kill()
    """
    if proc is None:
        return
    # 1) stdin 닫기 (EOF 전달)
    try:
        if proc.stdin is not None:
            proc.stdin.flush()
            proc.stdin.close()
    except (BrokenPipeError, OSError, ValueError):
        pass
    # 2) 정상 종료 요청
    try:
        proc.terminate()
    except (ProcessLookupError, OSError):
        return
    # 3) 대기 후 강제 종료
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass


# ---------------------------------------------------------------------------
# Task 3: DepthAI 파이프라인 구성 (하드웨어 의존)
# ---------------------------------------------------------------------------
def build_pipeline(fps: int = DEFAULT_FPS, bitrate: int = DEFAULT_BITRATE):
    """
    ColorCamera(1080p) -> VideoEncoder(H.264 HW) -> XLinkOut("h264") 파이프라인 구성.
    depthai가 설치된 환경에서만 호출 가능(하드웨어/런타임 의존).

    반환: depthai.Pipeline
    """
    import depthai as dai  # 지연 import: 하드웨어 없는 환경에서도 모듈 로드 가능

    pipeline = dai.Pipeline()

    cam = pipeline.create(dai.node.ColorCamera)
    cam.setResolution(dai.ColorCameraProperties.SensorResolution.THE_1080_P)
    cam.setBoardSocket(dai.CameraBoardSocket.CAM_A)  # 중앙 RGB
    cam.setFps(float(fps))
    cam.setInterleaved(False)

    encoder = pipeline.create(dai.node.VideoEncoder)
    # 짧은 GOP: 뷰어 접속 시 첫 키프레임까지 대기 최소화 (1초 간격)
    encoder.setDefaultProfilePreset(
        float(fps), dai.VideoEncoderProperties.Profile.H264_MAIN
    )
    encoder.setKeyframeFrequency(max(1, fps))       # 약 1초 간격 키프레임
    encoder.setBitrate(bitrate)

    xout = pipeline.create(dai.node.XLinkOut)
    xout.setStreamName("h264")

    # 연결: 카메라 비디오 -> 인코더 -> XLinkOut(bitstream)
    cam.video.link(encoder.input)
    encoder.bitstream.link(xout.input)

    return pipeline


# ---------------------------------------------------------------------------
# Task 4: 스트리밍 루프 (VPU -> stdin -> RTSP)
# ---------------------------------------------------------------------------
def stream_loop(output_queue, proc: subprocess.Popen, state) -> str:
    """
    인코딩 패킷을 큐에서 받아 FFmpeg stdin으로 relay 한다.
    state.running 이 False 가 되거나 FFmpeg가 죽으면(EOF/BrokenPipe) 종료한다.

    반환값(종료 사유):
      "stopped"     - 사용자 종료 요청(state.running=False)
      "ffmpeg_dead" - FFmpeg 프로세스가 먼저 종료됨
      "broken_pipe" - stdin write 중 파이프 끊김
    """
    while state.running:
        # FFmpeg가 먼저 죽었는지 확인
        if proc.poll() is not None:
            return "ffmpeg_dead"

        packet = output_queue.get()  # blocking get (순서 보장)
        data = packet.getData()

        try:
            proc.stdin.write(data)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            return "broken_pipe"

    return "stopped"


# ---------------------------------------------------------------------------
# Task 5: 상태 플래그 + 실행/재시작 + 안전 종료
# ---------------------------------------------------------------------------
class StreamerState:
    """SIGINT 등으로 루프 종료를 알리는 실행 상태 플래그."""
    def __init__(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False


def _run_once(args, state: StreamerState) -> str:
    """
    DepthAI device + FFmpeg를 한 번 세션으로 열어 스트리밍한다.
    device는 with 컨텍스트로 열어 자동 close 를 보장한다.
    """
    import depthai as dai  # 지연 import

    rtsp_url = build_rtsp_url(args.server_ip, args.port, args.robot_id)
    pipeline = build_pipeline(args.fps, args.bitrate)

    proc: Optional[subprocess.Popen] = None
    try:
        with dai.Device(pipeline) as device:
            proc = start_ffmpeg(rtsp_url)
            print(f"[ASOW] 스트리밍 시작 -> {rtsp_url}", flush=True)
            queue = device.getOutputQueue("h264", maxSize=30, blocking=True)
            return stream_loop(queue, proc, state)
    finally:
        cleanup_ffmpeg(proc)


def run(args, state: StreamerState) -> None:
    """
    메인 실행 루프. args.auto_restart 가 True면 세션 종료(사용자 종료 제외) 시
    백오프를 두고 자동 재시작한다.
    """
    backoff = RESTART_BACKOFF_START
    while state.running:
        try:
            reason = _run_once(args, state)
        except Exception as exc:  # 하드웨어/런타임 오류
            reason = "error"
            print(f"[ASOW] 세션 오류: {exc}", file=sys.stderr, flush=True)

        if reason == "stopped" or not state.running:
            print("[ASOW] 사용자 종료 요청으로 스트리밍을 종료합니다.", flush=True)
            break

        if not args.auto_restart:
            print(f"[ASOW] 세션 종료({reason}). 자동 재시작이 비활성화되어 종료합니다.", flush=True)
            break

        # 자동 재시작 (백오프)
        print(f"[ASOW] 세션 종료({reason}). {backoff:.1f}초 후 재시작합니다...",
              file=sys.stderr, flush=True)
        _interruptible_sleep(backoff, state)
        backoff = min(backoff * 2, RESTART_BACKOFF_MAX)


def _interruptible_sleep(seconds: float, state: StreamerState) -> None:
    """종료 요청이 오면 즉시 깨어나는 sleep."""
    end = time.monotonic() + seconds
    while state.running and time.monotonic() < end:
        time.sleep(0.1)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    rtsp_url = build_rtsp_url(args.server_ip, args.port, args.robot_id)

    if args.dry_run:
        # 하드웨어/전송 없이 구성 결과만 출력
        print(f"RTSP URL : {rtsp_url}")
        print(f"FFmpeg   : {' '.join(build_ffmpeg_cmd(rtsp_url))}")
        print(f"FPS      : {args.fps}")
        print(f"Bitrate  : {args.bitrate} bps")
        print(f"Restart  : {'ON' if args.auto_restart else 'OFF'}")
        return 0

    state = StreamerState()

    def _handle_sigint(signum, frame):
        print("\n[ASOW] 종료 신호 수신. 자원을 정리합니다...", flush=True)
        state.stop()

    signal.signal(signal.SIGINT, _handle_sigint)
    signal.signal(signal.SIGTERM, _handle_sigint)

    run(args, state)
    print("[ASOW] 정상 종료 완료.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
