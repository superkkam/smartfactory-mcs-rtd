/**
 * LLM 룰 생성 — Ablation 평가 하네스 (B방향 근거: "RAG/few-shot/Tool Use 없이 충분"의 정량 검증)
 *
 * 3개 구성 비교 (동일 25개 입력셋):
 *   1. full     = few-shot + Tool Use (현 프로덕션 구성)
 *   2. zeroshot = few-shot 제거 + Tool Use
 *   3. notool   = few-shot 유지 + Tool Use 미사용(free-form JSON 출력)
 *
 * 측정: Zod 파싱 성공률(%), 구조 불변성 통과율(%), 평균 생성 시간(초)
 * 실행: cd apps/rtd && npx tsx scripts/eval-llm-ablation.ts
 */
import { readFileSync, writeFileSync, appendFileSync } from 'fs';
import { resolve, dirname } from 'path';
import { fileURLToPath } from 'url';
import Anthropic from '@anthropic-ai/sdk';

import { buildUserMessage, buildSystemPrompt } from '../lib/llm/prompt-builder';
import { GENERATE_RULES_TOOL, GeneratedRulesSchema, validateGeneratedRules } from '../lib/llm/rule-schema';
import { RAG_EXAMPLE_POOL, formatFewShotForPrompt } from '../lib/llm/few-shot-examples';
import { FIXTURES, type FixtureInput } from './eval-llm-rules.fixtures';

/** 글자 bigram 집합 (한국어 간이 유사도용) */
function bigrams(s: string): Set<string> {
  const t = s.replace(/\s/g, '');
  const g = new Set<string>();
  for (let i = 0; i < t.length - 1; i++) g.add(t.slice(i, i + 2));
  return g;
}
function jaccard(a: Set<string>, b: Set<string>): number {
  const inter = [...a].filter((x) => b.has(x)).length;
  const uni = new Set([...a, ...b]).size;
  return uni ? inter / uni : 0;
}
/** RAG: 입력과 풀의 bigram 자카드 유사도 top-3 동적 선택 */
function ragRetrieve(userPrompt: string, k = 3) {
  const q = bigrams(userPrompt);
  return [...RAG_EXAMPLE_POOL]
    .map((ex) => ({ ex, s: jaccard(q, bigrams(ex.input)) }))
    .sort((a, b) => b.s - a.s)
    .slice(0, k)
    .map((x) => x.ex);
}

