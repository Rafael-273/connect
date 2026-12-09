const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '../../templates/member/external_media/preview.html'), 'utf8');
const start = template.indexOf('    function inspectorSelectionStillValid(){');
const end = template.indexOf('    function inspectorHeader(){', start);
assert.ok(start >= 0 && end > start);
const context = {
    timeline: {source_audio_clips: [], camera_segments: [{id: 'camera'}]},
    videoSegments: () => [{assetId: 'take', masterStartMs: 0, masterEndMs: 2000}],
    inspectorSelection: null,
};
vm.runInNewContext(template.slice(start, end), context);

test('video selection remains valid when its audio is unlinked or removed', () => {
    context.inspectorSelection = {kind: 'video', id: 'take', masterStartMs: 0, masterEndMs: 2000};
    assert.equal(context.inspectorSelectionStillValid(), true);
    context.inspectorSelection.masterEndMs = 1000;
    assert.equal(context.inspectorSelectionStillValid(), false);
    context.inspectorSelection = {kind: 'video', cameraSegmentId: 'camera'};
    assert.equal(context.inspectorSelectionStillValid(), true);
    context.inspectorSelection = {kind: 'audio', id: 'removed'};
    assert.equal(context.inspectorSelectionStillValid(), false);
});
