# 면접 모드 시연 준비 가이드 (AI 에이전트용)

> **시연 녹화는 끝났습니다(2026-12-08).** 평소에는 `INTERVIEW_FIXED_QUESTIONS_PATH` 없이 `npm run dev:backend`로 실행합니다. 그러면 질문을 서류와 질문 은행에서 새로 만듭니다.
> 시연 때 이 값을 `.env`에 넣었거나 그 값을 설정한 터미널을 아직 쓰고 있다면, 값을 지우고 백엔드를 다시 띄웁니다. 아래 절차는 영상을 다시 찍을 때만 따릅니다.

이 가이드는 면접 모드 시연 영상을 녹화할 수 있게 사람의 컴퓨터를 준비하고 확인하는 절차입니다. 녹화는 사람이 [시연 대본.md](시연%20대본.md)를 보고 직접 합니다.

에이전트가 할 일은 아래 단계를 순서대로 진행하는 것입니다. 각 단계는 **완료 조건**을 확인한 뒤에 다음 단계로 넘어갑니다. 완료 조건을 채우지 못하면 그 단계에서 멈추고, 무엇이 부족한지 사람에게 알립니다.

명령은 **맥(bash)**과 **Windows(PowerShell)** 두 가지로 적었습니다. 사람의 OS에 맞는 쪽만 실행합니다.
- 면접 모드를 끝까지 검증한 기기는 맥(Apple Silicon)입니다.
- Windows에서는 Vulkan으로 음성 인식과 대본 요약까지 확인한 기록이 있습니다([../windows-local-update.md](../windows-local-update.md)). 면접 모드 자체는 Windows에서 돌려 본 적이 없습니다. 그래서 5단계 결과를 특히 꼼꼼히 사람에게 전합니다.

## 이 폴더의 파일

| 파일 | 쓰임 |
|---|---|
| `자기소개서.pdf`, `이력서.pdf` | 가상 지원자 이도윤(신입 백엔드 개발자)의 서류. 녹화 때 화면에서 올림. `.txt`는 같은 내용 |
| `fixed_questions.json` | 면접 질문 6개를 이 순서로 고정함. 질문 생성 대신 이 파일을 씀 |
| `시연 대본.md` | 사람이 읽을 답변 대본. `scripts/check_interview_demo.py`가 이 파일의 답변으로 결과를 미리 확인함 |

## 단계

모든 명령은 저장소 루트에서 실행합니다.

### 1. 기기 확인

```bash
uname -m && sysctl -n hw.memsize
```

```powershell
[Environment]::Is64BitOperatingSystem; (Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory; (Get-CimInstance Win32_VideoController).Name
```

**완료 조건:** 결과를 사람에게 알립니다.
- 맥: `arm64`가 나오고, 메모리가 17179869184(16GB) 이상이면 됩니다.
- Windows: 64비트이고, Vulkan을 지원하는 GPU가 있어야 합니다. 이전 Windows 확인은 Intel Arc에서 했습니다.
- 음성 인식과 Qwen3.5-9B(약 5.7GB)를 함께 띄웁니다. 메모리가 16GB보다 적으면 느리거나 실패할 수 있다고 알립니다.
- 진행할지는 사람이 정합니다.

### 2. 최신 main

```bash
git pull origin main
```

**완료 조건:** `docs/interview-demo/fixed_questions.json`과 `scripts/check_interview_demo.py`가 있습니다.

### 3. 모델 파일

필요한 파일은 다섯 개입니다. 없는 파일은 받습니다.

| 파일 | 맥 경로 | Windows 경로(예) |
|---|---|---|
| 얼굴 랜드마크 | `.models/face_landmarker.task` | 같음 |
| 음성 인식 모델 | `.models/Qwen3-ASR-0.6B-Q8_0.gguf` | 같음 |
| 음성 인식 라이브러리 (speech.cpp v0.8.8) | `.models/speech/libspeech.dylib` | `.models/speech/v0.8.8-win/speech.dll` |
| llama-server (llama.cpp b11429) | `.models/llama/llama-server` | `.models/llama-win-vulkan/b11429/llama-server.exe` |
| 생성 모델 | `.models/Qwen3.5-9B-Q4_K_M.gguf` | 같음 |

