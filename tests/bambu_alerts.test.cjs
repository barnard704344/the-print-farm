const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const template = fs.readFileSync(path.join(__dirname, '../templates/dashboard.html'), 'utf8');
const context = vm.createContext({
    htmlEscape: s => String(s).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;'),
    iconMarkup: () => '<svg></svg>',
    hmsCodeLabel: () => 'raw HMS',
});
vm.runInContext(template.slice(template.indexOf('        function renderPrinterAlerts('), template.indexOf('        function prettyNozzleType(')), context);
vm.runInContext(template.slice(template.indexOf('        function printerCardStatus('), template.indexOf('        function renderPrinterStatus(')), context);

test('resolved fault is visible and included in status tooltip', () => {
    const p = {connected:true, status:'IDLE', alerts:[{code:'0300-4000', message:'Z axis homing failed', url:'https://e.bambulab.com/index.php?e=03004000&s=device_error&lang=en'}]};
    const html = context.renderPrinterAlerts(p);
    assert.match(html, /Z axis homing failed/);
    assert.match(html, /0300-4000/);
    assert.match(html, /Bambu troubleshooting/);
    const status = context.printerCardStatus(p);
    assert.equal(status.label, 'Needs attention · 1 alert');
    assert.match(status.title, /Z axis homing failed \[0300-4000\]/);
});

test('cleared or offline alerts disappear; untrusted text and links are safe', () => {
    assert.equal(context.renderPrinterAlerts({connected:true, alerts:[]}), '');
    assert.equal(context.renderPrinterAlerts({connected:false, alerts:[{message:'Old error'}]}), '');
    const html = context.renderPrinterAlerts({connected:true, alerts:[{message:'<img src=x onerror="evil()">',code:'<b>',url:'javascript:evil()'}]});
    assert.doesNotMatch(html, /<img|href=|<b>/);
    assert.match(html, /&lt;img/);
});


test('Bambu alerts and troubleshooting sections never render for Klipper', () => {
    const p = {type:'klipper', connected:true, error_message:'Heater not heating',
        alerts:[{message:'Bambu fault', code:'0300-4000', url:'https://e.bambulab.com/index.php?e=03004000'}]};
    assert.equal(context.renderPrinterAlerts(p), '');
    assert.equal(context.renderBambuAlertDetails(p), '');
    assert.match(context.printerCardStatus(p).title, /Heater not heating/);
    assert.doesNotMatch(context.printerCardStatus(p).title, /Bambu fault/);
    assert.match(context.renderBambuAlertDetails({type:'bambulab',connected:true,alerts:[]}), /No current Bambu alerts/);
});
