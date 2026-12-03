const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '../templates/dashboard.html'), 'utf8');
const extract = (start, end) => template.slice(template.indexOf(start), template.indexOf(end));
const render = extract('        function renderCurrentJobView(', '        function syncJobSelectionUI(');
const refresh = extract('        async function refreshPrinters(', '        async function refreshJobs(');
const confirmClear = extract('        async function confirmPlateCleared(', '        async function togglePlateClearRequired(');

function harness() {
    const renders = [];
    const printer = {connected: true, status: 'FINISH', plate_needs_clear: true};
    let dropdownOpen = false;
    const element = {querySelector: () => ({}), textContent: '', innerHTML: ''};
    const context = vm.createContext({
        BASE: '', isAdmin: true, spoolmanConfigured: false,
        lastPrinterNames: ['Voron'], availablePrinters: [],
        jobQueueView: 'queued', latestQueuedJobs: [{id: 42, status: 'queued'}],
        latestJobs: [], queuedJobsVisibleCount: 25, lastJobViewKey: '',
        selectedJobIds: new Set(), window: {}, console,
        canWorkQueue: () => true, updateJobQueueSubtabs() {}, syncJobSelectionUI() {},
        renderQueuedJobs: () => renders.push(JSON.parse(JSON.stringify(context.availablePrinters))),
        renderJobsGroupedByWeek: () => assert.fail('Unexpected history render'),
        updatePrinterCard() {}, renderPrinterCard: () => '',
        document: {
            getElementById: () => element,
            querySelector: () => dropdownOpen ? {} : null,
        },
        fetch: async () => ({json: async () => ({
            summary: {connected: 1, printing: 0, idle: 1, errored: 0},
            printers: {Voron: {...printer}},
        })}),
    });
    vm.runInContext(render + refresh, context);
    return {context, renders, printer, open: value => { dropdownOpen = value; }};
}

test('plate confirmation unlocks unchanged queued jobs on the next printer refresh', async () => {
    const h = harness();
    await h.context.refreshPrinters();
    assert.deepEqual(h.renders, [[]]);
    h.printer.plate_needs_clear = false;
    await h.context.refreshPrinters();
    assert.deepEqual(h.renders[1], [{name: 'Voron', status: 'FINISH'}]);
    await h.context.refreshPrinters();
    assert.equal(h.renders.length, 2, 'Unchanged polling must not redraw the queue');
    h.printer.status = 'RUNNING';
    await h.context.refreshPrinters();
    assert.deepEqual(h.renders[2], [], 'Busy printers must become unavailable again');
});

test('availability updates preserve an open selector and redraw after it closes', async () => {
    const h = harness();
    await h.context.refreshPrinters();
    h.open(true);
    h.printer.plate_needs_clear = false;
    await h.context.refreshPrinters();
    assert.equal(h.renders.length, 1);
    h.open(false);
    await h.context.refreshPrinters();
    assert.equal(h.renders.length, 2);
    assert.equal(h.renders[1][0].name, 'Voron');
});

test('Plate cleared waits for updated printer availability before refreshing jobs', async () => {
    const calls = [];
    let finishPrinters;
    let startedPrinters;
    const started = new Promise(resolve => { startedPrinters = resolve; });
    const context = vm.createContext({
        BASE: '', lastPrinterNames: ['Voron'],
        apiPost: async () => ({ok: true}),
        refreshPrinters: () => {
            calls.push('printers');
            return new Promise(resolve => { finishPrinters = resolve; startedPrinters(); });
        },
        refreshJobs: async () => calls.push('jobs'),
        alert: () => assert.fail('Unexpected error'),
    });
    vm.runInContext(confirmClear, context);
    const pending = context.confirmPlateCleared('Voron');
    await started;
    assert.deepEqual(calls, ['printers']);
    finishPrinters();
    await pending;
    assert.deepEqual(calls, ['printers', 'jobs']);
});

test('a rejected plate confirmation does not unlock the queue', async () => {
    const errors = [];
    const context = vm.createContext({
        BASE: '', apiPost: async () => ({ok: false, message: 'Not permitted'}),
        alert: message => errors.push(message),
        refreshPrinters: () => assert.fail('Must not refresh after failure'),
        refreshJobs: () => assert.fail('Must not refresh after failure'),
    });
    vm.runInContext(confirmClear, context);
    await context.confirmPlateCleared('Voron');
    assert.deepEqual(errors, ['Not permitted']);
});
