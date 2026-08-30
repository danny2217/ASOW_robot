# ASOW OAK-D SR RTSP 스트리머

라즈베리파이(Ubuntu)에서 **OAK-D SR** 카메라의 중앙 컬러(RGB) 카메라를 1080p로 구동하고,
온보드 **VPU가 하드웨어 H.264 인코딩**한 비트스트림을 **FFmpeg(`-c copy`, 재인코딩 없음)** 로
AWS EC2의 **MediaMTX(RTSP)** 로 실시간 push 합니다.

```
OAK-D SR VPU(H.264) --USB--> FFmpeg(-c copy) --RTSP/TCP--> MediaMTX(:8554) --> Android 뷰어
```

라파 CPU는 인코딩된 바이트를 relay 만 하므로 CPU 점유가 매우 낮습니다(재인코딩 회피).

- **스트림 URL 규칙**: `rtsp://[SERVER_IP]:8554/{robot_id}_stream`
- **인증**: 현재 MediaMTX 무인증 구성 (URL에 인증 파라미터 없음)
- **자동 재시작**: 기본 활성화(ON). 스트림 끊김 시 백오프(1→15초)로 재연결

> Android 앱의 RTSP 뷰어가 소비하는 경로와 동일해야 합니다: `{robot_id}_stream`.

---

## 1. 설치

### 시스템 패키지 (FFmpeg)
```bash
sudo apt-get update
sudo apt-get install -y ffmpeg
```

### 파이썬 의존성
```bash
python3 -m pip install -r requirements.txt
```

### OAK-D SR USB 권한 (DepthAI udev 규칙, 최초 1회)
```bash
echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="03e7", MODE="0666"' | \
  sudo tee /etc/udev/rules.d/80-movidius.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
```

---

## 2. 실행

### 설정 주입 우선순위
`CLI 인자 > 환경변수(SERVER_IP, ROBOT_ID) > 기본값`

| 옵션 | 환경변수 | 기본값 | 설명 |
|------|----------|--------|------|
| `--server-ip` | `SERVER_IP` | (필수) | MediaMTX 서버 IP |
| `--robot-id` | `ROBOT_ID` | `oakd` | 스트림 경로 `{robot_id}_stream` |
| `--port` | – | `8554` | RTSP 포트 |
| `--fps` | – | `30` | 프레임레이트 |
| `--bitrate` | – | `4000000` | H.264 비트레이트(bps, 4Mbps) |
| `--no-restart` | – | – | 자동 재시작 끄기(기본 ON) |
| `--dry-run` | – | – | URL/FFmpeg 커맨드만 출력 |

> `SERVER_IP`는 코드에 하드코딩하지 않습니다.
> `# TODO: 한이음 계정 발급 후 실제 고정 IP로 교체`

### 예시
```bash
# CLI 인자로 실행
python3 oakd_rtsp_streamer.py --server-ip 43.203.42.191 --robot-id robot_01

# 환경변수로 실행
SERVER_IP=43.203.42.191 ROBOT_ID=robot_01 python3 oakd_rtsp_streamer.py

# 실제 카메라/전송 없이 구성만 확인 (dry-run)
python3 oakd_rtsp_streamer.py --server-ip 1.2.3.4 --robot-id robot_01 --dry-run
```

`--dry-run` 출력 예:
```
RTSP URL : rtsp://1.2.3.4:8554/robot_01_stream
FFmpeg   : ffmpeg -hide_banner -loglevel warning -fflags +genpts -f h264 -i pipe:0 -c:v copy -f rtsp -rtsp_transport tcp rtsp://1.2.3.4:8554/robot_01_stream
FPS      : 30
Bitrate  : 4000000 bps
Restart  : ON
```

### 종료
`Ctrl+C` (SIGINT) 로 종료하면 DepthAI device와 FFmpeg 프로세스가 안전하게 해제됩니다.

### 스트림 확인 (선택)
```bash
ffprobe rtsp://<SERVER_IP>:8554/<robot_id>_stream
```

---

## 3. 부팅 자동 실행 (systemd)

```bash
# 1) 환경변수 파일 배치 (IP/ROBOT_ID 주입)
sudo mkdir -p /etc/asow
sudo cp asow-streamer.env.example /etc/asow/asow-streamer.env
sudo nano /etc/asow/asow-streamer.env      # SERVER_IP 등 실제 값 입력

# 2) 스크립트 배치 (서비스 파일의 경로와 일치시킬 것)
sudo mkdir -p /opt/asow/ASOW_robot
sudo cp oakd_rtsp_streamer.py /opt/asow/ASOW_robot/

# 3) 서비스 등록
sudo cp asow-streamer.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/asow-streamer.service  # 문법 점검
sudo systemctl daemon-reload
sudo systemctl enable --now asow-streamer.service

# 상태/로그
systemctl status asow-streamer.service
journalctl -u asow-streamer.service -f
```

서비스는 `Restart=on-failure`로 프로세스 사망 시 재시작하며, 스크립트 자체도 스트림
끊김 시 내부적으로 자동 재시작(ON)하므로 이중 안전장치가 됩니다.

---

## 4. 테스트 (하드웨어 무관)

DepthAI/FFmpeg/카메라 없이 순수 로직(설정 파싱, URL 구성, FFmpeg 커맨드, relay 루프,
종료/재시작 상태 전이)을 검증합니다.

```bash
python3 -m unittest test_args -v
```

DepthAI가 설치된 환경에서는 파이프라인 생성 테스트도 함께 실행되고, 미설치 시 해당
테스트만 자동으로 건너뜁니다(skip).

---

## 파일 구성

| 파일 | 설명 |
|------|------|
| `oakd_rtsp_streamer.py` | 메인 스트리머 스크립트 |
| `test_args.py` | 하드웨어 무관 단위 테스트 |
| `requirements.txt` | 파이썬 의존성 |
| `asow-streamer.service` | 부팅 자동 실행용 systemd 유닛 |
| `asow-streamer.env.example` | systemd EnvironmentFile 예시 |
