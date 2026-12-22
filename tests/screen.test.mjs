// index.html 을 jsdom 에서 열고 가짜 백엔드(fetch)로 화면 동작을 본다.
import test, { afterEach } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { JSDOM } from 'jsdom';

const FILE = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'mini-app', 'index.html');
const HTML = fs.readFileSync(FILE, 'utf8');
const XSS = '<img src=x onerror="window.hacked=1">';

const opened = [];
// 실패해도 타이머가 남지 않게 시험마다 창을 닫는다. 가던 요청이 끝난 뒤에 닫는다
afterEach(async () => { await sleep(40); while (opened.length) opened.pop().window.close(); });

const sleep = ms => new Promise(r => setTimeout(r, ms));
async function until(fn, ms = 1500) {
  const end = Date.now() + ms;
  for (;;) {
    let v; try { v = fn(); } catch { v = false; }
    if (v) return v;
    if (Date.now() > end) throw new Error('기다리던 상태가 오지 않았다: ' + fn);
    await sleep(5);
  }
}

// routes: 'GET api/state' -> [status, json] | (body) => [status, json] | 'fail'
function open(routes) {
  const calls = [];
  const dom = new JSDOM(HTML, {
    runScripts: 'dangerously', url: 'https://mini.example/app/index.html', pretendToBeVisual: true,
    beforeParse(w) {
      w.fetch = async (p, opt = {}) => {
        const key = (opt.method || 'GET') + ' ' + p;
        calls.push({ key, body: opt.body ? JSON.parse(opt.body) : null, headers: opt.headers || {} });
        let r = routes[key];
        if (typeof r === 'function') r = r(opt.body ? JSON.parse(opt.body) : null);
        if (r === undefined) r = [404, { error: { code: 'not_found', message: '지금은 볼 수 없는 회원이에요.' } }];
        if (r === 'fail') throw new TypeError('Failed to fetch');
        if (r === 'html') return { status: 200, ok: true, json: async () => { throw new SyntaxError('x'); } };
        return { status: r[0], ok: r[0] >= 200 && r[0] < 300, json: async () => JSON.parse(JSON.stringify(r[1])) };
      };
    },
  });
  opened.push(dom);
  const d = dom.window.document;
  const api = {
    dom, d, calls, routes,
    $: sel => d.querySelector(sel),
    $$: sel => [...d.querySelectorAll(sel)],
    visible: () => [...d.querySelectorAll('main > section')].filter(s => !s.hidden).map(s => s.id),
    count: key => calls.filter(c => c.key === key).length,
    click: el => el.dispatchEvent(new dom.window.MouseEvent('click', { bubbles: true })),
    text: sel => d.querySelector(sel).textContent,
    close: () => {},   // afterEach 가 닫는다
  };
  return api;
}

const ACTIVE = [200, { owner: true, connected: true, reachable: true, status: 'active', next_step: 'none', inbox_new: 1 }];
const card = (n, over = {}) => ({ recommendation_id: 'r' + n, number: n, nickname: '별명' + n, age: 30 + n, region: '서울 마포구', height_cm: 170 + n, hobbies: ['등산'], photo: 'k' + n, reasons: [], ...over });
const PEOPLE = [200, {
  daily: card(0, { recommendation_id: 'd1', number: undefined, nickname: '주말장보기', reasons: ['주말마다 장을 봐요.'] }),
  people: [card(3, { reasons: ['매주 산에 가요.'] }), card(4, { nickname: XSS, reasons: [XSS] }), card(1, { my_like: 'pending' }), card(2)],
  picked: 2,
}];
const DETAIL = [200, { ...card(3), photos: ['p1', 'p2', 'p3'], intro: XSS + ' 소개글', answers: [{ question: '주말엔?', answer: XSS }], reasons: ['첫째 이유', XSS] }];
const LIKE = { id: 'i1', like_id: 'l1', is_new: true, nickname: '필름한롤', age: 33, region: '서울 마포구', height_cm: 177, hobbies: ['필름 사진', '서점'], intro: '주말엔 필름 카메라 들고 동네를 걷습니다.', answers: [], photos: ['a1', 'a2', 'a3'] };
const MATCH = { nickname: '필름한롤', phone: '010-0000-7715', matched_at: '2026-12-18T10:00:00+09:00', age: 33, region: '서울 마포구', height_cm: 177, hobbies: [], intro: '소개', answers: [], photos: ['m1'] };
const PHOTO = [200, { type: 'image/jpeg', data: '/9j/AAAA' }];

