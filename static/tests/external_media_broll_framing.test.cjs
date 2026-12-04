const test = require('node:test');
const assert = require('node:assert/strict');
const framing = require('../external_media_broll_framing.js');

test('overlays can move beyond the canvas and grow to twice its width', () => {
    assert.deepEqual(framing.bounds('OVERLAY'), {positionMin:-1, positionMax:2, scaleMin:.08, scaleMax:2});
    assert.deepEqual(framing.drag({x:.5,y:.5,scale:1.5}, 'OVERLAY', -150, 120, 200, 100),
        {x:-.25,y:1.7,scale:1.5});
});

test('fullscreen zoom uses the selected source area and drag direction', () => {
    assert.deepEqual(framing.fullscreenBox({x:0,y:1,scale:2}), {left:-0,top:-100,size:200});
    const moved = framing.drag({x:.5,y:.5,scale:2}, 'FULLSCREEN', 10, -10, 200, 100);
    assert.equal(moved.x,.25);
    assert.equal(moved.y,1);
});
