// 브라우저 E2E: YAML 없이 입력 화면만으로 IP 담보 평가를 입력·확정·산정한다 (Phase C C2 완료 기준).
// 사용: TVE_E2E_URL=http://127.0.0.1:8765 node e2e/inputs.e2e.mjs   (시연 데이터가 있는 서버)
import { chromium } from 'playwright';
import assert from 'node:assert/strict';

const BASE = process.env.TVE_E2E_URL ?? 'http://127.0.0.1:8765';
const SHOTS = process.env.TVE_E2E_SHOTS;
const browser = await chromium.launch(
  process.env.TVE_CHROMIUM ? { executablePath: process.env.TVE_CHROMIUM } : {},
);
const page = await browser.newPage({ viewport: { width: 1280, height: 900 } });

async function save(section, fill) {
  const form = page.locator(`section#${section} form`);
  await fill(form);
  await form.locator('button').last().click();
  await page.waitForLoadState();
  const flash = await page.locator('.flash').first().textContent();
  assert.ok(!/숫자가 아닙니다|빠진 항목|빈 칸/.test(flash), `${section}: ${flash}`);
}
const radios = async (form, sheet, n, score) => {
  for (let i = 0; i < n; i++) await form.locator(`input[name="sheet.${sheet}.${i}"][value="${score}"]`).check();
};

await page.goto(`${BASE}/login`);
await page.fill('input[name=username]', 'evaluator');
await page.fill('input[name=password]', 'demo-password-1');
await page.click('button:has-text("로그인")');

