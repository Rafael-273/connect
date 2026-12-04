/* Geometry shared by the B-roll inspector and the local preview. */
(function (root) {
    'use strict';

    function clamp(value, min, max) {
        return Math.max(min, Math.min(max, value));
    }

    function bounds(mode) {
        return mode === 'OVERLAY'
            ? {positionMin:-1, positionMax:2, scaleMin:.08, scaleMax:2}
            : {positionMin:0, positionMax:1, scaleMin:1, scaleMax:2};
    }

    function fullscreenBox(transform) {
        const scale = clamp(Number(transform.scale ?? 1), 1, 2);
        const x = clamp(Number(transform.x ?? .5), 0, 1);
        const y = clamp(Number(transform.y ?? .5), 0, 1);
        return {left:-(scale - 1) * x * 100, top:-(scale - 1) * y * 100, size:scale * 100};
    }

    function drag(values, mode, dx, dy, width, height) {
        const limits = bounds(mode);
        const horizontal = mode === 'OVERLAY' ? dx / width : -dx / (width * .2);
        const vertical = mode === 'OVERLAY' ? dy / height : -dy / (height * .2);
        return {
            ...values,
            x:clamp(values.x + horizontal, limits.positionMin, limits.positionMax),
            y:clamp(values.y + vertical, limits.positionMin, limits.positionMax),
        };
    }

    const api = {bounds, clamp, fullscreenBox, drag};
    if (typeof module === 'object' && module.exports) module.exports = api;
    else root.ConnectBrollFraming = api;
})(typeof window === 'undefined' ? globalThis : window);