- 받는 곳은 루트 README "5-1. 모델 준비" ①~③에 있습니다.
- Windows에서는 라이브러리와 실행 파일을 Windows x64 Vulkan 빌드로 받습니다.
  - speech.cpp: https://github.com/nyosegawa/speech.cpp/releases/tag/v0.8.8
  - llama.cpp: https://github.com/ggml-org/llama.cpp/releases/tag/b11429
- Windows에서는 `.env`에 두 경로를 적어야 합니다. 기본값은 맥 경로이기 때문입니다. `.env`가 이미 있으면 두 값이 실제 파일을 가리키는지만 확인합니다.
  ```
  STT_LIBRARY_PATH=.models/speech/v0.8.8-win/speech.dll
  SUMMARY_SERVER_PATH=.models/llama-win-vulkan/b11429/llama-server.exe
  ```
- 그다음 `llama-server --version`을 실행합니다(Windows는 `.exe` 경로로).

**완료 조건:** 파일 다섯 개가 모두 있고, `llama-server --version`이 build 번호를 출력합니다.
- 면접 모드는 질문 생성, 추가 질문, 답변 평가에 Qwen3.5-9B를 씁니다. 그래서 대본 요약을 안 쓰더라도 llama-server가 필요합니다.
- 검증한 llama.cpp는 build 11429(commit `d81235049`)입니다. 이보다 훨씬 오래된 빌드는 앱이 쓰는 실행 옵션(`--reasoning`, `--fit`, `--chat-template-kwargs`)을 몰라서 시작에 실패할 수 있습니다. 5단계의 확인 스크립트가 실패하면 먼저 이것을 의심합니다.

### 4. 파이썬과 프런트엔드 의존성

`.venv`를 씁니다. 이미 있으면 의존성만 다시 설치합니다. 면접 모드에 `pypdf`와 `python-docx`가 새로 추가됐기 때문입니다.

```bash
python3 -m venv .venv   # .venv가 없을 때만
.venv/bin/python -m pip install -e '.[dev,ai]'
npm install
.venv/bin/python -c "import pypdf, docx; print('ok')"
```

```powershell
py -3 -m venv .venv   # .venv가 없을 때만
.venv\Scripts\python.exe -m pip install -e ".[dev,ai]"
npm install
.venv\Scripts\python.exe -c "import pypdf, docx; print('ok')"
```

**완료 조건:** 마지막 줄이 `ok`를 출력합니다.
- `npm run dev:backend`는 `.venv`만 찾습니다. 그래서 다른 이름의 가상환경을 쓰면 시스템 파이썬으로 실행되어 패키지를 찾지 못합니다.

### 5. 실제 모델로 대본 결과 미리 확인 (맥에서 약 3분)

앱 서버를 띄우기 전에 실행합니다. 스크립트가 llama-server를 직접 띄웠다가 끄므로, 앱이 모델을 쓰고 있으면 메모리가 부족할 수 있습니다.

```bash
.venv/bin/python scripts/check_interview_demo.py
```

```powershell
$env:PYTHONUTF8 = "1"; .venv\Scripts\python.exe scripts\check_interview_demo.py
```

이 스크립트는 `시연 대본.md`의 답변을 글자 그대로 넣습니다. 그다음 추가 질문 만들기와 답변 평가를 실제 모델로 돌립니다. 결과는 한국어로 출력합니다(Windows에서 `PYTHONUTF8`은 글자 깨짐을 막습니다).

**완료 조건:** 마지막에 `결과:` 줄이 나옵니다. 종료 코드에 따라 이렇게 합니다.

| 종료 코드 | 뜻 | 할 일 |
|---|---|---|
| 0 (`결과: 대본과 같음`) | 질문 3에 배운 점을 묻는 추가 질문 하나만 나왔고, 모든 질문이 평가됨 | 다음 단계로 |
| 2 (`결과: 대본과 다름`) | 모델은 돌지만 결과가 대본의 예상과 다름 | 출력된 차이를 사람에게 그대로 전합니다. 기기에 따라 결과가 달라질 수 있어서, 고장이라는 뜻은 아닙니다. 녹화를 진행할지는 사람이 정합니다 |
| 그 밖 | 모델을 띄우지 못함 | 3단계(모델 파일, `.env` 경로, llama-server 빌드)를 다시 확인합니다 |