// 새 프로젝트
await page.goto(`${BASE}/`);
await page.fill('input[name=name]', 'E2E 입력 화면 평가');
await page.selectOption('select[name=purpose]', 'ip_collateral');
await page.click('button:has-text("만들기")');
await page.waitForLoadState();
const pid = page.url().split('/projects/')[1].split(/[#?]/)[0];
await page.goto(`${BASE}/projects/${pid}/inputs`);

await save('basics', async (f) => {
  await f.locator('input[name="meta.name"]').fill('E2E 입력 화면 평가');
  await f.locator('input[name="meta.valuation_date"]').fill('2026-12-31');
});
await save('life', async (f) => {
  await f.locator('select[name="economic_life.method"]').selectOption('direct');
  await f.locator('select[name="economic_life.rounding"]').selectOption('round');
  await f.locator('input[name="economic_life.years"]').fill('5');
  await f.locator('input[name="economic_life.legal_remaining_years"]').fill('14');
});
await save('revenue', async (f) => {
  await f.locator('select[name="revenue.method"]').selectOption('explicit');
  await f.locator('input[name="revenue.base_year_revenue"]').fill('800');
  const cells = f.locator('input[name="revenue.values"]');
  const values = ['1,000', '1,200', '1,400', '1,500', '1,500'];
  for (let i = 0; i < values.length; i++) await cells.nth(i).fill(values[i]);
});
await save('operating', async (f) => {
  for (const [name, v] of [['cogs_ratio', '55'], ['sga_ratio', '20'], ['depreciation_ratio', '3'], ['capex_ratio', '3'], ['nwc_ratio', '10']])
    await f.locator(`input[name="operating.${name}"]`).first().fill(v);
});
// 방법을 고르면 관련 칸이 바로 보인다: 한 번에 저장
await save('tax', async (f) => {
  await f.locator('select[name="tax.method"]').selectOption('flat');
  await f.locator('input[name="tax.rate"]').fill('22');
});
await save('contribution', async (f) => {
  await f.locator('input[name="contribution.industry_factor.value"]').fill('50');
  await radios(f, 'strength', 20, 4);
  await f.locator('input[name="memo.strength.0"]').fill('저온 합성 공정');
  await f.locator('input[name="comp.0.name"]').fill('소재');
  await f.locator('input[name="comp.0.weight"]').fill('100');
  await f.locator('input[name="comp.0.el.0.name"]').fill('합성');
  await f.locator('input[name="comp.0.el.0.weight"]').fill('60');
  await f.locator('input[name="comp.0.el.0.target"]').check();
  await f.locator('input[name="comp.0.el.1.name"]').fill('정제');
  await f.locator('input[name="comp.0.el.1.weight"]').fill('40');
});
await save('discount', async (f) => {
  await f.locator('select[name="discount_rate.method"]').selectOption('wacc_buildup');
  const set = async (k, v) => f.locator(`input[name="discount_rate.buildup.${k}"]`).fill(v);
  await set('risk_free_rate', '3'); await set('beta', '1.1'); await set('market_risk_premium', '6');
  await set('size_premium', '2'); await set('base_cost_of_debt', '4.5'); await set('debt_ratio', '30');
  await set('marginal_tax_rate', '20.9');
  await f.locator('select[name="discount_rate.buildup.tech_risk_method"]').selectOption('scores');
  await f.locator('select[name="discount_rate.buildup.company_size"]').selectOption('small');
  await radios(f, 'risk', 10, 3);
});
await save('analysis', async (f) => {
  await f.locator('input[name="sensitivity"]').check();
  await f.locator('input[name="sc.0.name"]').fill('보수');
  await f.locator('input[name="sc.0.rate"]').fill('25');
});

// 저장에 실패해도 방금 넣은 값은 화면에 남고, 다른 섹션의 저장하지 않은 값은 묻고 버린다 (Phase V)
{
  const form = page.locator('section#analysis form');
  const button = form.locator('button').last();
  await form.locator('input[name="sc.1.rate"]').fill('31.5');
  await form.locator('input[name="sc.1.description"]').fill('이름을 빠뜨린 시나리오');
  await button.click();
  await page.waitForSelector('text=저장하지 못했습니다');
  assert.equal(await form.locator('input[name="sc.1.rate"]').inputValue(), '31.5');
  assert.equal(await form.locator('input[name="sc.1.description"]').inputValue(), '이름을 빠뜨린 시나리오');
  assert.equal(await form.locator('input[name="sc.0.name"]').inputValue(), '보수');
  assert.ok(await form.locator('input[name="sensitivity"]').isChecked());
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/e2e-restore.png`, fullPage: false });

  await form.locator('input[name="sc.1.name"]').fill('비관');
  const base = page.locator('input[name="revenue.base_year_revenue"]');
  await base.fill('999');
  const asked = [];
  page.once('dialog', async (d) => { asked.push(d.message()); await d.dismiss(); });
  await button.click();
  assert.match(asked[0], /저장하지 않은 내용/);
  assert.equal(await base.inputValue(), '999'); // 취소하면 화면에 그대로 남는다
  page.once('dialog', async (d) => { asked.push(d.message()); await d.accept(); });
  await button.click();
  await page.waitForSelector('.flash:has-text("저장했습니다")');
  assert.equal(asked.length, 2);
  assert.equal(await base.inputValue(), '800');
  assert.equal(await page.locator('input[name="sc.1.rate"]').inputValue(), '31.5');
}

// 미리 계산이 보여야 한다
const preview = await page.locator('nav.side').textContent();
assert.ok(preview.includes('기술가치(기술요소법)'), '미리 계산 없음: 입력 미완성');
if (SHOTS) await page.screenshot({ path: `${SHOTS}/e2e-inputs.png`, fullPage: false });

// 확정 → 산정
await page.goto(`${BASE}/projects/${pid}`);
await page.click('button:has-text("파라미터 확정")');
await page.waitForLoadState();
await page.click('button:has-text("가치 산정 실행")');
await page.waitForLoadState();
const flash = await page.locator('.flash').first().textContent();
assert.match(flash, /기술가치 [\d,.]+백만원/);
console.log(`E2E 통과: ${flash.trim()} (${pid})`);
await browser.close();
