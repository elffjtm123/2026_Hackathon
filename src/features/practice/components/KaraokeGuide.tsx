import { useMemo } from "react";
import { analyzeScript, formatTime } from "../scriptTools";
import type { ScriptProgress, SessionPhase } from '../../../lib/realtimeProtocol';

type KaraokeGuideProps = {
  script: string;
  timeLimitSeconds: number;
  elapsedSeconds: number;
  karaokeEnabled: boolean;
  keywordHintEnabled: boolean;
  progress?: ScriptProgress;
  sentenceHints?: Record<number, string>;
  phase?: SessionPhase;
};

export function KaraokeGuide({
  script,
  timeLimitSeconds,
  elapsedSeconds,
  karaokeEnabled,
  keywordHintEnabled,
  progress,
  sentenceHints = {},
  phase,
}: KaraokeGuideProps) {
  const plan = useMemo(
    () => analyzeScript(script, timeLimitSeconds),
    [script, timeLimitSeconds]
  );
  const currentIndex = progress?.current_token_index ?? -1;
  const actualPercent = Math.round((progress?.progress_ratio ?? 0) * 100);
  const remainingSeconds = Math.max(0, timeLimitSeconds - elapsedSeconds);

  const endsSentence = (index: number) => /[.!?。！？]+$/.test(plan.timeline[index]?.text ?? "");
  // Once the last word of a sentence is recognized there is nothing left to read in it, so the
  // guide shows the next sentence; otherwise the presenter would wait for a line that never comes.
  const finishedSentence = currentIndex >= 0 && endsSentence(currentIndex) && currentIndex + 1 < plan.timeline.length;
  const shownIndex = finishedSentence ? currentIndex + 1 : currentIndex;
  let lastSentenceEnd = -1;
  for (let index = 0; index < shownIndex; index += 1) {
    if (endsSentence(index)) {
      lastSentenceEnd = index;
    }
  }
  const sentenceStart = Math.max(0, lastSentenceEnd + 1);
  const sentenceEndOffset = plan.timeline
    .slice(Math.max(0, shownIndex))
    .findIndex((item) => /[.!?。！？]+$/.test(item.text));
  const sentenceEnd =
    sentenceEndOffset >= 0 ? Math.max(0, shownIndex) + sentenceEndOffset + 1 : plan.timeline.length;
  const sentenceTokens = plan.timeline.slice(
    sentenceStart,
    Math.min(plan.timeline.length, sentenceEnd)
  );
  const nextEndOffset = plan.timeline.slice(sentenceEnd).findIndex((item) => endsSentence(item.index));
  const nextSentence = plan.timeline
    .slice(sentenceEnd, nextEndOffset >= 0 ? sentenceEnd + nextEndOffset + 1 : plan.timeline.length)
    .map((item) => item.text)
    .join(" ");
  const hint = sentenceHints[(progress?.current_sentence_index ?? 0) + (finishedSentence ? 1 : 0)]?.trim();
  const guideStatus = currentIndex >= 0
    ? progress?.alignment_status === 'uncertain' ? '정렬 불확실, 마지막 위치 유지' : '대본 위치 확인'
    : phase === 'preparing' ? '모델 준비 중, 첫 문장 미리보기'
    : phase === 'calibrating' ? '정면 보정 후 대본을 읽어 주세요'
    : progress?.alignment_status === 'uncertain' ? '대본과 일치하는 발화를 찾지 못했습니다. 원문을 확인해 주세요.'
    : phase === 'running' && elapsedSeconds >= 10 ? '음성 인식 결과 대기, 마이크 입력을 확인해 주세요'
    : '대본을 읽으면 인식된 위치에 맞춰 진행합니다';

  if ((!karaokeEnabled && !keywordHintEnabled) || !plan.normalizedScript) {
    return null;
  }

  return (
    <section className="karaoke-guide" aria-label="발표 진행 오버레이">
      <div className="progress-track">
        <span style={{ transform: `scaleX(${actualPercent / 100})` }} />
      </div>
      {keywordHintEnabled ? (
        <div className="keyword-hints" aria-live="polite">
          <span>{hint || '힌트 미설정, 대본을 확인하세요.'}</span>
        </div>
      ) : (
        <div className="karaoke-line" aria-live="polite">
          {sentenceTokens.length ? (
            sentenceTokens.map((item) => (
              <span
                key={`${item.index}-${item.text}`}
                className={
                  item.index === currentIndex
                    ? "current"
                    : item.index < currentIndex
                      ? "past"
                      : ""
                }
              >
                {item.text}
              </span>
            ))
          ) : (
            <span>대본을 입력하세요.</span>
          )}
        </div>
      )}
      {!keywordHintEnabled && nextSentence ? <p className="karaoke-next">{nextSentence}</p> : null}
      <p className="karaoke-status">{guideStatus}</p>
      <div className="karaoke-stats">
        <span>실제 진행 {actualPercent}%</span>
        <span>목표 진행 {Math.min(100, Math.round(elapsedSeconds / Math.max(timeLimitSeconds, 1) * 100))}%</span>
        <span>{formatTime(elapsedSeconds)} / {formatTime(timeLimitSeconds)}</span>
        <span>남은 시간 {formatTime(remainingSeconds)}</span>
        <span>목표 속도 {plan.targetSyllablesPerMinute} 음절/분</span>
      </div>
    </section>
  );
}
