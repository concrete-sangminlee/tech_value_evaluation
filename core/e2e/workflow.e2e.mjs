// 브라우저 E2E: 세 평가 목적 각각 입력 → 확정 → 산정 → 보고서 → 검토 → 승인 → 발행 → 개정판 (Phase E3 완료 기준).
// 평가자·검토자·승인자를 각자 브라우저 창으로 띄워 직무 분리 흐름 그대로 진행한다.
// 사용: TVE_E2E_URL=http://127.0.0.1:8765 node e2e/workflow.e2e.mjs   (시연 데이터가 있는 서버)
import { chromium } from 'playwright';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const BASE = process.env.TVE_E2E_URL ?? 'http://127.0.0.1:8765';
const EXAMPLES = new URL('../../engine/examples/', import.meta.url);
const PASSWORD = 'demo-password-1';
const CASES = [
  ['ip_collateral', 'ip_collateral_example.yaml'],
  ['tech_transfer', 'tech_transfer_example.yaml'],
  ['in_kind_contribution', 'in_kind_example.yaml'],
];

const browser = await chromium.launch(
  process.env.TVE_CHROMIUM ? { executablePath: process.env.TVE_CHROMIUM } : {},
);

async function login(username) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  page.on('pageerror', (e) => { throw new Error(`${username} 화면 스크립트 오류: ${e.message}`); });
  await page.goto(`${BASE}/login`);
  await page.fill('input[name=username]', username);
  await page.fill('input[name=password]', PASSWORD);
  await page.click('button:has-text("로그인")');
  await page.waitForLoadState();
  return page;
}

async function click(page, label, expect) {
  await page.click(`button:has-text("${label}")`);
  await page.waitForLoadState();
  const flashes = await page.locator('.flash').allTextContents();
  const text = flashes.join(' / ');
  if (expect) assert.match(text, expect, `${label}: ${text}`);
  return text;
}

const evaluator = await login('evaluator');
const reviewer = await login('reviewer');
const approver = await login('approver');

