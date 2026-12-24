// 브라우저 E2E: 저장에 실패하거나, 다른 폼을 저장하거나, 로그인이 끊겨도 적은 내용이 남는다 (Phase W).
// 사용: TVE_E2E_URL=http://127.0.0.1:8765 node e2e/forms.e2e.mjs   (시연 데이터가 있는 서버)
import { chromium } from 'playwright';
import assert from 'node:assert/strict';

const BASE = process.env.TVE_E2E_URL ?? 'http://127.0.0.1:8765';
const SHOTS = process.env.TVE_E2E_SHOTS;
const PASSWORD = 'demo-password-1';

const browser = await chromium.launch(
  process.env.TVE_CHROMIUM ? { executablePath: process.env.TVE_CHROMIUM } : {},
);
const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });

async function login(page) {
  await page.goto(`${BASE}/login`);
  await page.fill('input[name=username]', 'evaluator');
  await page.fill('input[name=password]', PASSWORD);
  await page.click('button:has-text("로그인")');
  await page.waitForURL(`${BASE}/`);
}

const page = await context.newPage();
page.on('pageerror', (e) => { throw new Error(`화면 스크립트 오류: ${e.message}`); });
await login(page);
await page.fill('input[name=name]', '폼 값 보존');
await page.fill('input[name=valuation_date]', '2026-12-31');
await page.click('button:has-text("만들기")');
await page.waitForURL(/\/projects\/prj_/);
const project = page.url();

const engagement = page.locator('form[action$="/engagement"]');
const terms = page.locator('form[action$="/terms"]');
const limits = Array.from({ length: 21 }, (_, i) => `제한조건 ${i + 1}`).join('\n');

// 1. 저장 실패: 적은 글이 남고, 새로 고침은 저장을 다시 보내지 않는다
await engagement.locator('[name=client]').fill('주식회사 가상기술');
await engagement.locator('[name=limitations]').fill(limits);
await engagement.locator('button').click();
await page.waitForSelector('text=저장하지 못했습니다');
assert.equal(await engagement.locator('[name=client]').inputValue(), '주식회사 가상기술');
assert.equal(await engagement.locator('[name=limitations]').inputValue(), limits);
assert.ok(await engagement.isVisible());
assert.equal(page.url(), project);
if (SHOTS) await page.screenshot({ path: `${SHOTS}/e2e-forms-failed.png` });

// 2. 다른 폼을 저장하면 저장하지 않은 폼 이름을 보이고 묻는다
const asked = [];
page.once('dialog', async (d) => { asked.push(d.message()); await d.dismiss(); });
await terms.locator('textarea').fill('가상기술');
await terms.locator('button').click();
assert.match(asked[0] ?? '', /저장하지 않은 내용이 있습니다: .*기본사항/);
assert.equal(await engagement.locator('[name=client]').inputValue(), '주식회사 가상기술');
await terms.locator('textarea').fill('');

// 3. 화면을 연 지 오래됐고 로그인이 끊겼으면 보내지 않고 알린다. 다시 로그인하면 그대로 저장된다
await engagement.locator('[name=limitations]').fill('제한조건 하나');
await page.evaluate(() => { const now = Date.now; Date.now = () => now() + 11 * 60 * 1000; });
await context.clearCookies();
const [alert] = await Promise.all([
  page.waitForEvent('dialog').then(async (d) => { const m = d.message(); await d.accept(); return m; }),
  engagement.locator('button').click(),
]);
assert.match(alert, /로그인이 끊겨 저장하지 않았습니다/);
assert.equal(await engagement.locator('[name=client]').inputValue(), '주식회사 가상기술');
const other = await context.newPage();
await login(other);
await other.close();
await engagement.locator('button').click();
await page.waitForSelector('.flash:has-text("평가 기본사항을 저장했습니다")');
assert.equal(await engagement.locator('[name=client]').inputValue(), '주식회사 가상기술');
assert.equal(await engagement.locator('[name=limitations]').inputValue(), '제한조건 하나');

// 4. YAML 형식 오류도 고치던 글을 지우지 않는다
const yaml = page.locator('form[action$="/input"]');
await page.locator('details:has(textarea[name=input_yaml]) summary').click();
await yaml.locator('textarea').fill('meta: [닫지 않음');
await yaml.locator('button').click();
await page.waitForSelector('text=YAML 형식 오류');
assert.equal(await yaml.locator('textarea').inputValue(), 'meta: [닫지 않음');
assert.ok(await yaml.locator('textarea').isVisible());

// 5. 저장한 뒤에는 묻지 않고 떠난다
await page.reload();
page.on('dialog', () => { throw new Error('바꾼 것이 없는데 물었습니다'); });
await page.click('a:has-text("과거 평가 검색")');
await page.waitForURL(`${BASE}/archive`);

// 6. 근거를 더해 저장한 뒤 뒤로 가도 고른 근거가 그대로 보이고, 글만 고쳐 저장해도 빠지지 않는다
await page.goto(`${BASE}/`);
const link = page.locator('a:has-text("예시: 가상 소재 기술 IP 담보 평가")').first();
const demo = BASE + (await link.getAttribute('href')).match(/\/projects\/[^/#?]+/)[0];
await page.goto(demo);
await page.click('a:has-text("기술설명서.docx")');
for (let i = 0; i < 3; i += 1) {
  const line = page.locator('details.cite').nth(i);
  await line.locator('summary').click();
  await line.locator('button').click();
  await page.waitForFunction((n) => document.querySelectorAll('.block .chip').length === n, i + 1);
}
await page.goto(`${demo}/report`);
const rights = page.locator('section.card#rights');
const adding = rights.locator('form[action$="/sentences"]');
await rights.locator('summary:has-text("평가자 문장 추가")').click();
await adding.locator('textarea').fill('근거를 고르는 문장이다.');
await adding.locator('input[name=evidence]').nth(0).check();
await adding.locator('button').click();
await page.waitForSelector('.sentence:has-text("근거를 고르는 문장이다.")');

const written = rights.locator('.sentence').last();
const editing = written.locator('form:has(textarea)');
const picked = () => editing.locator('input[name=evidence]:checked')
  .evaluateAll((els) => els.map((el) => el.value).sort());
async function open() {
  if (!(await editing.isVisible())) await written.locator('summary:has-text("수정")').click();
  await editing.locator('input[name=evidence]').nth(2).waitFor();
}
await page.goto(`${demo}/report`);
await open();
await editing.locator('input[name=evidence]').nth(2).check(); // 바로 다음 것이 아닌 근거
const chosen = await picked();
assert.equal(chosen.length, 2);
await editing.locator('button').click();
await page.waitForURL(/\/report#/);
await page.goBack();
await open();
assert.deepEqual(await picked(), chosen, '뒤로 간 화면에서 고른 근거가 달라짐');
await editing.locator('textarea').fill('글만 고친 문장이다.');
await editing.locator('button').click();
await page.waitForSelector('.sentence:has-text("글만 고친 문장이다.")');
await open();
assert.deepEqual(await picked(), chosen, '글만 고쳤는데 근거가 빠짐');

await browser.close();
console.log('폼 값 보존 E2E 통과');
