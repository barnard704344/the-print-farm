const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const template = fs.readFileSync(path.join(__dirname, '../templates/dashboard.html'), 'utf8');
class BufferGeometry {
    setAttribute(name, value) { (this.attributes ||= {})[name] = value; }
    setDrawRange(start, count) { this.drawRange = {start, count}; }
}
class BufferAttribute {
    constructor(array, itemSize) { this.array = array; this.itemSize = itemSize; }
}
const context = vm.createContext({THREE:{BufferGeometry, BufferAttribute}});
vm.runInContext(template.slice(template.indexOf('        function toolpathLineGeometry('), template.indexOf('        function computeModelBounds(')), context);
vm.runInContext(template.slice(template.indexOf('        function buildViewerData('), template.indexOf('        function beadGeometry(')), context);

test('lightweight geometry keeps all selected segments in print order and transforms every endpoint', () => {
    const positions = new Float32Array([1,2,3,4,5,6, 10,20,30,40,50,60, 7,8,9,10,11,12]);
    const geometry = context.toolpathLineGeometry([0,2], positions);
    assert.deepEqual(Array.from(geometry.attributes.position.array), [1,3,-2,4,6,-5,7,9,-8,10,12,-11]);
    assert.equal(geometry.attributes.position.itemSize, 3);
});

test('last layer is selectable in both lightweight and solid modes', () => {
    const data = {count:3, positions:new Float32Array([0,0,.2,1,0,.2, 0,0,.4,1,0,.4, 0,0,10,1,0,10]),
        heights:new Float32Array([.2,.2,.2]), features:new Uint8Array([0,1,0])};
    const built = context.buildViewerData(data);
    assert.equal(built.layerCount, 3);
    assert.equal(built.layerZ.at(-1), 10);
    const lines = {isLineSegments:true, geometry:new BufferGeometry()};
    context.setToolpathLayerCount(lines, built.featureLayerCounts.get(0)[0]);
    assert.equal(lines.geometry.drawRange.count, 2);
    context.setToolpathLayerCount(lines, built.featureLayerCounts.get(0)[2]);
    assert.equal(lines.geometry.drawRange.count, 4);
    const beads = {};
    context.setToolpathLayerCount(beads, 2);
    assert.equal(beads.count, 2);
});