function base(extra = {}) {
  return { 'GET api/state': ACTIVE, 'GET api/people': PEOPLE, 'GET api/people/r3': DETAIL,
    'GET api/inbox': [200, { new_count: 1, new_ids: ['i1'], likes: [LIKE], matches: [] }],
    'POST api/inbox/i1/shown': [200, { shown: true }], ...extra };
}

// ---------------------------------------------------------------- 파일 검사

test('스크립트 문법이 맞고 한 파일에 다 들어 있다', () => {
  const scripts = [...HTML.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length, 1);
  assert.equal(scripts[0][1].trim(), '');           // src 없음
  new vm.Script(scripts[0][2], { filename: 'index.html' });
  assert.equal(/<link\b/i.test(HTML), false);
  assert.equal(/@import|url\(/i.test(HTML), false);
});

test('쓰지 않기로 한 것이 없다', () => {
  for (const bad of ['confirm(', 'alert(', 'prompt(', 'localStorage', 'sessionStorage', 'indexedDB', 'document.cookie', 'clipboard', 'execCommand',
    'innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'eval(', 'new Function', 'http://', 'https://', '//cdn', 'XMLHttpRequest', 'WebSocket', 'sendBeacon', 'window.open', 'location.href']) {
    assert.equal(HTML.includes(bad), false, bad + ' 가 들어 있다');
  }
});

test('화면은 자기 백엔드의 api/ 경로만 부른다', () => {
  const paths = [...HTML.matchAll(/api\(\s*'(?:GET|POST)'\s*,\s*'([^']+)'/g)].map(m => m[1]);
  assert.ok(paths.length >= 8);
  for (const p of paths) assert.match(p, /^api\/[a-z/]+$/);
});

test('채팅으로 보내는 문장은 HTML 에 고정돼 있고 문서의 문장과 같다', () => {
  const said = [...HTML.matchAll(/href="prompt:([^"]*)"/g)].map(m => m[1]);
  const allowed = ['에소에 가입하고 이 미니앱에 연결해 줘', '에소 가입 이어서 해 줘', '에소에서 조건 바꿔서 찾아줘', '에소 내 프로필 고칠래', '에소 사진 바꿀래',
    '에소 신고, 차단, 탈퇴할래', '에소에서 연결된 분에게 보낼 첫 인사 써줘', '에소 들어가서 이거 시작해줘 aeso-eta.vercel.app/start'];
  assert.deepEqual([...new Set(said)].sort(), [...allowed].sort());
  const script = HTML.match(/<script>([\s\S]*)<\/script>/)[1];
  assert.equal(script.includes('prompt:'), false);   // 스크립트가 문장 링크를 만들지 않는다
  assert.equal(/\.href\s*=|setAttribute\(\s*'href'/.test(script), false);
});

// ---------------------------------------------------------------- 신뢰, 연결

test('신뢰 전: 첫 요청이 실패하면 안내를 띄우고 2.5초마다 다시 요청한다', async () => {
  const a = open({ 'GET api/state': 'fail' });
  assert.deepEqual(a.visible(), ['s-load']);                    // 빈 화면이 아니다
  assert.ok(a.text('#s-load').trim().length > 0);
  await until(() => a.visible()[0] === 's-trust');
  assert.match(a.text('#s-trust'), /처음 한 번만 신뢰해 주세요/);
  assert.match(a.text('#s-trust'), /이 미니 앱 신뢰/);
  assert.equal(a.count('GET api/state'), 1);
  await sleep(2300);
  assert.equal(a.count('GET api/state'), 1);
  await sleep(400);
  assert.equal(a.count('GET api/state'), 2);
  a.click(a.$('#trust-btn'));
  await until(() => a.text('#cp') === '아직 신뢰하지 않았어요. ⋯ 메뉴를 확인해 주세요.');
  a.routes['GET api/state'] = [200, { owner: true, connected: false }];   // 신뢰함
  await until(() => a.visible()[0] === 's-connect', 3200);
  assert.match(a.text('#s-connect'), /에소 계정을 연결해 주세요/);
  assert.equal(a.$('#s-connect a').getAttribute('href'), 'prompt:에소에 가입하고 이 미니앱에 연결해 줘');
  assert.equal(a.text('#s-connect a'), '피클에게 연결 부탁하기');
  a.routes['GET api/state'] = ACTIVE;                                      // 피클이 연결함
  await until(() => a.visible()[0] === 's-home', 3200);
  assert.equal(a.$('#tabs').hidden, false);
  a.close();
});

test('신뢰 전: 백엔드가 아닌 답(HTML, 다른 403)도 신뢰 안내로 본다', async () => {
  for (const r of ['html', [403, { message: 'not trusted' }], [500, {}], [200, { app: 'eso' }]]) {
    const a = open({ 'GET api/state': r });
    await until(() => a.visible()[0] === 's-trust');
    a.close();
  }
});

test('공유받은 사람: 안내만 보이고 다른 요청을 하지 않는다', async () => {
  const a = open(base({ 'GET api/state': [403, { owner: false, error: { code: 'shared', message: '이 미니앱은 함께 쓸 수 없어요' } }] }));
  await until(() => a.visible()[0] === 's-shared');
  assert.match(a.text('#s-shared'), /이 미니앱은 함께 쓸 수 없어요/);
  assert.equal(a.$('#tabs').hidden, true);
  await sleep(2700);
  assert.deepEqual(a.calls.map(c => c.key), ['GET api/state']);
  a.close();
});

test('가입을 마치지 않음, 멈춤, 서버에 연결되지 않음', async () => {
  let a = open({ 'GET api/state': [200, { owner: true, connected: true, reachable: true, status: 'joining', next_step: 'photos', inbox_new: 0 }] });
  await until(() => a.visible()[0] === 's-join');
  assert.match(a.text('#s-join'), /가입을 먼저 마쳐 주세요/);
  assert.equal(a.text('#s-join a'), '피클에게 이어서 부탁하기');
  assert.equal(a.$('#s-join a').getAttribute('href'), 'prompt:에소 가입 이어서 해 줘');
  a.close();
  a = open({ 'GET api/state': [200, { owner: true, connected: true, reachable: true, status: 'paused', next_step: 'none', inbox_new: 0 }] });
  await until(() => a.visible()[0] === 's-paused');
  a.close();
  a = open(base({ 'GET api/state': [200, { owner: true, connected: true, reachable: false }] }));
  await until(() => a.visible()[0] === 's-down');
  assert.match(a.text('#s-down'), /에소에 연결하지 못했어요/);
  assert.equal(a.text('#retry-btn'), '다시 해 보기');
  a.routes['GET api/state'] = ACTIVE;
  a.click(a.$('#retry-btn'));
  await until(() => a.visible()[0] === 's-home');
  a.close();
});

test('연결이 끊기면 연결 전 화면으로 돌아간다', async () => {
  const a = open(base());
  await until(() => a.$$('#home-grid .pc').length === 4);
  a.routes['GET api/inbox'] = [401, { error: { code: 'unauthorized', message: '에소 연결이 끊겼어요. 다시 연결해 주세요.' } }];
  a.routes['GET api/state'] = [200, { owner: true, connected: false }];
  a.click(a.$('[data-tab=inbox]'));
  await until(() => a.visible()[0] === 's-connect');
  a.close();
});

// ---------------------------------------------------------------- 추천

test('추천 카드: 오늘의 추천, 순서, 번호, 이유, 상대 글은 글자로만', async () => {
  const a = open(base({ 'GET api/photo/k3': PHOTO }));
  await until(() => a.$$('#home-grid .pc').length === 4);
  assert.equal(a.text('#home-daily h2'), '오늘의 추천');
  assert.equal(a.text('.today b'), '주말장보기');
  assert.equal(a.text('.today span'), '30살 · 170cm · 서울 마포구');
  assert.equal(a.text('.today em'), '주말마다 장을 봐요.');
  assert.equal(a.text('#home-picked'), '피클이 먼저 권한 두 분이 위에 있어요.');
  const cards = a.$$('#home-grid .pc');
  assert.deepEqual(cards.map(c => c.querySelector('u').textContent), ['3', '4', '1', '2']);
  assert.equal(cards[0].querySelector('span').textContent, '33살 · 173cm · 서울');
  assert.equal(cards[0].querySelector('em').textContent, '매주 산에 가요.');
  assert.equal(cards[1].querySelector('b').textContent, XSS);
  assert.equal(cards[1].querySelector('em').textContent, XSS);
  assert.equal(cards[2].querySelector('em').textContent, '답을 기다리고 있어요.');
  assert.equal(cards[3].querySelector('em'), null);
  assert.equal(a.$$('img[src="x"]').length, 0);
  assert.equal(a.dom.window.hacked, undefined);
  assert.equal(a.$('#home-change').hidden, false);
  assert.equal(a.$('#home-empty').hidden, true);
  await until(() => (cards[0].querySelector('img').getAttribute('src') || '').startsWith('data:image/jpeg;base64,'));
  assert.equal(a.dom.window.localStorage.length, 0);
  assert.equal(a.dom.window.sessionStorage.length, 0);
  a.close();
});

test('처음 열 때: 상태 확인에 실려 온 추천 목록을 쓰고 목록을 따로 부르지 않는다', async () => {
  const a = open(base({ 'GET api/state': [200, { ...ACTIVE[1], people: PEOPLE[1] }], 'GET api/people': [500, {}] }));
  await until(() => a.$$('#home-grid .pc').length === 4);
  assert.equal(a.count('GET api/people'), 0);
  // 다른 탭에 다녀오면 새로 받는다(실려 온 목록은 한 번만 쓴다)
  a.routes['GET api/people'] = PEOPLE;
  a.click(a.$('#tabs [data-tab="inbox"]'));
  await until(() => a.visible()[0] === 's-inbox');
  a.click(a.$('#tabs [data-tab="home"]'));
  await until(() => a.count('GET api/people') === 1);
  a.close();
});

test('추천: 검색 전이면 안내와 채팅으로 가는 단추, 오늘의 추천이 없으면 자리도 없다', async () => {
  const a = open(base({ 'GET api/people': [200, { daily: null, people: [], picked: 0 }] }));
  await until(() => a.$('#home-empty').hidden === false);
  assert.match(a.text('#home-empty'), /아직 찾아본 사람이 없어요/);
  assert.equal(a.$('#home-empty a').getAttribute('href'), 'prompt:에소에서 조건 바꿔서 찾아줘');
  assert.equal(a.$('#home-daily').children.length, 0);
  assert.equal(a.$('#home-change').hidden, true);
  a.close();
});

test('닫힌 사진 주소: 목록을 한 번만 다시 받는다', async () => {
  const a = open(base({ 'GET api/photo/k3': [404, { error: { code: 'photo_gone', message: '사진 주소가 닫혔어요.' } }] }));
  await until(() => a.count('GET api/people') === 2);
  await sleep(150);
  assert.equal(a.count('GET api/people'), 2);
  a.close();
});

test('한 사람 자세히와 호감 확인 창: 취소하면 아무것도 보내지 않고 보내기는 한 번만 보낸다', async () => {
  let sent = 0;
  const a = open(base({ 'POST api/likes': () => { sent += 1; return [200, { like_id: 'l9', status: 'pending', already_sent: false }]; } }));
  await until(() => a.$$('#home-grid .pc').length === 4);
  a.click(a.$$('#home-grid .pc')[0]);
  await until(() => a.visible()[0] === 's-person' && a.$('#person-body h3'));
  assert.equal(a.text('#person-body h3.name'), '별명3');
  assert.equal(a.$$('#person-body .mph img').length, 3);
  assert.equal(a.text('#person-body p.note'), XSS + ' 소개글');
  assert.equal(a.text('#person-body .qa dd'), XSS);
  assert.deepEqual(a.$$('#person-body ol li').map(x => x.textContent), ['첫째 이유', XSS]);
  assert.equal(a.$$('img[src="x"]').length, 0);
  assert.equal(a.dom.window.hacked, undefined);
  assert.equal(a.$('#tabs').hidden, true);

  assert.equal(a.text('#bar button'), '호감 보내기');
  a.click(a.$('#bar button'));
  assert.equal(a.$('#sheet').hidden, false);
  assert.equal(a.text('#sheet-title'), '별명3 님에게 호감을 보낼까요?');
  assert.deepEqual(a.$$('#sheet-text li').map(x => x.textContent), ['별명3 님이 내 사진 3장과 프로필을 봐요.', '별명3 님이 수락하면 두 분 연락처가 바로 서로에게 공개돼요.']);
  assert.equal(a.text('#sheet-ok'), '보내기');
  a.click(a.$('#sheet-cancel'));
  assert.equal(a.$('#sheet').hidden, true);
  await sleep(30);
  assert.equal(sent, 0);

  a.click(a.$('#bar button'));
  a.routes['GET api/people/r3'] = [200, { ...DETAIL[1], my_like: 'pending' }];
  a.click(a.$('#sheet-ok'));
  a.click(a.$('#sheet-ok'));
  await until(() => a.text('#bar') === '호감을 보냈어요. 답을 기다리고 있어요.');
  assert.equal(sent, 1);
  assert.deepEqual(a.calls.find(c => c.key === 'POST api/likes').body, { recommendation_id: 'r3' });
  assert.equal(a.$('#sheet').hidden, true);
  a.click(a.$('#s-person .back'));
  await until(() => a.visible()[0] === 's-home');
  a.close();
});

test('호감: 하루 3번을 다 쓰면 서버 문장을 그대로, 상대가 먼저 보냈으면 알림함의 그 사람으로', async () => {
  const msg = '호감은 하루 3번까지 보낼 수 있어요. 내일 0시부터 다시 보낼 수 있어요.';
  const a = open(base({ 'POST api/likes': [429, { error: { code: 'like_limit', message: msg } }] }));
  await until(() => a.$$('#home-grid .pc').length === 4);
  a.click(a.$$('#home-grid .pc')[0]);
  await until(() => a.$('#bar button'));
  a.click(a.$('#bar button'));
  a.click(a.$('#sheet-ok'));
  await until(() => a.text('#bar p') === msg);
  a.routes['POST api/likes'] = [409, { error: { code: 'they_liked_you', message: '이분이 먼저 호감을 보냈어요.', like_id: 'l1' } }];
  a.click(a.$('#bar button'));
  a.click(a.$('#sheet-ok'));
  await until(() => a.text('#bar p') === '이분이 먼저 호감을 보냈어요.');
  assert.equal(a.text('#bar button'), '알림함에서 보기');
  a.click(a.$('#bar button'));
  await until(() => a.visible()[0] === 's-recv');
  assert.equal(a.text('#recv-body h3.name'), '필름한롤');
  a.close();
});

test('연결한 뒤에 백엔드가 답하지 못하면 신뢰 안내가 아니라 연결하지 못했다고 알린다', async () => {
  const a = open(base({ 'GET api/state': [200, { owner: true, connected: true, reachable: false }] }));
  await until(() => a.visible()[0] === 's-down');              // 백엔드가 답했다. 이미 신뢰한 앱이다
  a.routes['GET api/state'] = 'fail';                          // 그 뒤 요청이 실패하거나 화면이 2.5초에 끊은 경우
  a.click(a.$('#retry-btn'));
  await until(() => a.count('GET api/state') === 2);
  await sleep(60);
  assert.deepEqual(a.visible(), ['s-down']);                   // [다시 해 보기]가 신뢰 안내로 가지 않는다
  assert.match(a.text('#s-down'), /에소에 연결하지 못했어요/);
  await sleep(300);
  assert.equal(a.count('GET api/state'), 2);                   // 신뢰 전처럼 되풀이해 묻지 않는다
  a.routes['GET api/state'] = ACTIVE;
  a.click(a.$('#retry-btn'));
  await until(() => a.visible()[0] === 's-home');
  a.close();
});

// ---------------------------------------------------------------- 알림함

test('알림함에서 보기: 한 사람만 그렸으면 그 호감만 알렸다고 표시한다', async () => {
  const other = { ...LIKE, id: 'i7', like_id: 'l7', nickname: '새벽능선' };
  const a = open(base({
    'GET api/inbox': [200, { new_count: 3, new_ids: ['i1', 'i7', 'm9'], likes: [LIKE, other], matches: [{ ...MATCH, inbox_id: 'm9' }] }],
    'POST api/inbox/i7/shown': [200, { shown: true }], 'POST api/inbox/m9/shown': [200, { shown: true }],
    'POST api/likes': [409, { error: { code: 'they_liked_you', message: '이분이 먼저 호감을 보냈어요.', like_id: 'l1' } }],
  }));
  await until(() => a.$$('#home-grid .pc').length === 4);
  a.click(a.$$('#home-grid .pc')[0]);
  await until(() => a.$('#bar button'));
  a.click(a.$('#bar button'));
  a.click(a.$('#sheet-ok'));
  await until(() => a.text('#bar button') === '알림함에서 보기');
  a.click(a.$('#bar button'));
  await until(() => a.visible()[0] === 's-recv');
  await until(() => a.count('POST api/inbox/i1/shown') === 1);
  await sleep(80);
  assert.equal(a.count('POST api/inbox/i7/shown'), 0);         // 그리지 않은 호감
  assert.equal(a.count('POST api/inbox/m9/shown'), 0);         // 그리지 않은 연결 소식
  assert.equal(a.text('#badge'), '2');
  a.close();
});

test('알림함: 받은 호감을 그린 뒤 알렸다고 표시하고, 수락 전에는 연락처가 없다', async () => {
  const a = open(base());
  await until(() => a.visible()[0] === 's-home');
  assert.equal(a.text('#badge'), '1');
  a.click(a.$('[data-tab=inbox]'));
  await until(() => a.$$('#inbox-body .mcard').length === 1);
  assert.equal(a.text('#inbox-body h3'), '받은 호감');
  assert.equal(a.text('.mcard b'), '필름한롤');
  assert.equal(a.text('.mcard small'), '33살 · 177cm · 서울 마포구');
  await until(() => a.count('POST api/inbox/i1/shown') === 1);
  await until(() => a.$('#badge').hidden === true);
  assert.equal(/010-/.test(a.d.body.textContent), false);
  assert.match(a.text('#s-inbox'), /새 호감이 오면 피클이 채팅으로도 알려 드려요\./);
  a.close();
});

test('받은 호감 → 수락 확인 창 → 연결됨(연락처, 상대 사진과 프로필)', async () => {
  let answers = [];
  const a = open(base({ 'POST api/likes/l1/answer': b => { answers.push(b); return [200, { status: 'accepted', match: MATCH }]; } }));
  await until(() => a.visible()[0] === 's-home');
  a.click(a.$('[data-tab=inbox]'));
  await until(() => a.$('#inbox-body .mcard'));
  a.click(a.$('#inbox-body .mcard'));
  assert.deepEqual(a.visible(), ['s-recv']);
  assert.match(a.text('#s-recv'), /나에게 호감을 보냈어요/);
  assert.equal(a.$$('#recv-body .mph img').length, 3);
  assert.equal(a.text('#recv-body p.note'), '주말엔 필름 카메라 들고 동네를 걷습니다.');
  assert.deepEqual(a.$$('#bar button').map(b => b.textContent), ['거절하기', '수락하기']);

  a.click(a.$$('#bar button')[1]);
  assert.equal(a.text('#sheet-title'), '필름한롤 님의 호감을 수락할까요?');
  assert.deepEqual(a.$$('#sheet-text li').map(x => x.textContent), ['수락하면 두 분 연락처가 바로 서로에게 공개돼요.', '공개한 연락처는 되돌릴 수 없어요.']);
  assert.equal(a.text('#sheet-ok'), '수락하기');
  a.click(a.$('#sheet-cancel'));
  await sleep(30);
  assert.deepEqual(answers, []);                       // 취소하면 아무것도 보내지 않는다

  a.click(a.$$('#bar button')[1]);
  a.click(a.$('#sheet-ok'));
  a.click(a.$('#sheet-ok'));
  await until(() => a.visible()[0] === 's-match');
  assert.deepEqual(answers, [{ answer: 'accept' }]);
  assert.equal(a.text('#match-body h2'), '필름한롤 님과 연결됐어요');
  assert.equal(a.text('.pno'), '010-0000-7715');
  assert.match(a.text('#match-body .note'), /상대에게도 내 연락처가 공개됐어요\./);
  assert.equal(a.$$('#match-body .mph img').length, 1);
  assert.equal(a.text('#s-match a'), '첫 인사 써 달라고 하기');
  assert.equal(a.$('#s-match a').getAttribute('href'), 'prompt:에소에서 연결된 분에게 보낼 첫 인사 써줘');
  assert.match(a.text('#s-match'), /불편한 일이 생기면 내 프로필에서 신고할 수 있어요\./);
  assert.equal(a.$('#sheet').hidden, true);
  assert.equal(a.$('#bar').hidden, true);
  a.close();
});

test('거절 확인 창, 그리고 답하기 전에 상대가 탈퇴한 경우', async () => {
  const a = open(base({ 'POST api/likes/l1/answer': [200, { status: 'declined' }] }));
  await until(() => a.visible()[0] === 's-home');
  a.click(a.$('[data-tab=inbox]'));
  await until(() => a.$('#inbox-body .mcard'));
  a.click(a.$('#inbox-body .mcard'));
  a.click(a.$$('#bar button')[0]);
  assert.equal(a.text('#sheet-title'), '필름한롤 님의 호감을 거절할까요?');
  assert.equal(a.text('#sheet-text'), '연락처는 공개되지 않고 필름한롤 님은 다시 추천되지 않아요.');
  assert.equal(a.text('#sheet-ok'), '거절하기');
  a.routes['GET api/inbox'] = [200, { new_count: 0, new_ids: [], likes: [], matches: [MATCH] }];
  a.click(a.$('#sheet-ok'));
  await until(() => a.visible()[0] === 's-inbox' && a.$('#inbox-body p'));
  assert.equal(a.text('#inbox-body p'), '거절했어요. 연락처는 공개되지 않았고 필름한롤 님은 다시 추천되지 않아요.');
  assert.equal(a.text('#inbox-body h3'), '연결된 사람');
  assert.equal(a.text('.mcard small'), '연락처 보기');
  a.click(a.$('.mcard'));
  assert.deepEqual(a.visible(), ['s-match']);
  assert.equal(a.text('.pno'), '010-0000-7715');
  a.close();

  const b = open(base({ 'POST api/likes/l1/answer': [404, { error: { code: 'not_found', message: '지금은 볼 수 없는 회원이에요.' } }] }));
  await until(() => b.visible()[0] === 's-home');
  b.click(b.$('[data-tab=inbox]'));
  await until(() => b.$('#inbox-body .mcard'));
  b.click(b.$('#inbox-body .mcard'));
  b.click(b.$$('#bar button')[1]);
  b.routes['GET api/inbox'] = [200, { new_count: 0, new_ids: [], likes: [], matches: [] }];
  b.click(b.$('#sheet-ok'));
  await until(() => b.visible()[0] === 's-inbox' && b.$('#inbox-body p'));
  assert.equal(b.text('#inbox-body p'), '목록에서 빠졌어요. 지금은 볼 수 없는 회원이에요.');
  b.close();
});

test('알림함이 비었을 때', async () => {
  const a = open(base({ 'GET api/inbox': [200, { new_count: 0, new_ids: [], likes: [], matches: [] }] }));
  await until(() => a.visible()[0] === 's-home');
  a.click(a.$('[data-tab=inbox]'));
  await until(() => a.$('#inbox-body p'));
  assert.equal(a.text('#inbox-body p'), '답을 기다리는 호감이 없어요.');
  a.close();
});

// ---------------------------------------------------------------- 내 프로필

test('내 프로필: 올리지 않은 수정 안내, 채팅으로 가는 단추, 버전', async () => {
  const a = open(base({ 'GET api/me': [200, { nickname: '가을산책', age: 31, gender: 'female', region: '서울 마포구', height_cm: 164,
    want: { gender: 'male', age_min: 30, age_max: 36 }, hobbies: ['등산'], religion: null, intro: '쉬는 날엔 산에 오르거나 동네 서점에 가요.',
    photos: ['w1', 'w2', 'w3'], published: true, unpublished: true }] }));
  await until(() => a.visible()[0] === 's-home');
  a.click(a.$('[data-tab=me]'));
  await until(() => a.$('#me-body h3'));
  assert.equal(a.text('#me-body h3'), '가을산책');
  assert.equal(a.text('#me-body [role=status]'), '아직 올리지 않은 수정이 있어요');
  assert.equal(a.$$('#me-body .mph.mine img').length, 3);
  const facts = a.$$('#me-body .facts dt').map((dt, i) => dt.textContent + '=' + a.$$('#me-body .facts dd')[i].textContent);
  assert.deepEqual(facts, ['나이=31살', '지역=서울 마포구', '키=164cm', '찾는 사람=남자 30~36살', '취미=등산']);
  assert.match(a.text('#s-me'), /다른 회원에게 이렇게 보여요\./);
  assert.match(a.text('#s-me'), /고치는 일은 피클이 채팅에서 도와드려요\./);
  assert.deepEqual(a.$$('#s-me a').map(x => x.textContent + '|' + x.getAttribute('href')),
    ['프로필 고치기|prompt:에소 내 프로필 고칠래', '사진 바꾸기|prompt:에소 사진 바꿀래', '신고, 차단, 탈퇴|prompt:에소 신고, 차단, 탈퇴할래']);
  assert.match(a.text('#s-me .ver'), /버전 1\.1\.0/);
  a.routes['GET api/me'][1].unpublished = false;
  a.click(a.$('[data-tab=me]'));
  await until(() => a.$('#me-body h3'));
  assert.equal(a.$('#me-body [role=status]'), null);
  a.close();
});

test('화면은 X-User-Role 을 스스로 붙이지 않는다', async () => {
  const a = open(base());
  await until(() => a.$$('#home-grid .pc').length === 4);
  for (const c of a.calls) assert.deepEqual(Object.keys(c.headers).filter(h => /role/i.test(h)), []);
  a.close();
});

// ---------------------------------------------------------------- 스켈레톤과 디자인

test('파일은 150KB 아래이고 캐릭터 그림은 파일 안에 들어 있다', async () => {
  assert.ok(Buffer.byteLength(HTML) < 150000);
  const a = open(base({ 'GET api/state': [200, { owner: true, connected: false }] }));
  await until(() => a.visible()[0] === 's-connect');
  for (const img of a.$$('img[data-art]')) assert.match(img.getAttribute('src'), /^data:image\/webp;base64,/);
  assert.equal(a.d.body.className, 'pink');                    // 안내 화면은 핑크 바탕
  assert.equal(a.$('#brand').hidden, false);
  a.close();
});

test('받아 오는 동안에는 스켈레톤을 보이고 답이 오면 지운다', async () => {
  const a = open(base({ 'GET api/me': [200, { nickname: '가을산책', photos: [] }] }));
  const first = a.$('#s-load .skel');                          // 처음 화면
  assert.equal(first.getAttribute('role'), 'status');
  assert.equal(first.querySelector('.sr').textContent, '불러오는 중이에요.');
  assert.ok(first.querySelectorAll('.sk').length >= 4);
  await until(() => a.visible()[0] === 's-home');
  assert.equal(a.d.body.className, '');
  await until(() => a.$$('#home-grid .pc').length === 4);
  a.click(a.$('[data-tab=home]'));                             // 다시 열면 답이 오기 전까지 스켈레톤이다
  assert.ok(a.$('#home-daily .skel') && a.$('#home-grid .skel .sk'));
  assert.equal(a.$$('#home-grid .pc').length, 0);
  await until(() => a.$$('#home-grid .pc').length === 4);
  assert.equal(a.$$('#s-home .skel').length, 0);

  a.click(a.$$('#home-grid .pc')[0]);
  assert.equal(a.text('#person-body .skel .sr'), '불러오는 중이에요.');
  assert.equal(a.$('#brand').hidden, true);
  await until(() => a.$('#person-body h3'));
  assert.equal(a.$('#person-body .skel'), null);

  a.click(a.$('#s-person .back'));
  a.click(a.$('[data-tab=inbox]'));
  assert.ok(a.$('#inbox-body .skel .row'));
  await until(() => a.$('#inbox-body .mcard'));
  assert.equal(a.$('#inbox-body .skel'), null);

  a.click(a.$('[data-tab=me]'));
  assert.ok(a.$('#me-body .skel .three'));
  await until(() => a.$('#me-body h3'));
  assert.equal(a.$('#me-body .skel'), null);
  a.close();
});

test('요청이 실패해도 스켈레톤이 남지 않는다', async () => {
  const a = open(base({ 'GET api/inbox': [500, { error: { code: 'server_error', message: '에소에 문제가 생겼어요.' } }] }));
  await until(() => a.visible()[0] === 's-home');
  a.click(a.$('[data-tab=inbox]'));
  await until(() => a.$('#inbox-body .note.bad'));
  assert.equal(a.$('#inbox-body .skel'), null);
  assert.equal(a.text('#inbox-body .note.bad'), '에소에 문제가 생겼어요.');
  a.close();
});

test('빈 상태와 연결됨 화면에 캐릭터가 있다', async () => {
  const a = open(base({ 'GET api/people': [200, { daily: null, people: [], picked: 0 }],
    'GET api/inbox': [200, { new_count: 0, new_ids: [], likes: [], matches: [MATCH] }] }));
  await until(() => a.$('#home-empty').hidden === false);
  assert.equal(a.$('#home-empty img').getAttribute('data-art'), 'robot');
  a.click(a.$('[data-tab=inbox]'));
  await until(() => a.$('#inbox-body .mcard'));
  assert.equal(a.$('#inbox-body .empty img').getAttribute('data-art'), 'chick');
  a.click(a.$('.mcard'));
  assert.equal(a.$('#match-body .cele img').getAttribute('data-art'), 'wink');
  a.close();
});

test('움직임: 줄인 움직임 규칙이 있고, 등장하는 움직임은 시작 모양만 적는다', () => {
  assert.match(HTML, /@media\(prefers-reduced-motion:reduce\)\{\*,\*:before,\*:after\{animation:none!important;transition:none!important\}\}/);
  for (const name of ['enter', 'rise', 'pop', 'up', 'fade', 'zoom', 'barup']) {
    const m = HTML.match(new RegExp('@keyframes ' + name + '\\{from\\{[^}]*\\}\\}'));
    assert.ok(m, name);                       // from 만 있으면 움직임을 꺼도 끝 모양(보이는 상태)으로 남는다
  }
  assert.doesNotMatch(HTML, /animation:[^;}]*\b(both|forwards)\b/);   // 끝난 뒤에 누르는 움직임을 막지 않는다
});

test('움직임: 화면이 바뀔 때만 등장하고 같은 화면을 다시 그릴 때는 되풀이하지 않는다', async () => {
  const a = open(base({ 'GET api/inbox': [200, { new_count: 0, new_ids: [], likes: [], matches: [MATCH] }] }));
  const root = a.d.documentElement;
  await until(() => a.$('#home-grid .pc'));
  assert.equal(root.classList.contains('still'), false);
  assert.ok(a.$('#home-grid').classList.contains('rise'));
  a.click(a.$('[data-tab=home]'));                               // 같은 탭을 다시 누름
  assert.equal(root.classList.contains('still'), true);
  await until(() => a.$('#home-grid .pc'));
  a.click(a.$('[data-tab=inbox]'));
  assert.equal(root.classList.contains('still'), false);
  await until(() => a.$('#inbox-body .mcard'));
  a.click(a.$('.mcard'));
  assert.equal(root.classList.contains('still'), false);
  assert.equal(a.d.querySelectorAll('#match-body .cele .fh').length, 5);
  assert.equal(a.$('#match-body .cele .fh').getAttribute('aria-hidden'), 'true');
  a.close();
});