const __d = dirname(fileURLToPath(import.meta.url));
try {
  const envContent = readFileSync(resolve(__d, '..', '.env.local'), 'utf-8');
  for (const line of envContent.split('\n')) {
    const m = line.match(/^([A-Z0-9_]+)\s*=\s*(.*)$/);
    if (m && !process.env[m[1]]) process.env[m[1]] = m[2].replace(/^["']|["']$/g, '').trim();
  }
} catch { /* env from process */ }
if (!process.env.ANTHROPIC_API_KEY) { console.error('[ablation] ANTHROPIC_API_KEY 없음'); process.exit(1); }

const OUT = resolve(__d, 'eval-llm-ablation-results.csv');

type Mode = 'full' | 'zeroshot' | 'notool' | 'rag';
const MODES: Mode[] = ['full', 'zeroshot', 'notool', 'rag'];

/**
 * 의미 정확도(ground-truth) — 각 입력이 반드시 포함해야 하는 핵심 ruleId 집합.
 * recall = |출력 ∩ core| / |core| (의도한 핵심 룰을 빠뜨리지 않았는가).
 * fallback=true면 jumpNextSequence가 1개 이상 존재해야 의도(분기) 충족.
 * 도메인 합리적 기대값(저자 판단). 동의 가능한 대체 표현은 핵심 룰 위주로 관대히 채점.
 */
const GROUND_TRUTH: Record<number, { core: string[]; fallback?: boolean }> = {
  1:  { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL'] },
  2:  { core: ['DATA-EQUIP-001', 'SORT-EQUIP-LOAD'] },
  3:  { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-STATE'] },
  4:  { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-STATE'] },
  5:  { core: ['DATA-CARRIER-001', 'SORT-CARRIER-DUEDATE'] },
  6:  { core: ['DATA-EQUIP-001', 'SORT-EQUIP-CAPACITY'] },
  7:  { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-RECIPE', 'FILTER-EQUIP-AVAIL', 'SORT-EQUIP-LOAD'] },
  8:  { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-STATE', 'FILTER-CARRIER-PRIORITY', 'SORT-CARRIER-DUEDATE'] },
  9:  { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-TYPE', 'FILTER-EQUIP-AVAIL', 'FILTER-EQUIP-LOAD'] },
  10: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL', 'FILTER-EQUIP-LOAD', 'SORT-EQUIP-LOAD'] },
  11: { core: ['FILTER-EQUIP-RECIPE', 'SORT-CARRIER-DUEDATE'] },
  12: { core: ['DATA-CARRIER-001', 'SORT-CARRIER-PRIORITY'] },
  13: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL', 'SORT-EQUIP-LOAD'] },
  14: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-PRIORITY', 'SORT-CARRIER-DUEDATE'] },
  15: { core: ['DATA-CARRIER-001', 'SORT-CARRIER-PRIORITY'] },
  16: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-STATE', 'FILTER-EQUIP-AVAIL', 'SORT-EQUIP-CAPACITY'] },
  17: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-HEARTBEAT', 'FILTER-EQUIP-AVAIL', 'SORT-EQUIP-LOAD'] },
  18: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-TYPE', 'SORT-EQUIP-LOAD'] },
  19: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-STATE', 'SORT-CARRIER-PRIORITY', 'SORT-CARRIER-DUEDATE'] },
  20: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL', 'FILTER-EQUIP-RECIPE', 'SORT-EQUIP-CAPACITY', 'SORT-EQUIP-LOAD'] },
  21: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-STATE', 'SORT-EQUIP-LOAD'], fallback: true },
  22: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-PRIORITY', 'SORT-CARRIER-DUEDATE'], fallback: true },
  23: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL', 'SORT-EQUIP-LOAD'], fallback: true },
  24: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-LOAD'], fallback: true },
  25: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-STATE', 'FILTER-CARRIER-DUEDATE', 'SORT-CARRIER-DUEDATE'], fallback: true },
  // ── N 확장 (26~50) ──
  26: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-TYPE'] },
  27: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-LOAD'] },
  28: { core: ['DATA-CARRIER-001', 'SORT-CARRIER-PRIORITY'] },
  29: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-DUEDATE'] },
  30: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-STATE'] },
  31: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL', 'FILTER-EQUIP-RECIPE', 'SORT-EQUIP-CAPACITY'] },
  32: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-STATE', 'FILTER-CARRIER-DUEDATE', 'SORT-CARRIER-PRIORITY'] },
  33: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-STATE', 'FILTER-EQUIP-LOAD'] },
  34: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-HEARTBEAT', 'FILTER-EQUIP-AVAIL', 'SORT-EQUIP-LOAD'] },
  35: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-PRIORITY', 'SORT-CARRIER-DUEDATE'] },
  36: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-TYPE', 'FILTER-EQUIP-AVAIL', 'SORT-EQUIP-CAPACITY'] },
  37: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-DUEDATE', 'SORT-CARRIER-PRIORITY'] },
  38: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL', 'FILTER-EQUIP-LOAD', 'SORT-EQUIP-LOAD'] },
  39: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL', 'SORT-EQUIP-LOAD'] },
  40: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-STATE', 'SORT-EQUIP-CAPACITY'] },
  41: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-STATE', 'SORT-CARRIER-DUEDATE'] },
  42: { core: ['DATA-CARRIER-001', 'SORT-CARRIER-PRIORITY', 'SORT-CARRIER-DUEDATE'] },
  43: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-RECIPE', 'SORT-EQUIP-LOAD'] },
  44: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-AVAIL'], fallback: true },
  45: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-PRIORITY'], fallback: true },
  46: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-STATE'], fallback: true },
  47: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-LOAD', 'SORT-EQUIP-LOAD'], fallback: true },
  48: { core: ['DATA-CARRIER-001', 'FILTER-CARRIER-DUEDATE', 'SORT-CARRIER-DUEDATE'], fallback: true },
  49: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-RECIPE', 'FILTER-EQUIP-AVAIL'], fallback: true },
  50: { core: ['DATA-EQUIP-001', 'FILTER-EQUIP-HEARTBEAT'], fallback: true },
};

/** free-form 텍스트 응답에서 JSON 객체 추출 (코드펜스·잡텍스트 제거) */
function extractJson(text: string): unknown {
  let t = text.trim();
  // ```json ... ``` 코드펜스 제거
  const fence = t.match(/```(?:json)?\s*([\s\S]*?)```/);
  if (fence) t = fence[1].trim();
  // 첫 { 부터 마지막 } 까지
  const s = t.indexOf('{'), e = t.lastIndexOf('}');
  if (s >= 0 && e > s) t = t.slice(s, e + 1);
  return JSON.parse(t);
}

async function callMode(client: Anthropic, mode: Mode, userMessage: string, userPrompt: string): Promise<unknown> {
  let system: string;
  if (mode === 'rag') {
    // RAG: few-shot 없는 base + 동적 검색된 예시 top-3 주입
    system = buildSystemPrompt(false, true) + '\n\n## 관련 예시 (동적 검색)\n' + formatFewShotForPrompt(ragRetrieve(userPrompt));
  } else {
    system = buildSystemPrompt(mode !== 'zeroshot', mode !== 'notool');
  }
  if (mode === 'notool') {
    const resp = await client.messages.create({
      model: 'claude-sonnet-4-5', max_tokens: 2048, system,
      messages: [{ role: 'user', content: userMessage }],
    });
    const textBlock = resp.content.find((b) => b.type === 'text');
    if (!textBlock || textBlock.type !== 'text') throw new Error('no text response');
    return extractJson(textBlock.text);
  }
  const resp = await client.messages.create({
    model: 'claude-sonnet-4-5', max_tokens: 2048, system,
    tools: [GENERATE_RULES_TOOL],
    tool_choice: { type: 'tool', name: 'generate_rule_relations' },
    messages: [{ role: 'user', content: userMessage }],
  });
  const tb = resp.content.find((b) => b.type === 'tool_use');
  if (!tb || tb.type !== 'tool_use') throw new Error('no tool_use');
  return tb.input;
}

/** 일시적 한도(4xx/5xx) 자동 회복용 backoff 재시도 */
async function withRetry<T>(fn: () => Promise<T>, tries = 4): Promise<T> {
  for (let i = 0; i < tries; i++) {
    try { return await fn(); }
    catch (e) { if (i === tries - 1) throw e; await new Promise((r) => setTimeout(r, 3000 * Math.pow(2, i))); }
  }
  throw new Error('unreachable');
}

interface Row { mode: Mode; id: number; zod: boolean; valid: boolean; recall: number; jumpOk: boolean; ms: number; err: string }

async function runOne(client: Anthropic, mode: Mode, fx: FixtureInput): Promise<Row> {
  const validIds = new Set(fx.ruleDefs.map((d) => d.ruleId));
  const userMsg = buildUserMessage(fx.prompt, fx.ruleDefs as Parameters<typeof buildUserMessage>[1], fx.groupContext);
  const t0 = performance.now();
  let zod = false, valid = false, recall = 0, jumpOk = true, err = '';
  try {
    const raw = await withRetry(() => callMode(client, mode, userMsg, fx.prompt));
    const p = GeneratedRulesSchema.safeParse(raw);
    if (!p.success) { err = `zod:${p.error.issues[0]?.message ?? ''}`.slice(0, 60); }
    else {
      zod = true;
      const e = validateGeneratedRules(p.data, validIds);
      valid = e.length === 0;
      if (!valid) err = e[0]?.slice(0, 60) ?? '';
      // 의미 정확도: core recall + fallback jump 존재
      const gt = GROUND_TRUTH[fx.id];
      const outIds = new Set(p.data.sequences.map((s) => s.ruleId));
      const hit = gt.core.filter((c) => outIds.has(c)).length;
      recall = gt.core.length ? hit / gt.core.length : 1;
      if (gt.fallback) jumpOk = p.data.sequences.some((s) => s.jumpNextSequence != null);
    }
  } catch (e) { err = `err:${e instanceof Error ? e.message : String(e)}`.slice(0, 60); }
  return { mode, id: fx.id, zod, valid, recall, jumpOk, ms: performance.now() - t0, err };
}

async function main() {
  const client = new Anthropic({ apiKey: process.env.ANTHROPIC_API_KEY });
  writeFileSync(OUT, 'mode,id,category,zod,valid,recall,jumpOk,ms,err\n', 'utf-8');
  console.log(`\n🔬 Ablation 평가 — ${MODES.length}모드 × ${FIXTURES.length}입력 = ${MODES.length * FIXTURES.length}호출\n`);

  const all: Row[] = [];
  for (const mode of MODES) {
    process.stdout.write(`\n[${mode}]`);
    for (const fx of FIXTURES) {
      const r = await runOne(client, mode, fx);
      all.push(r);
      const cat = fx.category;
      appendFileSync(OUT, `${r.mode},${r.id},${cat},${r.zod ? 1 : 0},${r.valid ? 1 : 0},${r.recall.toFixed(3)},${r.jumpOk ? 1 : 0},${r.ms.toFixed(0)},"${r.err.replace(/"/g, "'")}"\n`);
      process.stdout.write(r.valid ? '✅' : r.zod ? '🟡' : '❌');
      await new Promise((res) => setTimeout(res, 350));
    }
  }

  console.log('\n\n' + '─'.repeat(72));
  console.log(`${'mode'.padEnd(10)} ${'Zod%'.padStart(7)} ${'Valid%'.padStart(7)} ${'Recall%'.padStart(8)} ${'JumpOK%'.padStart(8)} ${'avg s'.padStart(7)}`);
  console.log('─'.repeat(72));
  for (const mode of MODES) {
    const sub = all.filter((r) => r.mode === mode);
    const zodP = sub.filter((r) => r.zod).length / sub.length * 100;
    const valP = sub.filter((r) => r.valid).length / sub.length * 100;
    const recP = sub.reduce((s, r) => s + r.recall, 0) / sub.length * 100;
    const fb = sub.filter((r) => GROUND_TRUTH[r.id]?.fallback);
    const jumpP = fb.length ? fb.filter((r) => r.jumpOk).length / fb.length * 100 : 100;
    const avgS = sub.reduce((s, r) => s + r.ms, 0) / sub.length / 1000;
    console.log(`${mode.padEnd(10)} ${zodP.toFixed(1).padStart(7)} ${valP.toFixed(1).padStart(7)} ${recP.toFixed(1).padStart(8)} ${jumpP.toFixed(1).padStart(8)} ${avgS.toFixed(2).padStart(7)}`);
  }
  console.log('─'.repeat(72));
  console.log(`\n💾 ${OUT}\n`);
}
main().catch((e) => { console.error('[ablation] 치명:', e); process.exit(1); });
