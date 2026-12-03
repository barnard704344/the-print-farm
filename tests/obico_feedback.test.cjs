const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const template = fs.readFileSync(path.join(__dirname, '../templates/dashboard.html'), 'utf8');
const code = template.slice(template.indexOf('        const obicoFeedbackPending'), template.indexOf('        // ── Spoolman spool cache'));
function harness(overrides = {}) {
    const messages = [];
    const context = vm.createContext({
        isAdmin: true, BASE: '', refreshPrinters: async () => {},
        escapeHtml: s => String(s).replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;'),
        showToast: (...args) => messages.push(args), ...overrides,
    });
    vm.runInContext(code, context);
    return {context, messages};
}
const alert = {id: 69, filename: 'dog', alerted_at: '2026-12-03T02:19:36Z', alert_overwrite: null};
const printer = extra => ({status: 'RUNNING', obico: {connected: true, watching: true, normalized_p: .7,
    current_print: {id: 69, filename: 'dog'}, alert, ...extra}});
test('alert offers both feedback choices to staff, with exact print identity', () => {
    const {context} = harness();
    const html = context.renderObicoSection('P1S-02', printer());
    assert.match(html, /Yes, it’s a failure/);
    assert.match(html, /No, print is OK/);
    assert.match(html, /69, 'NOT_FAILED'/);
    assert.match(html, /obico-score-value">70%/);
});
test('students and printers without alerts do not get feedback buttons', () => {
    assert.doesNotMatch(harness({isAdmin: false}).context.renderObicoSection('P', printer()), /<button/);
    assert.doesNotMatch(harness().context.renderObicoSection('P', printer({alert: null})), /<button/);
});
test('ended print alerts show saved verdict without feedback controls', () => {
    const html = harness().context.renderObicoSection('P', printer({current_print: null, normalized_p: null,
        alert: {...alert, alert_overwrite: 'NOT_FAILED'}}));
    assert.match(html, /False alarm · print is OK/);
    assert.match(html, /obico-score-value">—</);
    assert.doesNotMatch(html, /Change feedback|Yes, it’s a failure|No, print is OK/);
});
test('feedback controls disappear as soon as the farm printer finishes', () => {
    const html = harness().context.renderObicoSection('P', {
        ...printer(), status: 'FINISH',
    });
    assert.match(html, /Possible print failure/);
    assert.doesNotMatch(html, /Change feedback|Yes, it’s a failure|No, print is OK/);
});
test('saved verdict choices appear only when editing and Cancel restores the summary', async () => {
    const {context} = harness();
    const p = printer({alert: {...alert, alert_overwrite: 'FAILED'}});
    assert.doesNotMatch(context.renderObicoSection('P', p), /Yes, it’s a failure/);
    await context.toggleObicoFeedback('P', 69);
    assert.match(context.renderObicoSection('P', p), /Yes, it’s a failure/);
    assert.match(context.renderObicoSection('P', p), />Cancel</);
    // Editing one print cannot reopen another print's controls.
    assert.match(context.renderObicoSection('Other', p), /Change feedback/);
    await context.toggleObicoFeedback('P', 69);
    assert.doesNotMatch(context.renderObicoSection('P', p), /Yes, it’s a failure/);
});
test('feedback submits only exact print ID and verdict', async () => {
    let request;
    const {context, messages} = harness({fetch: async (url, options) => {
        request = {url, options}; return {ok:true, json: async () => ({ok:true})};
    }});
    await context.sendObicoFeedback('Lab/02', 69, 'FAILED');
    assert.equal(request.url, '/api/obico/feedback/Lab%2F02');
    assert.equal(request.options.method, 'POST');
    assert.deepEqual(JSON.parse(request.options.body), {print_id:69, verdict:'FAILED'});
    assert.equal(messages[0][1], 'success');
});
test('duplicate clicks are suppressed and remote errors permit retry', async () => {
    let finish, requests = 0;
    const {context, messages} = harness({fetch: () => {
        requests++;
        return new Promise(resolve => {finish = resolve;});
    }});
    const first = context.sendObicoFeedback('P', 69, 'FAILED');
    await new Promise(resolve => setImmediate(resolve));
    await context.sendObicoFeedback('P', 69, 'NOT_FAILED');
    assert.equal(requests, 1);
    assert.match(context.renderObicoSection('P', printer()), /disabled/);
    finish({ok:false, json:async () => ({ok:false, message:'Obico unavailable'})});
    await first;
    assert.deepEqual(messages[0], ['Obico unavailable', 'error']);
    assert.doesNotMatch(context.renderObicoSection('P', printer()), /disabled/);
});
test('printer names and remote filenames are escaped in feedback controls', () => {
    const html = harness().context.renderObicoSection('Lab "02"', printer({alert:{...alert, filename:'<img src=x>'}}));
    assert.doesNotMatch(html, /<img src=x>/);
    assert.match(html, /&lt;img src=x>/);
    assert.match(html, /&quot;/);
});
