"""
oakd_rtsp_streamer 하드웨어 무관 로직 단위 테스트.

실행: python -m pytest test_args.py -v   (또는 python -m unittest test_args)
DepthAI/FFmpeg/카메라 없이 순수 로직(설정 파싱, URL 구성, FFmpeg 커맨드,
스트리밍 relay, 종료/재시작 상태 전이)을 검증한다.
"""

import unittest
from unittest import mock

import oakd_rtsp_streamer as st


# ---------------------------------------------------------------------------
# Task 1: 설정 주입 + URL 구성
# ---------------------------------------------------------------------------
class TestArgsAndUrl(unittest.TestCase):

    def test_cli_takes_priority_over_env(self):
        with mock.patch.dict("os.environ", {"SERVER_IP": "9.9.9.9", "ROBOT_ID": "envbot"}, clear=False):
            args = st.parse_args(["--server-ip", "1.2.3.4", "--robot-id", "robot_01"])
        self.assertEqual(args.server_ip, "1.2.3.4")
        self.assertEqual(args.robot_id, "robot_01")

    def test_env_fallback(self):
        with mock.patch.dict("os.environ", {"SERVER_IP": "10.0.0.5", "ROBOT_ID": "envbot"}, clear=False):
            args = st.parse_args([])
        self.assertEqual(args.server_ip, "10.0.0.5")
        self.assertEqual(args.robot_id, "envbot")

    def test_robot_id_default(self):
        with mock.patch.dict("os.environ", {"SERVER_IP": "10.0.0.5"}, clear=True):
            args = st.parse_args([])
        self.assertEqual(args.robot_id, st.DEFAULT_ROBOT_ID)  # "oakd"

    def test_missing_server_ip_errors(self):
        # 환경변수도 인자도 없으면 argparse가 SystemExit(2)로 종료
        with mock.patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(SystemExit):
                st.parse_args([])

    def test_build_rtsp_url_format(self):
        url = st.build_rtsp_url("1.2.3.4", 8554, "robot_01")
        self.assertEqual(url, "rtsp://1.2.3.4:8554/robot_01_stream")

    def test_stream_path(self):
        self.assertEqual(st.build_stream_path("oakd"), "oakd_stream")

    def test_url_has_no_auth_params(self):
        url = st.build_rtsp_url("1.2.3.4", 8554, "robot_01")
        self.assertNotIn("@", url)   # 무인증: user:pass@ 없음
        self.assertNotIn("?", url)   # 쿼리 파라미터 없음

    def test_auto_restart_default_on(self):
        args = st.parse_args(["--server-ip", "1.2.3.4"])
        self.assertTrue(args.auto_restart)

    def test_no_restart_flag(self):
        args = st.parse_args(["--server-ip", "1.2.3.4", "--no-restart"])
        self.assertFalse(args.auto_restart)


