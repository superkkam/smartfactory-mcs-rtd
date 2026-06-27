/**
 * LLM 생성 룰 추출 — 50개 fixture를 프로덕션 구성(full)으로 통과시켜
 * 생성된 룰 시퀀스(ruleId 배열)를 JSON으로 저장한다.
 * 이 출력은 ai-engine 디스패칭 시뮬레이터가 "실제 LLM 생성 룰 → 운영 KPI"를
 * 측정하는 데 사용된다(생성→운영효과 1:1 연결).
 *
 * 실행: cd apps/rtd && npx tsx scripts/gen-llm-rules.ts
 */
import { readFileSync, writeFileSync } from 'fs';
import { resolve, dirname } from 'path';
import { fileURLToPath } from 'url';
import Anthropic from '@anthropic-ai/sdk';
import { buildUserMessage, buildSystemPrompt } from '../lib/llm/prompt-builder';
import { GENERATE_RULES_TOOL, GeneratedRulesSchema } from '../lib/llm/rule-schema';
import { FIXTURES } from './eval-llm-rules.fixtures';

const __d = dirname(fileURLToPath(import.meta.url));
for (const line of readFileSync(resolve(__d, '..', '.env.local'), 'utf-8').split('\n')) {
  const m = line.match(/^([A-Z0-9_]+)\s*=\s*(.*)$/);
  if (m && !process.env[m[1]]) process.env[m[1]] = m[2].replace(/^["']|["']$/g, '').trim();
}
const client = new Anthropic({ apiKey: process.env.ANTHROPIC_API_KEY });

async function withRetry<T>(fn: () => Promise<T>, tries = 4): Promise<T> {
  for (let i = 0; i < tries; i++) {
    try { return await fn(); }
    catch (e) { if (i === tries - 1) throw e; await new Promise((r) => setTimeout(r, 3000 * 2 ** i)); }
  }
  throw new Error('unreachable');
}

async function genOne(fx: typeof FIXTURES[number]): Promise<string[]> {
  const um = buildUserMessage(fx.prompt, fx.ruleDefs as Parameters<typeof buildUserMessage>[1], fx.groupContext);
  const resp = await client.messages.create({
    model: 'claude-sonnet-4-5', max_tokens: 2048, system: buildSystemPrompt(true, true),
    tools: [GENERATE_RULES_TOOL], tool_choice: { type: 'tool', name: 'generate_rule_relations' },
    messages: [{ role: 'user', content: um }],
  });
  const tb = resp.content.find((b) => b.type === 'tool_use');
  if (!tb || tb.type !== 'tool_use') throw new Error('no tool_use');
  const p = GeneratedRulesSchema.parse(tb.input);
  return p.sequences.map((s) => s.ruleId);
}

async function main() {
  const out: Array<{ id: number; category: string; prompt: string; ruleIds: string[] }> = [];
  for (const fx of FIXTURES) {
    const ruleIds = await withRetry(() => genOne(fx));
    out.push({ id: fx.id, category: fx.category, prompt: fx.prompt, ruleIds });
    process.stdout.write(`[${fx.id}] ${ruleIds.join('>')}\n`);
    await new Promise((r) => setTimeout(r, 300));
  }
  const dst = resolve(__d, 'llm-generated-rules.json');
  writeFileSync(dst, JSON.stringify(out, null, 2));
  console.log(`\n💾 ${out.length}개 룰 저장: ${dst}`);
}
main().catch((e) => { console.error(e); process.exit(1); });
