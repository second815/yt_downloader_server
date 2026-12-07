"""PLAN.md 부록 A의 요약 요청."""


def format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "알 수 없음"
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes:02}:{secs:02}"


def build_prompt(*, title: str, channel: str, duration: int | None, url: str, transcript: str) -> str:
    return f"""[요청]
아래 유튜브 스크립트를 타임스탬프를 유지한 상태로 상세 요약해라.
- 단순 요약이 아니라 영상 내용을 공부 자료처럼 정리해라.
- 말한 순서를 유지하되, 반복되는 말은 통합해라.
- 핵심 주장, 배경 설명, 원인, 결과, 전망, 수치, 사례를 빠뜨리지 마라.
- 화자의 의견과 객관적 사실을 구분해서 정리해라.
- 애매한 부분은 추측하지 말고 “스크립트상 불명확함”이라고 표시해라.
출력 형식:
1. 한 줄 요약
2. 타임스탬프별 상세 요약
3. 핵심 주장 정리
4. 근거/사례 정리
5. 최종 결론
6. 영상에서 주의해서 봐야 할 부분

[영상 정보]
제목: {title}
채널: {channel}
길이: {format_duration(duration)}
URL: {url}

[자막 원문]
{transcript}
"""
