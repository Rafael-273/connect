(function(root) {
    'use strict';
    const modes = {
        normal:'Normal', screen:'Tela (Screen)', multiply:'Multiplicação', overlay:'Sobrepor',
        'soft-light':'Luz suave', 'hard-light':'Luz forte', 'plus-lighter':'Adicionar',
        lighten:'Clarear', darken:'Escurecer', difference:'Diferença',
        'color-dodge':'Superexposição de cor', 'color-burn':'Subexposição de cor',
    };
    const mode = item => Object.hasOwn(modes,item.blend_mode) ? item.blend_mode : 'normal';
    const layerOpacity = item => item.opacity ?? 1;
    function controls(item, onChange, {opacity = true, className = 'broll-fields mt-3'} = {}) {
        const fields = document.createElement('div');
        fields.className = className;
        fields.innerHTML = `<label class="broll-field">Modo de mesclagem
            <select data-layer-blend>${Object.entries(modes).map(([key,label])=>`<option value="${key}">${label}</option>`).join('')}</select></label>`;
        const select = fields.querySelector('select');
        select.value = mode(item);
        select.onchange = () => onChange({blend_mode:select.value});
        if (opacity) {
            const label = document.createElement('label');
            label.className = 'broll-field';
            label.innerHTML = `Opacidade <output></output><input data-layer-opacity aria-label="Opacidade (%)" type="range" min="0" max="100" step="1" class="preview-range w-full">`;
            const range = label.querySelector('input'), output = label.querySelector('output');
            range.value = Math.round(layerOpacity(item)*100);
            output.value = `${range.value}%`;
            range.oninput = () => {
                output.value = `${range.value}%`;
                onChange({opacity:Number(range.value)/100});
            };
            fields.append(label);
        }
        return fields;
    }
    root.ConnectBlendModes = {mode, opacity:layerOpacity, controls};
})(window);