# ---------------------------------------------------------------------------
# Task 2: FFmpeg 커맨드 빌더 + 프로세스 정리
# ---------------------------------------------------------------------------
class TestFfmpegCmd(unittest.TestCase):

    def test_ffmpeg_cmd_contents(self):
        url = "rtsp://1.2.3.4:8554/robot_01_stream"
        cmd = st.build_ffmpeg_cmd(url)
        self.assertEqual(cmd[0], "ffmpeg")
        # 재인코딩 없음
        self.assertIn("-c:v", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        # stdin raw h264 입력
        self.assertEqual(cmd[cmd.index("-i") + 1], "pipe:0")
        self.assertEqual(cmd[cmd.index("-f") + 1], "h264")  # 첫 -f 는 입력 포맷
        # RTSP TCP push
        self.assertIn("-rtsp_transport", cmd)
        self.assertEqual(cmd[cmd.index("-rtsp_transport") + 1], "tcp")
        self.assertEqual(cmd[-1], url)

    def test_cleanup_terminate_then_kill_fallback(self):
        proc = mock.MagicMock()
        proc.stdin = mock.MagicMock()
        # terminate 후 wait가 timeout -> kill 호출되어야 함
        proc.wait.side_effect = st.subprocess.TimeoutExpired(cmd="ffmpeg", timeout=5)
        st.cleanup_ffmpeg(proc, timeout=0.01)
        proc.stdin.close.assert_called_once()
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()

    def test_cleanup_graceful_no_kill(self):
        proc = mock.MagicMock()
        proc.stdin = mock.MagicMock()
        proc.wait.return_value = 0  # 정상 종료
        st.cleanup_ffmpeg(proc, timeout=0.01)
        proc.terminate.assert_called_once()
        proc.kill.assert_not_called()

    def test_cleanup_none_is_safe(self):
        st.cleanup_ffmpeg(None)  # 예외 없이 통과해야 함


# ---------------------------------------------------------------------------
# Task 4: 스트리밍 relay 루프
# ---------------------------------------------------------------------------
class _FakePacket:
    def __init__(self, data: bytes):
        self._data = data

    def getData(self):
        return self._data


class _FakeQueue:
    def __init__(self, packets):
        self._packets = list(packets)

    def get(self):
        return self._packets.pop(0)


class TestStreamLoop(unittest.TestCase):

    def test_packets_written_in_order(self):
        packets = [_FakePacket(b"a"), _FakePacket(b"b"), _FakePacket(b"c")]
        state = st.StreamerState()

        written = []
        proc = mock.MagicMock()
        proc.poll.return_value = None  # 살아있음
        proc.stdin.write.side_effect = lambda d: written.append(d)

        # 3개 쓰면 종료하도록 write 카운트로 state 제어
        original = proc.stdin.write.side_effect

        def write_and_maybe_stop(d):
            written.append(d)
            if len(written) >= 3:
                state.stop()
        proc.stdin.write.side_effect = write_and_maybe_stop

        reason = st.stream_loop(_FakeQueue(packets), proc, state)
        self.assertEqual(written, [b"a", b"b", b"c"])
        self.assertEqual(reason, "stopped")

    def test_ffmpeg_dead_detected(self):
        state = st.StreamerState()
        proc = mock.MagicMock()
        proc.poll.return_value = 1  # 이미 죽음
        reason = st.stream_loop(_FakeQueue([_FakePacket(b"x")]), proc, state)
        self.assertEqual(reason, "ffmpeg_dead")

    def test_broken_pipe_detected(self):
        state = st.StreamerState()
        proc = mock.MagicMock()
        proc.poll.return_value = None
        proc.stdin.write.side_effect = BrokenPipeError()
        reason = st.stream_loop(_FakeQueue([_FakePacket(b"x")]), proc, state)
        self.assertEqual(reason, "broken_pipe")


# ---------------------------------------------------------------------------
# Task 5: 실행/재시작 상태 전이 + 안전 종료
# ---------------------------------------------------------------------------
class TestRunAndRestart(unittest.TestCase):

    def test_stopped_reason_no_restart(self):
        args = st.parse_args(["--server-ip", "1.2.3.4"])  # auto_restart ON
        state = st.StreamerState()
        with mock.patch.object(st, "_run_once", return_value="stopped") as m:
            st.run(args, state)
        m.assert_called_once()  # stopped면 재시작 안 함

    def test_auto_restart_then_stop(self):
        args = st.parse_args(["--server-ip", "1.2.3.4"])  # auto_restart ON
        state = st.StreamerState()

        calls = {"n": 0}

        def fake_run_once(a, s):
            calls["n"] += 1
            if calls["n"] >= 2:
                s.stop()          # 2번째 세션에서 사용자 종료로 전환
                return "stopped"
            return "broken_pipe"  # 1번째는 끊김 -> 재시작

        with mock.patch.object(st, "_run_once", side_effect=fake_run_once):
            with mock.patch.object(st, "_interruptible_sleep"):  # 백오프 대기 스킵
                st.run(args, state)
        self.assertEqual(calls["n"], 2)  # 끊김 후 1회 재시작했다

    def test_no_restart_flag_stops_after_failure(self):
        args = st.parse_args(["--server-ip", "1.2.3.4", "--no-restart"])
        state = st.StreamerState()
        with mock.patch.object(st, "_run_once", return_value="broken_pipe") as m:
            st.run(args, state)
        m.assert_called_once()  # 재시작 비활성 -> 실패 후 즉시 종료

    def test_state_stop(self):
        state = st.StreamerState()
        self.assertTrue(state.running)
        state.stop()
        self.assertFalse(state.running)


# ---------------------------------------------------------------------------
# main() dry-run
# ---------------------------------------------------------------------------
class TestMainDryRun(unittest.TestCase):

    def test_dry_run_exit_zero(self):
        rc = st.main(["--server-ip", "1.2.3.4", "--robot-id", "robot_01", "--dry-run"])
        self.assertEqual(rc, 0)


# ---------------------------------------------------------------------------
# Task 3: DepthAI 파이프라인 (depthai 설치 시에만 실행)
# ---------------------------------------------------------------------------
class TestPipeline(unittest.TestCase):

    def test_build_pipeline_if_depthai_available(self):
        try:
            import depthai  # noqa: F401
        except ImportError:
            self.skipTest("depthai 미설치 환경 - 파이프라인 테스트 건너뜀")
        pipeline = st.build_pipeline(fps=30, bitrate=4_000_000)
        self.assertIsNotNone(pipeline)


if __name__ == "__main__":
    unittest.main()
