<div align="center">

<a href="https://onbanbot.com">
  <img src="app/assets/site/logo.png" width="120" alt="온반봇 로고">
</a>

# 온반봇

**카카오톡 단톡방에서 `!`만 붙이면 쓰는 AI 비서**

대화를 기억하고, 정한 시각과 조건에 맞춰 알려주고, 메이플스토리 전투력까지 계산합니다.

[![Website](https://img.shields.io/badge/onbanbot.com-방문하기-ec4f93?style=for-the-badge)](https://onbanbot.com)
[![Commands](https://img.shields.io/badge/명령어-한눈에_보기-ff8cc0?style=for-the-badge)](https://onbanbot.com/commands)
[![Invite](https://img.shields.io/badge/단톡방에-초대하기-221a45?style=for-the-badge)](https://onbanbot.com/#invite)

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-1C3C3C?logo=langchain&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![Chroma](https://img.shields.io/badge/Chroma-memory-ff6fac)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

<br>

<a href="https://onbanbot.com"><img src="app/assets/site/hero.png" alt="온반봇 홈페이지" width="860"></a>

</div>

<br>

## 이런 걸 해요

<table>
<tr>
<td width="25%" align="center"><img src="app/assets/site/feature-chat.png" width="140" alt=""><br><b>대화와 기억</b></td>
<td width="25%" align="center"><img src="app/assets/site/feature-maple.png" width="140" alt=""><br><b>메이플스토리</b></td>
<td width="25%" align="center"><img src="app/assets/site/feature-alarm.png" width="140" alt=""><br><b>알림</b></td>
<td width="25%" align="center"><img src="app/assets/site/feature-life.png" width="140" alt=""><br><b>생활</b></td>
</tr>
<tr valign="top">
<td>사람마다 알려준 내용을 기억하고, 닉네임을 바꿔도 같은 사람으로 알아봐요. 안 읽은 대화는 <code>!요약</code>으로 따라잡아요.</td>
<td>프리셋 조합 중 가장 높은 전투력을 계산하고, 스펙업 비교, 환산표, 성장 기록, 길드 순위, 보스 정산까지 도와줘요.</td>
<td>"내일 3시에 알려줘", "삼성전자 20만원 넘으면 알려줘", "비 오면 아침에 알려줘"처럼 말로 등록해요.</td>
<td>영수증 사진으로 더치페이를 나누고, 날씨·주가·맛집을 찾고, 오래 걸리는 조사는 나중에 정리해서 올려줘요.</td>
</tr>
</table>

## 써 보기

단톡방에서 메시지 앞에 `!`를 붙이면 봇이 답합니다. 봇 메시지에 답장하면 `!` 없이도 이어서 물어볼 수 있어요.

```text
!오늘 서울 날씨 어때?
!내일 3시에 회의 알려줘
!요약                      ← 내가 마지막으로 말한 뒤 놓친 대화
!온반 전투력 얼마야?
!4명이서 나눠줘             ← 영수증 사진을 올린 뒤
```

전체 명령어는 [onbanbot.com/commands](https://onbanbot.com/commands)에 있습니다.

### 우리 단톡방에 초대하기

1. [홈페이지](https://onbanbot.com/#invite)의 버튼으로 온반봇과 1:1 오픈채팅을 엽니다.
2. `!사용신청 우리 길드방`처럼 쓰고 싶은 방을 적어 보냅니다. 오픈채팅방이면 링크를 적어 주세요.
3. 관리자가 승인하면 1:1 대화로 코드가 옵니다. 봇이 그 방에 들어간 뒤 `!사용시작 코드`를 보내면 바로 쓸 수 있습니다.

관리자가 승인한 방에서만 봇이 대답합니다.

## 주요 기능

| 분야 | 기능 |
|---|---|
| 대화 | gpt-4o 기반 답변과 도구 54개(검색, 날씨, 주가, 계산, 이미지 생성·분석 등, 질문마다 필요한 묶음만 보냄), 답장·멘션 문맥 이해 |
| 기억 | 사람별 기억(알레르기 같은 조건도 빠짐없이), 대화 요약 기억, 원문 키워드 검색, 방 분위기(페르소나) |
| 대화 통계 | 대화 점유율, `!방통계`(활발한 시간대·요일, 많이 나온 말), `!내통계`, 매주 월요일 `!방리포트`, 미니게임 랭킹. 닉네임을 바꿔도 같은 사람으로 셈 |
| 메이플 | 최고 프리셋 전투력(제논, 데몬어벤져, 이벤트 버프 자동 인식), 스펙업 비교, 환산표, 성장, 길드 순위 |
| 메뉴·로또 | 끼니·계절·날씨·취향을 보고 메뉴 하나 골라 주기(최근 추천 제외), 후보 중 무작위 선택, 로또 번호 뽑기와 등수별 확률 (`!저메추`, `!골라`, `!로또`) |
| 강화 계산 | 스타포스와 잠재·에디셔널·무기 소울 잠재 재설정의 평균 비용과 운 구간, 한 판 시뮬레이션 (`!스타포스`, `!큐브`, 넥슨 공식 확률) |
| 메이플 알림 | 업데이트 안내(패치노트 요약), 썬데이 메이플(안내 이미지 포함), 패치·임시 점검, 마감 임박 이벤트 (`!메이플알림 켜기`) |
| 보스 | 주간 보스 등록·일정, 목요일 초기화와 30분 전 알림, 드랍 등록, 정산 페이지, 개인 키로 `!내보스` |
| 알림 | 한 번·반복 알림, 주가·비 조건 알림, 대화 속 약속 감지 (`!약속감지 켜기`) |
| 생활 | 더치페이, 심층 조사, 방 게임 기록과 랭킹 |
| 운영 | 봇 패치노트 자동 공지(`!패치노트 켜기`), 운영 리포트(`!리포트`), 방 사용 신청과 승인 |

## 구조

```mermaid
flowchart LR
    K[카카오톡 단톡방] <-->|Iris 브리지| A[FastAPI<br>POST /iris]
    A --> C{명령어?}
    C -->|!보스, !요약 등| S[바로 처리]
    C -->|그 외 !메시지| G
    subgraph G[LangGraph 에이전트]
        direction LR
        R[retrieve<br>기억 불러오기] --> M[chat<br>gpt-4o] <--> T[tools<br>도구 54개]
        M --> W[store<br>사람별 기억 저장]
    end
    G --> A
    W -.-> DB[(Chroma<br>SQLite)]
    R -.-> DB
    F[FeatureWatcher<br>메이플 공지, 조건 알림, 패치노트] --> O[(bot_outbox)] --> K
```

- 메시지는 [Iris](https://github.com/dolidolih/Iris)(redroid에서 도는 카카오톡) 브리지로 받고 보냅니다.
- 같은 그래프를 웹훅과 LangGraph 개발 UI가 함께 씁니다.
- 원문 대화는 임베딩하지 않고 SQLite FTS5로 키워드 검색합니다. 임베딩 비용이 들지 않고, 몇 주 전 주가 같은 지난 정보가 끌려오지 않습니다.
- 봇이 스스로 보내는 메시지(알림, 공지)는 모두 `bot_outbox`를 거칩니다.

## 직접 실행하기

```bash
git clone https://github.com/tkdgus96/kakaotalk-ai-chatbot.git
cd kakaotalk-ai-chatbot
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # OPENAI_API_KEY 등 채우기

python main.py              # http://localhost:8000
```

- 카카오톡 없이 에이전트만 시험하려면 `langgraph dev --port 2024`를 띄우고 [Agent Chat UI](https://agentchat.vercel.app)에서 그래프 ID `agent`로 연결합니다.
- 테스트: `env ANONYMIZED_TELEMETRY=false .venv/bin/python -m unittest discover -s tests -p 'test_*.py'`
- 필요한 키와 설정은 [`.env.example`](.env.example)에 설명이 있습니다. 필수는 `OPENAI_API_KEY`이고, 네이버·Tavily·OpenWeather·넥슨·한국투자증권 키는 해당 도구를 쓸 때만 필요합니다.

## 문서

| 문서 | 내용 |
|---|---|
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | API, 메모리 구조, Iris 브리지, 보스 명령, 운영 리포트 |
| [deploy/iris/README.md](deploy/iris/README.md) | redroid와 Iris로 카카오톡 연결하기 |
| [deploy/auto-deploy/README.md](deploy/auto-deploy/README.md) | `main`에 푸시하면 서버가 받아 가는 자동 배포 |
| [개인정보 처리 안내](https://onbanbot.com/privacy) | 무엇을 저장하고 어떻게 지우는지, 넥슨 API 키 보관 방식 |
| [CLAUDE.md](CLAUDE.md) | 코드 구조와 주의할 점 (영문) |

## 라이선스

코드는 [MIT 라이선스](LICENSE)로 공개합니다. 캐릭터 이미지(`app/assets/site/`)는 메이플스토리 캐릭터를 바탕으로 한 팬아트라 MIT 적용 대상이 아니며, 넥슨의 권리를 따릅니다.

## 알림

- Data based on NEXON Open API.
- 이 서비스는 넥슨코리아와 관련이 없습니다. This service is not associated with NEXON Korea.
- 홈페이지와 README의 캐릭터 이미지는 메이플스토리 캐릭터 "온반"을 바탕으로 만든 팬아트입니다.

<div align="center">
<br>
<a href="https://onbanbot.com"><b>onbanbot.com</b></a> · <a href="https://onbanbot.com/notices">공지 및 상태</a> · <a href="https://onbanbot.com/#invite">단톡방에 초대하기</a>
</div>