### 6. 앱 실행

터미널 두 개가 필요한, 계속 떠 있어야 하는 프로세스입니다. 에이전트가 백그라운드로 띄울 수 없으면 사람에게 명령을 건네 직접 실행하게 합니다.

```bash
INTERVIEW_FIXED_QUESTIONS_PATH=docs/interview-demo/fixed_questions.json npm run dev:backend
```

```powershell
$env:INTERVIEW_FIXED_QUESTIONS_PATH = "docs/interview-demo/fixed_questions.json"; npm run dev:backend
```

두 번째 터미널(맥과 Windows 같음):

```bash
npm run dev -- --host 127.0.0.1
```

- 백엔드는 8000번, 프런트엔드는 5173번 포트를 씁니다. 프런트엔드는 기본으로 8000번 백엔드에 연결합니다.
- `INTERVIEW_FIXED_QUESTIONS_PATH`는 `APP_ENV=development`에서만 허용됩니다. `.env`의 `APP_ENV`가 다른 값이면 백엔드가 시작을 거부합니다. 값이 없으면 기본값이 `development`입니다.

질문 고정이 적용됐는지 확인합니다.

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/interview/plans -H 'Content-Type: application/json' -H 'Origin: http://127.0.0.1:5173' -d '{"documents":[],"job":"backend","exclude_common_ids":[]}' | python3 -c 'import json,sys; d=json.load(sys.stdin); print(len(d["questions"]), d["questions"][1]["kind"])'
```

```powershell
$r = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/interview/plans -ContentType 'application/json' -Headers @{Origin='http://127.0.0.1:5173'} -Body '{"documents":[],"job":"backend","exclude_common_ids":[]}'; "$($r.questions.Count) $($r.questions[1].kind)"
```

**완료 조건:** `6 document`가 출력됩니다.
- 서류 없이 요청했는데 두 번째 질문이 서류 기반(`document`)이면 고정 질문 파일이 쓰인 것입니다.
- 질문을 만드는 요청은 연습 세션이 진행 중이면 거절됩니다(`PRACTICE_ACTIVE`). 화면에서 면접을 시작하기 전에 확인합니다.

### 7. 사람에게 넘기기

사람에게 다음을 알립니다.
- 브라우저 주소: http://127.0.0.1:5173 (Chrome 권장). 연습 화면에서 면접 모드로 바꿉니다.
- 녹화 순서와 답변: `docs/interview-demo/시연 대본.md`
- 5단계 확인 결과(같음 또는 다름, 다르면 그 차이)와 측정된 시간. 영상에서 기다리는 구간을 편집할 때 참고합니다.

**완료 조건:** 위 세 가지를 사람에게 전했습니다.

## 고칠 때 주의할 점

- **대본 답변 표현:** 질문 3과 5의 답변에는 요소를 드러내는 말이 있습니다("이 방법을 고른 이유는", "결과는", "가장 먼저 고려할 사람은", "예상되는 결과는").
  - 모델은 이 말을 보고 답변에 그 요소가 있다고 판단합니다. 그래서 대본을 다듬을 때도 이 말은 그대로 둡니다.
  - 질문 3은 배운 점을 일부러 빼 둔 답변입니다. 2라운드에서 그 부분을 묻는 장면을 보여 주기 위해서입니다.
  - 대본을 고쳤으면 5단계를 다시 돌려 결과를 확인합니다.
- **질문 수정:** 질문을 바꾸려면 `fixed_questions.json`을 고칩니다. 백엔드가 요청마다 다시 읽으므로 서버를 다시 띄울 필요가 없습니다. 형식과 검사 규칙은 `app/modules/interview/fixed_questions.py`에 있습니다.
- **서류는 고치지 않는 쪽을 권합니다.** PDF를 만든 도구는 저장소에 없습니다. 또 서류 기반 질문(2, 3번)의 `source_quote`가 자기소개서 문장과 글자까지 같아야 합니다. 꼭 바꿔야 하면 `.txt`, `.pdf`, `fixed_questions.json`을 함께 맞춥니다.
