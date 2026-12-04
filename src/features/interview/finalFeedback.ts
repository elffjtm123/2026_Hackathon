import type { EvaluationStatus } from './useInterviewEvaluation.ts';
import type { InterviewEvaluation } from './types.ts';

// What the interview version of the final-feedback dialog shows and when it opens.
// The delivery part (gaze, rate, fillers) comes from the session summary, which the server
// already computes without the round breaks, so nothing here recounts them.

export type AnswerFeedback = {overview: string; strengths: string[]; improvements: string[]; nextGoals: string[]};
export type FinalFeedbackModel = {answer: AnswerFeedback | null; note: string | null};

export function finalFeedbackModel({status, evaluation}: {status: EvaluationStatus; evaluation: InterviewEvaluation | null}): FinalFeedbackModel {
  if (status === 'running') return {answer: null, note: '답변 평가가 아직 진행 중입니다. 끝나면 이 화면에서 다시 확인할 수 있습니다.'};
  if (status !== 'complete' || !evaluation)
    return {answer: null, note: '답변 평가를 받지 못해 말하기 분석만 보여 드립니다.'};
  const {summary} = evaluation;
  if (!(summary.strengths.length || summary.improvements.length || summary.next_goals.length))
    return {answer: null, note: '종합 요약을 만들지 못했습니다. 문항별 결과는 결과 화면에서 확인하세요.'};
  const partial = evaluation.items.filter(item => item.partial).length;
  return {
    answer: {overview: summary.overview, strengths: summary.strengths, improvements: summary.improvements, nextGoals: summary.next_goals},
    note: partial ? `${partial}개 질문은 근거가 부족한 항목을 뺀 부분 평가입니다.` : null,
  };
}

// The dialog opens when this key appears or changes: once the evaluation settles (success or
// failure), once per session and outcome. Null while running, idle or after a user cancel.
// A retry that succeeds after a failure is a new outcome and opens it once more.
export function finalFeedbackOpenKey(input: {sessionId: string | null; status: EvaluationStatus}): string | null {
  if (!input.sessionId || (input.status !== 'complete' && input.status !== 'failed')) return null;
  return `${input.sessionId}:${input.status}`;
}
