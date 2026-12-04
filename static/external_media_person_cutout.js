/* Two video textures, with one mask decoder shared by all visual elements. */
(function (root) {
    const vertex = `
        attribute vec2 point;
        varying vec2 uv;
        void main() {
            uv = (point + 1.0) / 2.0;
            gl_Position = vec4(point, 0.0, 1.0);
        }
    `;
    const fragment = `
        precision mediump float;
        uniform sampler2D source;
        uniform sampler2D mask;
        uniform vec2 crop;
        uniform vec2 position;
        varying vec2 uv;
        void main() {
            vec2 coord = (uv - position) * crop + position;
            if (coord.x < 0.0 || coord.x > 1.0 || coord.y < 0.0 || coord.y > 1.0) discard;
            gl_FragColor = vec4(texture2D(source, coord).rgb, texture2D(mask, coord).r);
        }
    `;

    function renderer(canvas) {
        const gl = canvas.getContext('webgl', {alpha:true, antialias:false, premultipliedAlpha:false});
        if (!gl) throw new Error('WebGL indisponível');
        const program = gl.createProgram();
        for (const [type, text] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
            const shader = gl.createShader(type);
            gl.shaderSource(shader, text);
            gl.compileShader(shader);
            gl.attachShader(program, shader);
            gl.deleteShader(shader);
        }
        gl.linkProgram(program);
        if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error('Composição indisponível');
        gl.useProgram(program);
        const buffer = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
        gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1,1,-1,-1,1,1,1]), gl.STATIC_DRAW);
        const point = gl.getAttribLocation(program, 'point');
        gl.enableVertexAttribArray(point);
        gl.vertexAttribPointer(point, 2, gl.FLOAT, false, 0, 0);
        gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, true);
        const textures = ['source','mask'].map((key, index) => {
            const texture = gl.createTexture();
            gl.activeTexture(gl.TEXTURE0 + index);
            gl.bindTexture(gl.TEXTURE_2D, texture);
            gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
            gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
            gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
            gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
            gl.uniform1i(gl.getUniformLocation(program, key), index);
            return texture;
        });
        const crop = gl.getUniformLocation(program, 'crop');
        const position = gl.getUniformLocation(program, 'position');
        let previousMask = null, previousMaskTime = -1, previousSource = null, previousSourceTime = -1;

        function upload(index, frame) {
            gl.activeTexture(gl.TEXTURE0 + index);
            gl.bindTexture(gl.TEXTURE_2D, textures[index]);
            gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, frame);
        }
        return (source, mask, aspect, contain) => {
            const scale = Math.min(1, 720 / Math.max(canvas.clientWidth, canvas.clientHeight));
            const width = Math.round(canvas.clientWidth * scale), height = Math.round(canvas.clientHeight * scale);
            if (!width || !height || !source.videoWidth || !mask.videoWidth) return;
            if (canvas.width !== width) canvas.width = width;
            if (canvas.height !== height) canvas.height = height;
            gl.viewport(0, 0, width, height);
            gl.clear(gl.COLOR_BUFFER_BIT);
            if (previousSource !== source || previousSourceTime !== source.currentTime) {
                upload(0, source);
                previousSource = source;
                previousSourceTime = source.currentTime;
            }
            if (previousMask !== mask || previousMaskTime !== mask.currentTime) {
                upload(1, mask);
                previousMask = mask;
                previousMaskTime = mask.currentTime;
            }
            const ratio = aspect / (source.videoWidth / source.videoHeight);
            const offset = source.style.objectPosition.split(/\s+/).map(Number.parseFloat);
            gl.uniform2f(crop, contain ? Math.max(1, ratio) : Math.min(1, ratio),
                contain ? Math.max(1, 1 / ratio) : Math.min(1, 1 / ratio));
            gl.uniform2f(position, (offset[0] ?? 50) / 100, 1 - (offset[1] ?? 50) / 100);
            gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
        };
    }

    function create(stage, refresh) {
        let mask, canvas, draw, current, warm, upcoming, failed = false;
        function dispose(decoder) {
            if (!decoder) return;
            decoder.pause();
            decoder.removeAttribute('src');
            decoder.load();
        }
        function release() {
            if (canvas) canvas.hidden = true;
            dispose(mask);
            dispose(warm);
            mask = current = warm = upcoming = null;
        }
        function decoder(segment) {
            const node = document.createElement('video');
            node.muted = true;
            node.playsInline = true;
            node.preload = 'auto';
            for (const event of ['loadedmetadata','loadeddata','seeked','error']) node.addEventListener(event, refresh);
            node.src = segment.url;
            return node;
        }
        function render(segment, source, sourceMs, playbackRate, contain, aspect, nextSegment) {
            if (failed) return;
            if (current?.url !== segment?.url) {
                if (canvas) canvas.hidden = true;
                dispose(mask);
                current = segment;
                if (segment && upcoming?.url === segment.url) {
                    mask = warm;
                    warm = upcoming = null;
                } else {
                    mask = segment ? decoder(segment) : null;
                }
            }
            if (upcoming?.url !== nextSegment?.url) {
                dispose(warm);
                upcoming = nextSegment;
                warm = nextSegment ? decoder(nextSegment) : null;
            }
            if (!mask) return;
            if (!canvas) {
                canvas = document.createElement('canvas');
                canvas.className = 'preview-person-matte';
                canvas.setAttribute('aria-hidden', 'true');
                canvas.hidden = true;
                stage.append(canvas);
                canvas.addEventListener('webglcontextlost', event => {
                    event.preventDefault();
                    draw = null;
                    release();
                    failed = true;
                });
                canvas.addEventListener('webglcontextrestored', () => {
                    failed = false;
                    refresh();
                });
            }
            if (source.readyState < 2 || source.seeking || !Number.isFinite(mask.duration)) {
                canvas.hidden = true;
                if (!mask.paused) mask.pause();
                return;
            }
            const target = Math.max(0, Math.min(mask.duration - .001, (sourceMs - segment.asset_start_ms) / 1000));
            const playing = !source.paused && !source.ended;
            const drift = Math.abs(mask.currentTime - target);
            if (!mask.seeking && drift > (playing ? .075 : .018)) mask.currentTime = target;
            mask.playbackRate = playbackRate;
            if (playing && mask.paused && drift < .12) mask.play().catch(() => {});
            else if (!playing && !mask.paused) mask.pause();
            if (mask.readyState < 2 || mask.seeking || drift > .12) {
                canvas.hidden = true;
                return;
            }
            try {
                draw ||= renderer(canvas);
                canvas.hidden = false;
                canvas.style.transform = source.style.transform;
                canvas.style.filter = source.style.filter;
                draw(source, mask, aspect, contain);
            } catch (error) {
                release();
                failed = true;
                stage.dispatchEvent(new CustomEvent('person-cutout-error'));
            }
        }
        return {render, release};
    }

    root.ConnectPersonCutout = {create};
})(window);
