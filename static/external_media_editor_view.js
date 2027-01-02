/* Derived view helpers. Editorial state continues to live in the timeline. */
(function(root) {
    'use strict';
    function reconcileChildren(parent, children) {
        let cursor = parent.firstChild;
        for (const child of children) {
            if (cursor === child) cursor = cursor.nextSibling;
            else parent.insertBefore(child, cursor);
        }
        while (cursor) { const next = cursor.nextSibling; parent.removeChild(cursor); cursor = next; }
    }

    function createTimelineDragGhost(clip, rect = clip.getBoundingClientRect()) {
        const ghost = clip.cloneNode(true);
        ghost.classList.remove('is-selected', 'is-timeline-dragging');
        ghost.classList.add('editor-take-drag-ghost');
        ghost.removeAttribute('id');
        ghost.removeAttribute('title');
        ghost.setAttribute('aria-hidden', 'true');
        ghost.setAttribute('tabindex', '-1');
        ghost.style.width = `${Math.min(240, Math.max(100, rect.width))}px`;
        ghost.style.height = `${rect.height}px`;
        clip.ownerDocument.body.append(ghost);
        return ghost;
    }

    function compactElementDragRows(scroller) {
        if (!scroller) return () => {};
        const rows = [...scroller.querySelectorAll('#editor-tracks > .editor-track')];
        const destinations = rows.filter(row => row.matches('.editor-track--broll, .editor-track--overlay, .editor-track--depth-drop'));
        if (destinations.length < 2) return () => {};

        const first = destinations[0], last = destinations.at(-1);
        const rowCount = rows.indexOf(last) - rows.indexOf(first) + 1;
        const rulerHeight = scroller.querySelector('.editor-ruler')?.offsetHeight || 0;
        const visibleHeight = scroller.clientHeight - rulerHeight;
        // Leave enough height for the target marker and track label on short screens.
        const rowHeight = Math.max(16, Math.min(28, Math.floor(visibleHeight / rowCount) - 1));
        const originalScroll = scroller.scrollTop;
        scroller.style.setProperty('--element-drag-row-height', `${rowHeight}px`);
        scroller.classList.add('is-element-drag-compact');

        const viewportTop = scroller.getBoundingClientRect().top;
        const firstTop = first.getBoundingClientRect().top;
        const lastBottom = last.getBoundingClientRect().bottom;
        if (lastBottom - firstTop <= visibleHeight) {
            const above = firstTop - (viewportTop + rulerHeight);
            const below = lastBottom - (viewportTop + scroller.clientHeight);
            scroller.scrollTop += above < 0 ? above : Math.max(0, below);
        }

        return () => {
            scroller.classList.remove('is-element-drag-compact');
            scroller.style.removeProperty('--element-drag-row-height');
            scroller.scrollTop = originalScroll;
        };
    }

    function elementDragFeedback(clip, rect, scroller) {
        const ghost = createTimelineDragGhost(clip, rect);
        ghost.classList.add('editor-element-drag-ghost');
        clip.classList.add('is-element-drag-source');
        const restoreRows = compactElementDragRows(scroller);
        let targetLane = null;

        function clearTarget() {
            targetLane?.classList.remove('is-element-drop-target');
            targetLane?.style.removeProperty('--element-drop-position');
        }

        return {
            paint({clientX, clientY}, lane, fraction) {
                ghost.style.left = `${clientX}px`;
                ghost.style.top = `${clientY}px`;
                if (lane !== targetLane) {
                    clearTarget();
                    targetLane = lane;
                    targetLane?.classList.add('is-element-drop-target');
                }
                targetLane?.style.setProperty('--element-drop-position', `${100 * Math.max(0, Math.min(1, fraction))}%`);
            },
            finish() {
                clearTarget();
                targetLane = null;
                ghost.remove();
                clip.classList.remove('is-element-drag-source');
                restoreRows();
            },
        };
    }

    class IntervalIndex {
        constructor(items, start = item => item.start_ms, end = item => item.end_ms) {
            this.entries = items.map((item, order) => ({item, order, start:Number(start(item)), end:Number(end(item))}))
                .filter(entry => Number.isFinite(entry.start) && Number.isFinite(entry.end))
                .sort((a,b) => a.start-b.start || a.order-b.order);
            // A prefix maximum makes a long-running overlay keep every later
            // expired item in the scan. A max-end tree skips expired ranges.
            let maximum = -Infinity;
            this.ends = this.entries.map(entry => maximum = Math.max(maximum, entry.end));
            this.treeSize = 1;
            while (this.treeSize < this.entries.length) this.treeSize *= 2;
            this.maxEnd = new Float64Array(this.treeSize * 2).fill(-Infinity);
            this.entries.forEach((entry, index) => { this.maxEnd[this.treeSize + index] = entry.end; });
            for (let node = this.treeSize - 1; node > 0; node--) {
                this.maxEnd[node] = Math.max(this.maxEnd[node * 2], this.maxEnd[node * 2 + 1]);
            }
        }
        at(time) {
            let low=0, high=this.entries.length;
            while(low<high) { const middle=(low+high)>>>1; if(this.entries[middle].start<=time)low=middle+1;else high=middle; }
            let active=[], index=low-1, scanned=0;
            // Typical short, non-overlapping clips are cheaper as a short scan.
            while(index>=0 && this.ends[index]>time && scanned<32) {
                const entry=this.entries[index--]; scanned++;
                if(entry.end>time) active.push(entry);
            }
            if(index<0 || this.ends[index]<=time) {
                return active.sort((a,b)=>a.order-b.order).map(entry=>entry.item);
            }
            active=[];
            const stack=[[1,0,this.treeSize]];
            while(stack.length) {
                const [node, start, end] = stack.pop();
                if(start>=low || this.maxEnd[node]<=time) continue;
                if(end-start===1) { active.push(this.entries[start]); continue; }
                const middle=(start+end)>>>1;
                stack.push([node*2,start,middle],[node*2+1,middle,end]);
            }
            // Preserve compositor/language precedence from the canonical array.
            return active.sort((a,b)=>a.order-b.order).map(entry=>entry.item);
        }
    }
    function preserveFocus(container, identity, render) {
        const document=container.ownerDocument, active=document.activeElement;
        const selector='input,select,textarea,button';
        const fields=[...container.querySelectorAll(selector)];
        const index=container.dataset.viewIdentity===identity?fields.indexOf(active):-1;
        const selection=index>=0&&typeof active.selectionStart==='number'
            ? [active.selectionStart,active.selectionEnd,active.selectionDirection]:null;
        const signature=node=>JSON.stringify([node.tagName,node.getAttribute('type'),node.getAttribute('name'),node.dataset]);
        const before=index>=0?signature(active):null;
        const result=render();container.dataset.viewIdentity=identity;
        const target=index>=0?container.querySelectorAll(selector)[index]:null;
        if(target&&signature(target)===before&&!target.disabled){
            target.focus({preventScroll:true});
            if(selection)target.setSelectionRange(...selection);
        }
        return result;
    }
    function waveformWindow(clip, viewport, overscan=64) {
        if(clip.width<=0||clip.height<=0||clip.right<=viewport.left||clip.left>=viewport.right||clip.bottom<=viewport.top||clip.top>=viewport.bottom)return null;
        const offset=Math.max(0,viewport.left-clip.left-overscan);
        const end=Math.min(clip.width,viewport.right-clip.left+overscan);
        return {offset,width:Math.max(0,end-offset),from:offset/clip.width,to:end/clip.width};
    }
    root.ConnectEditorView = {reconcileChildren, createTimelineDragGhost, elementDragFeedback, IntervalIndex, preserveFocus, waveformWindow};
    if(typeof module!=='undefined')module.exports=root.ConnectEditorView;
})(typeof window!=='undefined'?window:globalThis);
