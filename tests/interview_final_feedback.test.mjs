import assert from 'node:assert/strict';
import test from 'node:test';
import {finalFeedbackModel, finalFeedbackOpenKey} from '../src/features/interview/finalFeedback.ts';

const item = (extra = {}) => ({question_id: 'q1', status: 'evaluated', not_evaluable_reason: null, grades: {},
  excluded_items: [], partial: false, score: 3, follow_up_ids: [], ...extra});
const evaluation = (extra = {}) => ({items: [item()], overall_score: 3, model: 'm', elapsed_seconds: 120, warnings: [],
  summary: {overview: '전체적으로 구체적이었습니다.', strengths: ['근거가 구체적'], improvements: ['결론을 먼저'], next_goals: ['수치 예시 추가']}, ...extra});

test('a finished evaluation shows its summary as the answer section', () => {
  const m = finalFeedbackModel({status: 'complete', evaluation: evaluation()});
  assert.deepEqual(m.answer, {overview: '전체적으로 구체적이었습니다.', strengths: ['근거가 구체적'], improvements: ['결론을 먼저'], nextGoals: ['수치 예시 추가']});
  assert.equal(m.note, null);
});

test('partially evaluated questions are mentioned with their count', () => {
  const m = finalFeedbackModel({status: 'complete', evaluation: evaluation({items: [item({partial: true}), item(), item({partial: true})]})});
  assert.match(m.note, /2개 질문/);
  assert.match(m.note, /부분 평가/);
  assert.ok(m.answer);
});

test('a failed or missing evaluation gives delivery-only content and a one-line note', () => {
  for (const status of ['failed', 'cancelled', 'idle']) {
    const m = finalFeedbackModel({status, evaluation: null});
    assert.equal(m.answer, null);
    assert.match(m.note, /답변 평가를 받지 못해/);
  }
});

test('a completed evaluation without a summary points to the per-question results, unlike a failed one', () => {
  const m = finalFeedbackModel({status: 'complete', evaluation: evaluation({summary: {strengths: [], improvements: [], next_goals: []}, warnings: ['summary_failed']})});
  assert.equal(m.answer, null);
  assert.match(m.note, /종합 요약을 만들지 못했습니다/);
  assert.match(m.note, /문항별 결과/);
  assert.doesNotMatch(m.note, /답변 평가를 받지 못해/);
});

test('a running evaluation says it is still in progress', () => {
  const m = finalFeedbackModel({status: 'running', evaluation: null});
  assert.equal(m.answer, null);
  assert.match(m.note, /진행 중/);
});

test('the open key changes only when the evaluation settles, so the dialog opens once per session and outcome', () => {
  const key = (sessionId, status) => finalFeedbackOpenKey({sessionId, status});
  for (const status of ['idle', 'running', 'cancelled']) assert.equal(key('s1', status), null);
  assert.equal(key(null, 'complete'), null);
  assert.equal(key('s1', 'complete'), key('s1', 'complete'));
  assert.notEqual(key('s1', 'failed'), key('s1', 'complete'));
  assert.notEqual(key('s1', 'complete'), key('s2', 'complete'));
  assert.ok(key('s1', 'failed'));
});