// 입력 화면: 평가방법을 켜면 저장 없이 관련 칸이 바로 보인다 (static/inputs.js)
await evaluator.goto(`${BASE}/`);
await evaluator.fill('input[name=name]', 'E2E 표시 규칙');
await evaluator.selectOption('select[name=purpose]', 'ip_collateral');
await click(evaluator, '만들기');
const probe = evaluator.url().split('/projects/')[1].split(/[#?]/)[0];
await evaluator.goto(`${BASE}/projects/${probe}/inputs`);
const q1 = evaluator.locator('section#royalty input[name="royalty.base_rate.industry.q1"]');
assert.equal(await q1.isVisible(), false, '꺼진 로열티공제법 칸이 보임');
await evaluator.locator('section#royalty input[name="royalty"]').check();
assert.equal(await q1.isVisible(), true, '로열티공제법을 켜도 칸이 보이지 않음');
await evaluator.locator('section#royalty select[name="royalty.base_rate.method"]').selectOption('rule_of_thumb');
assert.equal(await q1.isVisible(), false, '방법을 바꿔도 업종 통계 칸이 남음');

for (const [purpose, file] of CASES) {
  const yaml = readFileSync(new URL(file, EXAMPLES), 'utf-8');

  // 평가자: 프로젝트 → 입력(YAML) → 확정 → 산정 → 보고서 초안
  await evaluator.goto(`${BASE}/`);
  await evaluator.fill('input[name=name]', `E2E ${purpose}`);
  await evaluator.selectOption('select[name=purpose]', purpose);
  await click(evaluator, '만들기');
  const pid = evaluator.url().split('/projects/')[1].split(/[#?]/)[0];
  // 평가 기본사항 (보고서 필수 기재사항, 운영지침 제71조)
  const eng = evaluator.locator('section#engagement');
  await eng.locator('input[name=client]').fill('가상 의뢰기업 (E2E)');
  await eng.locator('textarea[name=scope]').fill('가상 특허 제10-0000000호와 관련 노하우');
  await eng.locator('textarea[name=method_rationale]').fill('거래사례가 부족하여 수익접근법을 주된 방법으로 적용함');
  await eng.locator('button').click();
  await evaluator.waitForLoadState();
  assert.equal(await evaluator.locator('section#engagement input[name=client]').inputValue(), '가상 의뢰기업 (E2E)');
  await evaluator.locator('details:has(textarea[name=input_yaml]) summary').click();
  await evaluator.fill('textarea[name=input_yaml]', yaml);
  await evaluator.locator('form[action$="/input"] button').click();
  await evaluator.waitForLoadState();
  await click(evaluator, '파라미터 확정');
  await click(evaluator, '가치 산정 실행', /(최종 평가액 \((가중평균|방법 채택|평가자 결정)\)|기술가치) [\d,.]+/);
  await click(evaluator, '보고서 초안 만들기');

  // 평가자: 빈 서술 섹션을 채우고 평가자 확인이 필요한 섹션을 승인한다
  await evaluator.goto(`${BASE}/projects/${pid}/report`);
  const ids = await evaluator.locator('main section.card[id]').evaluateAll((els) => els.map((e) => e.id));
  for (const id of ids) {
    const section = evaluator.locator(`section.card#${id}`);
    if ((await section.locator('form[action$="/sentences"]').count()) === 0) continue;
    if ((await section.locator('.sentence').count()) === 0) {
      await section.locator('details summary:has-text("평가자 문장 추가")').click();
      await section.locator('form[action$="/sentences"] textarea').fill('평가자가 자료를 검토하여 작성한 문장이다.');
      await section.locator('form[action$="/sentences"] button').click();
      await evaluator.waitForLoadState();
    }
    const approve = evaluator.locator(`section.card#${id} button:has-text("이 섹션 승인")`);
    if (await approve.count()) {
      await approve.click();
      await evaluator.waitForLoadState();
    }
  }
  const general = await evaluator.locator('section.card#overview table').first().textContent();
  assert.match(general, /가상 의뢰기업 \(E2E\)/, `${purpose} 일반사항 표: ${general}`);
  const qa = await evaluator.locator('section.card h2:has-text("QA 결과")').textContent();
  assert.match(qa, /오류 0/, `${purpose} 보고서 QA: ${qa}`);

  // 검토자 → 승인자 → 발행
  await reviewer.goto(`${BASE}/projects/${pid}`);
  // 내부 품질관리 점검표 (실무가이드 <표 8>): 빈 채로는 통과되지 않고, 모두 적합이면 통과
  await click(reviewer, '검토 승인 (검토자)', /점검표/);
  await reviewer.goto(`${BASE}/projects/${pid}`);  // 앞의 알림을 지운다
  for (const radio of await reviewer.locator('form#quality input[type=radio][value=ok]').all()) {
    await radio.check();
  }
  // 의견·반려 사유를 쓰다 Enter를 눌러도 승인되거나 반려되지 않는다
  for (const name of ['comment', 'n.A1']) {
    const box = reviewer.locator(`form#quality input[name="${name}"]`);
    if (!(await box.count())) continue;
    await box.fill('시장점유율 근거를 보완해 주세요');
    await box.press('Enter');
    await reviewer.waitForTimeout(300);
    assert.equal(await box.inputValue(), '시장점유율 근거를 보완해 주세요', 'Enter로 폼이 보내짐');
    assert.equal(await reviewer.locator('.flash').count(), 0, 'Enter로 결재가 처리됨');
    await box.fill('');
  }
  await click(reviewer, '검토 승인 (검토자)', /검토를 승인했습니다/);
  await approver.goto(`${BASE}/projects/${pid}`);
  await click(approver, '최종 승인 (승인자)');
  // 발행은 되돌릴 수 없으므로 확인 화면을 거친다
  await approver.click('a:has-text("발행 (승인자)")');
  await approver.waitForLoadState();
  assert.match(await approver.locator('#issue').textContent(), /발행하면 이 평가는 잠깁니다/);
  await approver.check('input[name=agree]');
  await click(approver, '공식 보고서 발행', /발행했습니다/);
  const docx = await approver.request.get(`${BASE}/projects/${pid}/report.docx`);
  assert.equal(docx.status(), 200, `${purpose} DOCX 내려받기`);

  // 평가자: 개정판
  await evaluator.goto(`${BASE}/projects/${pid}`);
  await evaluator.fill('input[name=reason]', 'E2E 개정');
  await click(evaluator, '개정판 만들기');
  const title = await evaluator.locator('h1').first().textContent();
  assert.match(title, /개정 2/, `${purpose} 개정판: ${title}`);
  console.log(`E2E ${purpose}: 발행·개정 통과 (${pid})`);
}

await browser.close();
