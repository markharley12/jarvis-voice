// One browser scenario for test_voice_agent.py: headless Chrome with a fake
// microphone that plays a wav, driving the real page from a test server.
//
//   node browser_scenario.cjs <base-url> <mic.wav> <scenario>
//
// Prints one JSON object: the page's diagnostic events (everything dbg()
// sends), the conversation log text, and the requests the page made. Claude
// never runs: /api/turn is answered here with a canned reply, held open for
// a moment so the page is "busy" the way a real turn makes it.
// playwright-core: $PLAYWRIGHT_CORE, else wherever node finds it.
const PW = process.env.PLAYWRIGHT_CORE || 'playwright-core';
const { chromium } = require(PW);
const [base, mic, scenario] = process.argv.slice(2);
const sleep = ms => new Promise(r => setTimeout(r, ms));

(async () => {
  const b = await chromium.launch({ executablePath: process.env.CHROME || '/usr/bin/google-chrome',
    headless: true, args: ['--use-fake-ui-for-media-stream', '--use-fake-device-for-media-stream',
      '--use-file-for-fake-audio-capture=' + mic, '--autoplay-policy=no-user-gesture-required'] });
  const p = await b.newPage({ viewport: { width: 400, height: 800 } });
  const out = { events: [], turns: [], stops: 0, errors: [], texts: {} };
  p.on('pageerror', e => out.errors.push(e.message));
  await p.route('**/voice/api/log', r => {
    try { out.events.push(JSON.parse(r.request().postData() || '{}')); } catch (e) {}
    r.fulfill({ status: 204 });
  });
  await p.route('**/voice/api/turn', async r => {
    const req = r.request();
    out.turns.push({ at: Date.now(), type: req.headers()['content-type'], bytes: (req.postDataBuffer() || []).length });
    await sleep(3000);                                 // "thinking"
    r.fulfill({ status: 200, contentType: 'application/x-ndjson',
      body: '{"type":"transcript","text":"(test)"}\n{"type":"done"}\n' });
  });
  await p.route('**/voice/api/stop', r => { out.stops++; r.fulfill({ status: 200, body: '{"ok":true}' }); });

  await p.goto(base + '/voice');
  await p.waitForSelector('#stt:not(:empty)');
  await sleep(300);
  const talkText = () => p.$eval('#talk', e => e.textContent);

  if (scenario === 'wake') {                           // tap 👂, let the audio play
    await p.click('#wake');
    await sleep(20000);
  } else if (scenario === 'wake-double-tap') {
    await p.click('#wake'); await sleep(150); await p.click('#wake');
    await sleep(6000);
  } else if (scenario === 'wake-then-tap') {           // the habitual Send tap after auto-send
    await p.click('#wake');
    for (let i = 0; i < 400 && !out.turns.length; i++) await sleep(50);
    out.texts.busy = await talkText();
    await sleep(400); await p.click('#talk', { force: true });
    await sleep(4000);
  } else if (scenario === 'push-to-talk') {            // plain Talk / Send, no headset
    await p.click('#talk', { force: true }); await sleep(200);
    out.texts.recording = await talkText();
    await sleep(6000); await p.click('#talk', { force: true });
    await sleep(500);
    out.texts.busy = await talkText();
    await sleep(4000);
  } else if (scenario === 'pip') {                    // 🖼 opens the window and starts 👂
    await p.click('#pip');
    await sleep(8000);
    out.texts.pip = String(await p.evaluate(() => !!document.pictureInPictureElement));
  } else if (scenario === 'typed') {
    await p.fill('#typed', 'hello'); await p.press('#typed', 'Enter');
    await sleep(500);
    out.texts.busy = await talkText();
    await sleep(3500);
    out.texts.after = await talkText();
  } else if (scenario === 'settings-and-chats') {       // v0.7: the model picker and the Chats panel
    await p.waitForSelector('#model:not([hidden])');
    out.texts.models = await p.$$eval('#model option', os => os.map(o => o.value).join(','));
    await p.selectOption('#model', 'sonnet');
    await sleep(800);
    await p.click('#chats');
    await p.waitForSelector('#panel:not([hidden]) .item');
    out.texts.items = await p.$$eval('#plist .item', es => es.map(e => e.textContent));
    await p.click('#plist .item:has-text("Oldest chat for the page.")');
    await sleep(800);
    out.texts.panelHidden = String(await p.$eval('#panel', e => e.hidden));
    await p.click('#chats'); await p.waitForSelector('#panel:not([hidden]) .item');
    await (await p.$$('#plist .item'))[1].click();             // every session, by folder
    await sleep(800);
    out.texts.projects = await p.$$eval('#plist .item', es => es.map(e => e.textContent));
  } else {
    throw new Error('unknown scenario ' + scenario);
  }
  out.log = await p.$eval('#log', e => e.innerText);
  out.status = await p.$eval('#status', e => e.innerText);
  console.log(JSON.stringify(out));
  await b.close();
})().catch(e => { console.log(JSON.stringify({ fatal: String(e) })); process.exit(1); });
